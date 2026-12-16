"""A signed-in person's own notifications.

Every route here is scoped to the caller and nothing else. There is no
administrative view of somebody else's notifications, by design: this is a
personal inbox, and the record an administrator would want is already in the
audit trail (see audit.py), which is separately queryable and cannot be
dismissed. Adding a "read anyone's" route would create a second, weaker copy of
that trail with no access control worth the name.

Ownership is filtered inside the query rather than checked after loading, so a
notification belonging to someone else is indistinguishable from one that does
not exist -- both are 404, never 403. A 403 would confirm the row is real, which
tells an enumerating caller which ids exist.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth import require_verified_user
from ..db import get_db
from ..models import Notification, Team, User
from ..notifications import TICKET_PAYLOAD_KEYS
from ..schemas import NotificationOut

router = APIRouter(prefix="/notifications", tags=["notifications"])

# The client polls this once a minute per signed-in session, so the default is
# what almost every call actually fetches. Nobody has 50 undismissed
# notifications in practice; the ceiling exists so a caller cannot ask for the
# whole table in one request.
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# The bell reads at most the last 30 days,
# 100 rows at a time, paged by `before_id`.
MAX_SINCE_DAYS = 30
MAX_DISMISS_MANY = 100


class DismissManyIn(BaseModel):
    ids: list[int] = Field(max_length=MAX_DISMISS_MANY)


def _resolve_names(db: Session, user: User, rows: list[Notification]) -> list[NotificationOut]:
    """For the seven ticket and team types, the team and person
    behind the ids are looked up once per page, inside the caller's clinic,
    and returned as `team_name` and `actor_name` in the response only -- the
    stored row keeps its ids. A cleared team name comes back as `''`, and so
    does a deleted actor ("Someone" in the client)."""
    team_ids, actor_ids = set(), set()
    for n in rows:
        if n.type in TICKET_PAYLOAD_KEYS and isinstance(n.payload, dict):
            if n.payload.get("team_id"):
                team_ids.add(str(n.payload["team_id"]))
            if n.payload.get("actor_id"):
                actor_ids.add(str(n.payload["actor_id"]))
    teams = ({t.id: t.name or "" for t in db.query(Team).filter(Team.org_id == user.org_id,
                                                                  Team.id.in_(team_ids)).all()}
             if team_ids else {})
    actors = ({u.id: (u.display_name or u.username or "")
               for u in db.query(User).filter(User.org_id == user.org_id, User.id.in_(actor_ids)).all()}
              if actor_ids else {})
    out = []
    for n in rows:
        item = NotificationOut.model_validate(n, from_attributes=True)
        if n.type in TICKET_PAYLOAD_KEYS and isinstance(n.payload, dict):
            payload = dict(n.payload)
            if "team_id" in payload:
                payload["team_name"] = teams.get(str(payload.get("team_id")), "")
            if "actor_id" in payload:
                payload["actor_name"] = actors.get(str(payload.get("actor_id")), "")
            item = item.model_copy(update={"payload": payload})
        out.append(item)
    return out


@router.get("", response_model=list[NotificationOut])
def list_notifications(
    include_dismissed: bool = False,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    since_days: int | None = Query(default=None, ge=1, le=MAX_SINCE_DAYS),
    before_id: int | None = Query(default=None, ge=1),
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """The caller's notifications, newest first.

    Undismissed only unless `include_dismissed` is set, because the polling
    client wants "what should be on screen right now" and would otherwise have
    to re-filter a growing history on every request. History is one query
    parameter away for anything that wants it.
    """
    owner_id = user.id
    q = db.query(Notification).filter(Notification.user_id == user.id)
    if not include_dismissed:
        q = q.filter(Notification.dismissed_at.is_(None))
    if since_days is not None:
        q = q.filter(Notification.created_at >= datetime.now(timezone.utc) - timedelta(days=since_days))
    if before_id is not None:
        # The bell's cursor: the page after the one that ended
        # at `before_id`. Ids only ever grow, so this pages newest first.
        q = q.filter(Notification.id < before_id)
        return _resolve_names(db, user, q.order_by(Notification.id.desc()).limit(limit).all())
    # id as the tie-break: created_at is a server_default timestamp and two rows
    # written in one transaction can share it exactly, which would leave their
    # relative order up to the planner and make the list flicker between polls.
    rows = q.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).all()
    return _resolve_names(db, user, rows)


@router.post("/dismiss-many", response_model=list[NotificationOut])
def dismiss_many(
    body: DismissManyIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """Clear several of the caller's own rows at once (a folded
    toast). Someone else's id is ignored, never an error that would
    confirm it exists. Idempotent, keeping each first timestamp."""
    ids = sorted(set(body.ids))
    if not ids:
        return []
    rows = db.query(Notification).filter(Notification.user_id == user.id, Notification.id.in_(ids)).all()
    now = datetime.now(timezone.utc)
    changed = False
    for n in rows:
        if n.dismissed_at is None:
            n.dismissed_at = now
            changed = True
    if changed:
        db.commit()
    return _resolve_names(db, user, sorted(rows, key=lambda n: n.id, reverse=True))


@router.post("/{notification_id}/dismiss", response_model=NotificationOut)
def dismiss_notification(
    notification_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """Clear one notification. Idempotent.

    Dismissing an already-dismissed notification returns it unchanged rather
    than erroring, and keeps the original timestamp. The client dismisses on a
    click that may be repeated, retried after a dropped connection, or arrive
    from a second device that had the same toast on screen -- none of which is a
    problem worth surfacing to the person who clicked, and overwriting the
    timestamp would misreport when they actually cleared it.
    """
    notification = db.query(Notification).filter(
        Notification.id == notification_id, Notification.user_id == user.id
    ).first()
    if notification is None:
        raise HTTPException(404, "Notification not found")

    if notification.dismissed_at is None:
        notification.dismissed_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(notification)
    return notification
