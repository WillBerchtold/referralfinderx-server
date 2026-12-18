"""Support tickets on clinic teams.

Every ticket sits with exactly one queue -- a team, or Master triage -- and
this router never writes a ticket row itself: every write goes through
`app/ticket_flow.py`, the one writer. What this file adds is reading: the
views (For me, Raised by me, a team's queue, Master triage, Overdue, All),
the counts, and the detail page, each built for the caller.

Readers of a ticket are its raiser, the workers of its queue (team role Basic
or above there) and every Master; anyone else gets 404, never 403. One POST
per action, so the permission matrix maps one to one onto routes, audit types
and the isolation tests. There is no `PATCH /tickets/{id}` and no
`POST /tickets/{id}/escalate`: a reply reopens, and "send to Master triage"
takes the place of an escalation flag.

No GET here writes: Overdue, the counts, `rfx_updates` and
the about-link labels are computed when read.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, BeforeValidator
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import phi_guard, teams_access, ticket_flow, ticket_tech
from ..auth import require_role
from ..db import get_db
from ..models import (
    Role,
    SupportTicket,
    Team,
    TicketCategory,
    TicketEvent,
    TicketMessage,
    User,
)
from ..ticket_schemas import (
    AssignIn,
    CategoryIn,
    MoveIn,
    QueueCount,
    ResolveIn,
    SendToTriageIn,
    TicketCreateIn,
    TicketDetailOut,
    TicketEventOut,
    TicketMessageIn,
    TicketMessageOut,
    TicketOut,
    TicketSummaryOut,
)

router = APIRouter(prefix="/tickets", tags=["tickets"])

# Kept for the other modules that read these names.
MAX_OPEN_TICKETS_PER_USER = ticket_flow.MAX_OPEN_TICKETS_PER_USER
MAX_MESSAGES_PER_TICKET = ticket_flow.MAX_MESSAGES_PER_TICKET
MAX_TICKETS_PAGE = 100
DEFAULT_TICKETS_PAGE = 50

VIEWS = ("for_me", "raised", "team", "triage", "overdue", "all")
# The number box sends only a ticket number, and the server
# refuses anything else (422, never echoing the value).
NUMBER_PATTERN = r"^#?\d{1,7}$"
# A team's id is a UUID (`models._uuid`, the only form `teams.id` takes).
TEAM_ID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def _blank_is_absent(value):
    """An empty filter
    (`?team_id=&q=`, as an OpenAPI importer or a plain HTML form sends it)
    means "no filter", exactly as if the parameter were absent. Anything
    else still has to pass the parameter's own pattern."""
    return None if value == "" else value


# The list's optional filters: blank = absent, then the pattern (or enum).
# With these, a scanner's original request (every filter blank) is a 200
# list and every SQL-shaped payload is a 422, so a boolean SQL-injection check
# never finds a "true" answer equal to the original (tests/test_ticket_filters_and_add_result.py).
TeamIdFilter = Annotated[str | None, Query(max_length=36, pattern=TEAM_ID_PATTERN),
                         BeforeValidator(_blank_is_absent)]
StatusFilter = Annotated[str | None, Query(pattern="^(open|in_progress|waiting|resolved)$"),
                         BeforeValidator(_blank_is_absent)]
CategoryFilter = Annotated[TicketCategory | None, BeforeValidator(_blank_is_absent)]
NumberFilter = Annotated[str | None, Query(max_length=8, pattern=NUMBER_PATTERN), BeforeValidator(_blank_is_absent)]


class TicketMovedOut(BaseModel):
    """The answer to a move or a send-up, which may take the ticket out of the
    caller's sight ("Moved to Prior auth. It leaves your queue.")."""
    id: str
    number: int | None = None
    team_id: str | None = None
    team_name: str = ""
    status: str
    can_still_read: bool
    notice: str


# --- building rows --------------------------------------------------------------


def _batch(db: Session, org_id: str, tickets: list[SupportTicket]):
    ids = [t.id for t in tickets]
    teams = {t.id: t for t in db.query(Team).filter(Team.org_id == org_id).all()}
    counts: dict[str, dict[str, int]] = {}
    for tid, kind, n in (
        db.query(TicketMessage.ticket_id, TicketMessage.kind, func.count(TicketMessage.id))
        .filter(TicketMessage.ticket_id.in_(ids)).group_by(TicketMessage.ticket_id, TicketMessage.kind).all()
        if ids else []
    ):
        counts.setdefault(tid, {})[kind or "reply"] = n
    events: dict[str, list[TicketEvent]] = {}
    for e in (db.query(TicketEvent).filter(TicketEvent.ticket_id.in_(ids)).order_by(TicketEvent.id).all()
              if ids else []):
        events.setdefault(e.ticket_id, []).append(e)
    messages: dict[str, list] = {}
    for m in (db.query(TicketMessage.ticket_id, TicketMessage.author_id, TicketMessage.created_at)
              .filter(TicketMessage.ticket_id.in_(ids)).all() if ids else []):
        messages.setdefault(m.ticket_id, []).append(m)
    person_ids = set()
    for t in tickets:
        person_ids.update(i for i in (t.user_id, t.assignee_id, t.escalated_by_id) if i)
    names = ticket_flow.people(db, org_id, person_ids)
    return teams, counts, events, messages, names


def _row(db, viewer: User, t: SupportTicket, teams, counts, events, messages, names,
         now: datetime, note_teams: set[str], master: bool) -> TicketOut:
    team = teams.get(t.team_id)
    submitter = names.get(t.user_id) if t.user_id else None
    holder = names.get(t.assignee_id) if t.assignee_id else None
    escalator = names.get(t.escalated_by_id) if t.escalated_by_id else None
    return TicketOut(
        id=t.id, number=t.number, category=t.category,
        category_label=ticket_flow.CATEGORY_LABELS.get(t.category, t.category),
        subject=t.subject or "", status=t.status if t.status in ticket_flow.STATES else "open",
        team_id=t.team_id, team_name=ticket_flow.team_label(team), team_kind=team.kind if team else None,
        team_archived=bool(team is not None and team.archived_at is not None),
        user_id=t.user_id,
        submitted_by=(submitter or {}).get("name") or t.submitted_by_name or "",
        raised_by_app=t.user_id is None and ticket_flow.is_system_raised(db, t),
        holder_id=t.assignee_id,
        holder_name=(holder or {}).get("name", ""),
        escalated_at=t.escalated_at,
        escalated_by=(escalator or {}).get("name", ""),
        # Notes count only for someone who may read them, so a raiser's view
        # never reveals that a hidden note exists.
        message_count=sum(n for k, n in counts.get(t.id, {}).items()
                          if k != "note" or master or t.team_id in note_teams),
        created_at=t.created_at, updated_at=t.updated_at, resolved_at=t.resolved_at,
        about=ticket_flow.about_view(db, viewer, t),  # type: ignore[arg-type]  # validated into AboutOut
        context_route=t.context_route or "",
        overdue_reason=ticket_flow.overdue_reason(t, events.get(t.id, []), messages.get(t.id, []), team, now),
    )


def _rows(db: Session, viewer: User, tickets: list[SupportTicket]) -> list[TicketOut]:
    if not tickets:
        return []
    batch = _batch(db, viewer.org_id, tickets)
    now = datetime.now(timezone.utc)
    note_teams = ticket_flow.worked_team_ids(db, viewer)
    master = teams_access.is_master(viewer) and viewer.disabled_at is None
    return [_row(db, viewer, t, *batch, now, note_teams, master) for t in tickets]  # type: ignore[call-arg]  # *batch


def _actions(db: Session, user: User, t: SupportTicket, team: Team | None, viewer: ticket_flow.Viewer) -> list[str]:
    out = []
    open_state = t.status in ticket_flow.OPEN_STATES
    held_by_other = bool(t.assignee_id) and t.assignee_id != user.id
    out.append("reply")
    if viewer.reads_notes:
        out.append("note")
        if open_state and t.status in ("open", "in_progress") and t.user_id and (
                not held_by_other or viewer.advanced):
            out.append("ask_raiser")
        if t.status == "open" and not t.assignee_id:
            out.append("take")
        if open_state and (not held_by_other or viewer.advanced):
            out.append("resolve")
    if t.status in ("in_progress", "waiting") and t.assignee_id and (not held_by_other or viewer.advanced):
        out.append("release")
    if viewer.advanced and open_state:
        out.extend(["assign", "move"])
    if open_state and viewer.is_worker and not viewer.is_master and team is not None \
            and team.kind != "master_triage":
        out.append("send_to_triage")
    if viewer.is_raiser and open_state:
        out.append("withdraw")
        if "resolve" not in out:
            out.append("resolve")
    if viewer.is_master:
        out.append("change_category")
    return out


def _detail(db: Session, user: User, t: SupportTicket, notice: str = "") -> TicketDetailOut:
    team = ticket_flow.get_team(db, t.org_id, t.team_id)
    viewer = ticket_flow.Viewer(db, user, t, team)
    base = _rows(db, user, [t])[0]
    msg_q = db.query(TicketMessage).filter(TicketMessage.ticket_id == t.id)
    if not viewer.reads_notes:
        # Notes never reach a raiser-only response.
        msg_q = msg_q.filter(or_(TicketMessage.kind.is_(None), TicketMessage.kind != "note"))
    msgs = msg_q.order_by(TicketMessage.created_at, TicketMessage.id).all()
    events = db.query(TicketEvent).filter(TicketEvent.ticket_id == t.id).order_by(TicketEvent.id).all()
    teams = {x.id: x for x in db.query(Team).filter(Team.org_id == t.org_id).all()}
    names = ticket_flow.people(
        db, t.org_id,
        {m.author_id for m in msgs if m.author_id}
        | {e.actor_id for e in events if e.actor_id} | {e.subject_user_id for e in events if e.subject_user_id})
    messages = []
    for m in msgs:
        who = names.get(m.author_id) if m.author_id else None
        messages.append(TicketMessageOut(
            id=m.id, kind=m.kind or "reply", author_id=m.author_id,
            author_name=(who or {}).get("name") or m.author_name or "",
            from_submitter=(m.author_id is not None and m.author_id == t.user_id)
            or (m.author_id is None and t.user_id is None and m.author_name == t.submitted_by_name),
            body=m.body or "", removed=(m.body or "") == "", created_at=m.created_at,
        ))
    event_rows = []
    for e in events:
        actor = names.get(e.actor_id) if e.actor_id else None
        subject = names.get(e.subject_user_id) if e.subject_user_id else None
        event_rows.append(TicketEventOut(
            id=e.id, type=e.type, actor_kind=e.actor_kind, actor_id=e.actor_id,
            actor_name=(actor or {}).get("name") or e.actor_name or "",
            from_team_id=e.from_team_id,
            from_team_name=ticket_flow.team_label(teams.get(e.from_team_id)) if e.from_team_id else None,
            to_team_id=e.to_team_id,
            to_team_name=ticket_flow.team_label(teams.get(e.to_team_id)) if e.to_team_id else None,
            subject_user_id=e.subject_user_id,
            subject_user_name=(subject or {}).get("name") or e.subject_user_name or "",
            from_value=e.from_value, to_value=e.to_value, created_at=e.created_at,
        ))
    return TicketDetailOut(
        **base.model_dump(), messages=messages, events=event_rows,
        tech_details=_tech_for(viewer, t),
        actions=_actions(db, user, t, team, viewer),
        notice=notice,
    )


def _tech_for(viewer: ticket_flow.Viewer, t: SupportTicket) -> dict | None:
    """The technical details note goes to the person who sent it and to whoever reads as the clinic's Master;
    other workers of the ticket's team do not get it."""
    if viewer.is_raiser or viewer.reads_as_master:
        return t.tech_details or None
    return None


# --- the views --------------------------------------------------------------------


def _visible(db: Session, user: User):
    q = db.query(SupportTicket).filter(SupportTicket.org_id == user.org_id)
    if teams_access.is_master(user):
        return q
    worked = sorted(ticket_flow.worked_team_ids(db, user))
    if worked:
        return q.filter(or_(SupportTicket.user_id == user.id, SupportTicket.team_id.in_(worked)))
    return q.filter(SupportTicket.user_id == user.id)


def _master(user: User) -> bool:
    """Read views only: a Master (`teams_access.is_master`)."""
    return teams_access.is_master(user)


def _led_or_leaderless(db: Session, user: User) -> set[str]:
    """Teams whose New tickets are on this person's For me: teams they lead,
    or work when the team has no working lead."""
    out = set()
    for team, member in teams_access.teams_of(db, user):
        if not teams_access.is_worker(db, user, team):
            continue
        if member.is_lead or not teams_access.queue_leads(db, team):
            out.add(team.id)
    return out


def _for_me(db: Session, user: User) -> list[SupportTicket]:
    visible = _visible(db, user).all()
    master = _master(user)
    triage = ticket_flow.triage_team(db, user.org_id)
    leads = _led_or_leaderless(db, user)
    out = []
    for t in visible:
        open_state = t.status in ticket_flow.OPEN_STATES
        if open_state and t.assignee_id == user.id:
            out.append(t)
        elif t.user_id == user.id and t.status == "waiting":
            out.append(t)
        elif t.status == "open" and not t.assignee_id and t.team_id in leads:
            out.append(t)
        elif master and t.status == "open" and not t.assignee_id and triage is not None \
                and t.team_id == triage.id:
            out.append(t)
    return out


def _overdue(db: Session, user: User) -> list[SupportTicket]:
    candidates = (db.query(SupportTicket)
                  .filter(SupportTicket.org_id == user.org_id, SupportTicket.status != "resolved").all())
    rows = _rows(db, user, candidates)
    flagged = {r.id for r in rows if r.overdue_reason}
    return [t for t in candidates if t.id in flagged]


def _view(db: Session, user: User, view: str, team_id: str | None) -> list[SupportTicket]:
    master = _master(user)
    if view == "for_me":
        return _for_me(db, user)
    if view == "raised":
        return _visible(db, user).filter(SupportTicket.user_id == user.id).all()
    if view == "team":
        team = ticket_flow.get_team(db, user.org_id, team_id) if team_id else None
        if team is None or not (master or team.id in ticket_flow.worked_team_ids(db, user)):
            raise HTTPException(404, "Team not found")
        return _visible(db, user).filter(SupportTicket.team_id == team.id).all()
    if not master:
        raise HTTPException(403, "Needs Master.")
    if view == "triage":
        triage = ticket_flow.triage_team(db, user.org_id)
        if triage is None:
            return []
        return _visible(db, user).filter(SupportTicket.team_id == triage.id).all()
    if view == "overdue":
        return _overdue(db, user)
    return _visible(db, user).all()


def _sort(tickets: list[SupportTicket]) -> list[SupportTicket]:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return sorted(tickets, key=lambda t: (ticket_flow._aware(t.updated_at) or epoch,
                                          ticket_flow._aware(t.created_at) or epoch, t.id), reverse=True)


def _number(q: str | None) -> int | None:
    if not q:
        return None
    return int(q.lstrip("#"))


def _filtered(db: Session, user: User, view: str, team_id, status, category, q) -> list[SupportTicket]:
    rows = _view(db, user, view, team_id)
    if status is not None:
        rows = [t for t in rows if t.status == status]
    if category is not None:
        rows = [t for t in rows if t.category == category.value]
    number = _number(q)
    if number is not None:
        rows = [t for t in rows if t.number == number]
    return _sort(rows)


# --- routes -----------------------------------------------------------------------------


@router.post("", response_model=TicketDetailOut, status_code=201)
def create_ticket(body: TicketCreateIn, db: Session = Depends(get_db),
                  user: User = Depends(require_role(Role.lite))):
    """File a ticket. Any signed-in clinic account, Lite included. The
    organization comes from the caller's row, never the request."""
    about = (body.about.kind, body.about.id, body.about.version) if body.about else None
    # The technical details note keeps only allowlisted values (app/ticket_tech.py); what it keeps is read
    # under the prose rules before anything is written.
    phi_guard.check_value("tech_details", ticket_tech.clean(body.tech_details))
    ticket = ticket_flow.file_ticket(
        db, org_id=user.org_id, raiser=user, category=body.category.value, subject=body.subject,
        body=body.body, team_id=body.team_id, about=about, context_route=body.context_route,
        tech_details=body.tech_details)
    db.commit()
    db.refresh(ticket)
    return _detail(db, user, ticket)


# Declared before /{ticket_id}: FastAPI matches in declaration order.
@router.get("/summary", response_model=TicketSummaryOut)
def ticket_summary(db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    """The counts behind the menu badge and the views: each equals its list's
    total. Computed, never written."""
    master = _master(user)
    queues = []
    for team, _member in teams_access.teams_of(db, user):
        if not teams_access.is_worker(db, user, team):
            continue
        new = (db.query(func.count(SupportTicket.id))
               .filter(SupportTicket.org_id == user.org_id, SupportTicket.team_id == team.id,
                       SupportTicket.status == "open").scalar())
        queues.append(QueueCount(team_id=team.id, name=ticket_flow.team_label(team), new=new))
    triage_new = None
    overdue = None
    if master:
        triage_new = len([t for t in _view(db, user, "triage", None) if t.status == "open"])
        overdue = len(_overdue(db, user))
    # `rfx_updates` stays in the answer, always empty, for the web app's summary shape.
    return TicketSummaryOut(for_me=len(_for_me(db, user)), queues=queues, triage_new=triage_new,
                            overdue=overdue, rfx_updates=[])


@router.get("", response_model=list[TicketOut])
def list_tickets(
    response: Response,
    view: str = Query(default="for_me", pattern="^(for_me|raised|team|triage|overdue|all)$"),
    team_id: TeamIdFilter = None,
    status: StatusFilter = None,
    category: CategoryFilter = None,
    q: NumberFilter = None,
    page: int = Query(default=1, ge=1, le=10_000),
    limit: int = Query(default=DEFAULT_TICKETS_PAGE, ge=1, le=MAX_TICKETS_PAGE),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.lite)),
):
    """One list, several views. `q` is a ticket number only; a
    repeated or unknown parameter never widens a view -- the view's own
    scope is applied first, filters narrow it."""
    rows = _filtered(db, user, view, team_id, status, category, q)
    response.headers["X-Total-Count"] = str(len(rows))
    start = (page - 1) * limit
    return _rows(db, user, rows[start:start + limit])


@router.get("/{ticket_id}", response_model=TicketDetailOut)
def get_ticket(ticket_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    ticket, _team, _viewer = ticket_flow.visible_ticket(db, user, ticket_id)
    return _detail(db, user, ticket)


@router.post("/{ticket_id}/messages", response_model=TicketDetailOut, status_code=201)
def add_message(ticket_id: str, body: TicketMessageIn, db: Session = Depends(get_db),
                user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.add_message(db, user, ticket_id, body=body.body, kind=body.kind,
                                     ask_raiser=body.ask_raiser)
    db.commit()
    return _after(db, user, ticket)


def _after(db: Session, user: User, ticket: SupportTicket):
    db.refresh(ticket)
    if not ticket_flow.can_read(db, user, ticket):
        raise HTTPException(404, "Ticket not found")
    return _detail(db, user, ticket)


@router.post("/{ticket_id}/take", response_model=TicketDetailOut)
def take_ticket(ticket_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.take(db, user, ticket_id)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/release", response_model=TicketDetailOut)
def release_ticket(ticket_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.release(db, user, ticket_id)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/assign", response_model=TicketDetailOut)
def assign_ticket(ticket_id: str, body: AssignIn, db: Session = Depends(get_db),
                  user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.assign(db, user, ticket_id, body.user_id)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/move", response_model=TicketMovedOut)
def move_ticket(ticket_id: str, body: MoveIn, db: Session = Depends(get_db),
                user: User = Depends(require_role(Role.lite))):
    ticket, target = ticket_flow.move(db, user, ticket_id, body.team_id, body.note)
    db.commit()
    db.refresh(ticket)
    readable = ticket_flow.can_read(db, user, ticket)
    name = ticket_flow.team_label(target) or "Unnamed team (name removed)"
    notice = f"Moved to {name}." + ("" if readable else " It leaves your queue.")
    return TicketMovedOut(id=ticket.id, number=ticket.number, team_id=target.id, team_name=ticket_flow.team_label(target),
                          status=ticket.status, can_still_read=readable, notice=notice)


@router.post("/{ticket_id}/send-to-triage", response_model=TicketMovedOut)
def send_ticket_to_triage(ticket_id: str, body: SendToTriageIn, db: Session = Depends(get_db),
                          user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.send_to_triage(db, user, ticket_id, body.reason, body.suggested_team_id, body.note)
    db.commit()
    db.refresh(ticket)
    readable = ticket_flow.can_read(db, user, ticket)
    notice = "Sent to Master triage." + ("" if readable else " It leaves your queue.")
    return TicketMovedOut(id=ticket.id, number=ticket.number, team_id=ticket.team_id,
                          team_name=ticket_flow.TRIAGE_NAME, status=ticket.status,
                          can_still_read=readable, notice=notice)


@router.post("/{ticket_id}/resolve", response_model=TicketDetailOut)
def resolve_ticket(ticket_id: str, body: ResolveIn, db: Session = Depends(get_db),
                   user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.resolve(db, user, ticket_id, body.reply)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/withdraw", response_model=TicketDetailOut)
def withdraw_ticket(ticket_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.withdraw(db, user, ticket_id)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/category", response_model=TicketDetailOut)
def change_ticket_category(ticket_id: str, body: CategoryIn, db: Session = Depends(get_db),
                           user: User = Depends(require_role(Role.lite))):
    ticket = ticket_flow.change_category(db, user, ticket_id, body.category.value)
    db.commit()
    return _after(db, user, ticket)


@router.post("/{ticket_id}/seen", status_code=204)
def mark_ticket_seen(ticket_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    """Dismisses the caller's own notification rows for this ticket and sets
    the ReferralFinderX seen marker. Writes only the caller's rows."""
    ticket_flow.mark_seen(db, user, ticket_id)
    db.commit()
    return Response(status_code=204)
