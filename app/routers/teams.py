"""Teams, their ceilings, their people and where tickets go.

Only a Master creates, renames and archives teams, sets ceilings, places
people, marks leads and sets routes. Every write that can take a worker away
from a queue -- a removal, a ceiling change, an archive, placing someone off
All staff -- goes through `ticket_flow.apply_team_change`, which locks,
flushes and reconciles; this file never writes a ticket's status, team or
holder.

Team and user ids from the client are object references looked up inside the
caller's clinic: another clinic's id is a 404 in a path and the identical 400
"That team was not found" in a body. A team's name is never copied
anywhere: audit rows, events and notifications carry `team_id`.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import add_result, audit, engine_user, markup_guard, phi_guard, teams_access, ticket_flow
from ..auth import require_role
from ..clinic_people import clinic_people
from ..db import get_db
from ..models import (
    LOCKED_CATEGORIES,
    ROUTED_CATEGORIES,
    Role,
    SupportTicket,
    Team,
    TeamMember,
    TicketRoute,
    User,
)
from ..notifications import create_notification
from ..team_schemas import (
    CeilingPreviewOut,
    MemberOut,
    MembershipIn,
    PreviewPerson,
    PreviewTicket,
    RouteOut,
    TeamArchiveIn,
    TeamCreateIn,
    TeamOut,
    TeamUpdateIn,
)
from ..unique_clash import once_more_on_clash

router = APIRouter(tags=["teams"])

# Team bounds; each refusal names its bound.
MAX_ACTIVE_TEAMS = 50
MAX_TEAMS_PER_PERSON = 10
MAX_MEMBERS_PER_TEAM = 200

FIXED_NAMES = {"master_triage": "Master triage", "all_staff": "All staff"}

# What a person loses when their ceiling drops, in plain words, from one fixed map.
LOSES = {
    Role.steward: "approve updates, edit offices directly, change the catalog or specialties, edit "
                  "prior-auth rules, or open Analytics, Directory history or restore points",
    Role.staff: "suggest updates, mark offices verified, keep personal notes, use the prior-auth "
                "lookup, or work ticket queues",
}

_TEAM_NOT_FOUND = "That team was not found"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _team_or_404(db: Session, user: User, team_id: str) -> Team:
    team = ticket_flow.get_team(db, user.org_id, team_id)
    if team is None:
        raise HTTPException(404, "Team not found")
    return team


def _body_team(db: Session, user: User, team_id: str | None) -> Team | None:
    if not team_id:
        return None
    team = ticket_flow.get_team(db, user.org_id, team_id)
    if team is None:
        raise HTTPException(400, _TEAM_NOT_FOUND)
    return team


def _person(db: Session, user: User, user_id: str) -> User:
    """A clinic person by id. The support identity is refused by name."""
    row = db.query(User).filter(User.id == str(user_id), User.org_id == user.org_id).first()
    if row is None:
        raise HTTPException(404, "User not found")
    if engine_user.is_engine_account(row):
        raise HTTPException(403, "engine_identity")
    return row


def _label(role) -> str | None:
    return teams_access.label(role) if role is not None else None


def _name(p: User) -> str:
    return p.display_name or p.username or ""


def _active_team_count(db: Session, org_id: str) -> int:
    return db.query(func.count(Team.id)).filter(
        Team.org_id == org_id, Team.archived_at.is_(None), Team.kind.in_(teams_access.WORKING_KINDS)).scalar()


def _person_active_teams(db: Session, org_id: str, user_id: str) -> list[Team]:
    return (db.query(Team).join(TeamMember, TeamMember.team_id == Team.id)
            .filter(TeamMember.user_id == user_id, Team.org_id == org_id, Team.archived_at.is_(None),
                    Team.kind.in_(teams_access.WORKING_KINDS)).order_by(Team.id).all())


def _check_text(field: str, value: str | None) -> None:
    if value:
        phi_guard.check_text(field, value)


def _active_named(db: Session, org_id: str, name: str, except_id: str | None = None) -> Team | None:
    """The clinic's active team of that name, case aside. At most one exists:
    the unique index `uq_teams_name` (org_id, lower(name)) WHERE archived_at
    IS NULL AND name <> '' stops a second (models.py); a racing create that
    hits it answers this team (`create_team`)."""
    q = db.query(Team).filter(Team.org_id == org_id, Team.archived_at.is_(None),
                              func.lower(Team.name) == name.lower())
    if except_id:
        q = q.filter(Team.id != except_id)
    return q.order_by(Team.created_at, Team.id).first()


def _name_taken(db: Session, org_id: str, name: str, except_id: str | None = None) -> bool:
    return _active_named(db, org_id, name, except_id) is not None


def _acting_audits(db: Session, actor: User, before: dict, after: dict, cause: str) -> list[str]:
    """`user.acting_role_raised` (alerts the other Masters) or
    `user.acting_role_lowered` per person whose acting role moved. Returns
    the ids that moved."""
    moved = []
    people = {p.id: p for p in clinic_people(db, actor.org_id).filter(User.id.in_(list(after) or ["-"])).all()}
    for uid in sorted(after):
        prev, cur = before.get(uid), after.get(uid)
        if prev is None or cur is None or prev == cur:
            continue
        person = people.get(uid)
        if person is None:
            continue
        kind = ("user.acting_role_raised" if teams_access.rank(cur) > teams_access.rank(prev)
                else "user.acting_role_lowered")
        audit.record(db, actor, kind, subject_id=uid, username=person.username,
                     previous=prev.value, current=cur.value, cause=cause)
        moved.append(uid)
    return moved


def _tell(db: Session, user_ids, team: Team, actor: User, reason: str, before: dict, after: dict) -> None:
    """One `team_access_changed` per affected person: ids and codes only."""
    for uid in sorted(set(user_ids)):
        if uid == actor.id:
            continue
        person = db.get(User, uid)
        if person is None or person.disabled_at is not None:
            continue
        payload = {"team_id": team.id, "actor_id": actor.id, "reason": reason}
        if before.get(uid) is not None:
            payload["previous"] = before[uid].value
        if after.get(uid) is not None:
            payload["current"] = after[uid].value
        create_notification(db, uid, ticket_flow.NOTIFY_TEAM_ACCESS, payload)


def _members_out(db: Session, team: Team, preloaded: teams_access.ClinicTeams | None = None) -> list[MemberOut]:
    """The team's people, read from `preloaded` when the caller loaded the
    whole clinic (`GET /teams`), else loaded for this one team."""
    if preloaded is None:
        preloaded = teams_access.ClinicTeams.load(db, team.org_id, [team])
    rows = preloaded.member_rows(team)
    if not rows:
        return []
    people = preloaded.people
    out = []
    for r in sorted(rows, key=lambda r: (_name(people[r.user_id]).lower() if r.user_id in people else "", r.user_id)):
        p = people.get(r.user_id)
        if p is None:
            continue  # the support identity is never listed
        tr = teams_access.team_role_of_member(p, team)
        out.append(MemberOut(user_id=p.id, name=_name(p), granted_role=teams_access.label(p.role),
                             team_role=_label(tr), is_lead=bool(r.is_lead),
                             can_work=teams_access.is_worker_member(p, team),
                             disabled=p.disabled_at is not None))
    return out


def _open_counts(db: Session, org_id: str) -> dict[str, int]:
    """Open (not resolved) tickets per team for the whole clinic, one statement."""
    return dict(
        db.query(SupportTicket.team_id, func.count(SupportTicket.id))
        .filter(SupportTicket.org_id == org_id, SupportTicket.team_id.isnot(None),
                SupportTicket.status != "resolved")
        .group_by(SupportTicket.team_id)
        .all()
    )


def _team_out(db: Session, team: Team, master: bool, routes: dict[str, str],
              preloaded: teams_access.ClinicTeams | None = None,
              open_counts: dict[str, int] | None = None) -> TeamOut:
    """One team's row. `GET /teams` passes the clinic loaded once
    (`preloaded`, every team) and `open_counts`; the single-team writes pass
    neither and this loads just that team."""
    if preloaded is None:
        preloaded = teams_access.ClinicTeams.load(db, team.org_id, [team])
    base = TeamOut(id=team.id, name=ticket_flow.team_label(team), kind=team.kind,
                   takes_tickets=teams_access.can_work_tickets(db, team, preloaded) and team.archived_at is None)
    if not master:
        return base
    members = _members_out(db, team, preloaded) if team.kind != "master_triage" else []
    member_ids = [m.user_id for m in members]
    acting = (preloaded.acting_roles(member_ids) if preloaded.all_teams
              else teams_access.bulk_acting_roles(db, team.org_id, member_ids))
    counts: dict[str, int] = {}
    for m in members:
        if m.disabled:
            continue
        key = teams_access.label(acting.get(m.user_id, Role.lite))
        counts[key] = counts.get(key, 0) + 1
    if open_counts is None:
        open_counts = {team.id: db.query(func.count(SupportTicket.id)).filter(
            SupportTicket.org_id == team.org_id, SupportTicket.team_id == team.id,
            SupportTicket.status != "resolved").scalar()}
    open_count = open_counts.get(team.id, 0)
    receives = sorted(LOCKED_CATEGORIES) if team.kind == "master_triage" else sorted(
        c for c, tid in routes.items() if tid == team.id)
    return base.model_copy(update={
        "ceiling": team.ceiling, "description": team.description or "",
        "archived": team.archived_at is not None, "members": members, "acting_counts": counts,
        "open_tickets": open_count, "receives": receives,
        "has_lead": any(m.is_lead for m in members), "updated_at": team.updated_at,
    })


# --- reads ----------------------------------------------------------------------


@router.get("/teams", response_model=list[TeamOut])
def list_teams(db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    """Everyone: `{id, name, kind, takes_tickets}` for the clinic's active
    queues (for filing). Masters: also the ceiling, members, counts, routes,
    and archived teams."""
    master = teams_access.is_master(user)
    q = db.query(Team).filter(Team.org_id == user.org_id)
    if not master:
        q = q.filter(Team.archived_at.is_(None))
    teams = sorted(q.all(), key=lambda t: (t.kind != "master_triage", t.archived_at is not None,
                                           (t.name or "").lower(), t.id))
    # The whole clinic in a fixed number of statements, whatever the number of
    # teams (capped in tests/test_teams_me_statements_and_key_cache.py): teams,
    # members, people, and for a Master the routes and the open counts.
    preloaded = teams_access.ClinicTeams.load(db, user.org_id, teams, all_teams=master)
    if not master:
        return [_team_out(db, t, False, {}, preloaded) for t in teams]
    routes = {r.category: r.team_id for r in db.query(TicketRoute).filter(TicketRoute.org_id == user.org_id).all()}
    open_counts = _open_counts(db, user.org_id)
    return [_team_out(db, t, True, routes, preloaded, open_counts) for t in teams]


@router.get("/teams/{team_id}/members", response_model=list[MemberOut])
def list_team_members(team_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    """A member of that team (for "Assign to a teammate") or any Master;
    anyone else 404. Names only, no marks."""
    team = _team_or_404(db, user, team_id)
    if not teams_access.is_master(user):
        if db.get(TeamMember, (team.id, user.id)) is None or team.archived_at is not None:
            raise HTTPException(404, "Team not found")
    if team.kind == "master_triage":
        masters = teams_access.people_acting_at_least(db, user.org_id, Role.owner)
        out = [MemberOut(user_id=m.id, name=_name(m), granted_role=teams_access.label(m.role),
                         team_role=teams_access.label(Role.owner), is_lead=False, can_work=True)
               for m in masters]
    else:
        out = _members_out(db, team)
    return out


def _preview(db: Session, team: Team, ceiling: str) -> CeilingPreviewOut:
    members = db.query(TeamMember).filter(TeamMember.team_id == team.id).all()
    ids = [m.user_id for m in members]
    people = {p.id: p for p in clinic_people(db, team.org_id).filter(User.id.in_(ids or ["-"])).all()}
    before_acting = teams_access.bulk_acting_roles(db, team.org_id, ids)
    to_role = teams_access.CEILING_ROLES[ceiling]
    changes, leads_lost = [], []
    for m in sorted(members, key=lambda m: m.user_id):
        p = people.get(m.user_id)
        if p is None:
            continue
        tr_before = teams_access.team_role(db, p, team)
        master = teams_access.is_master(p)
        tr_after = tr_before if master else teams_access.lower(p.role, to_role)
        # Acting after: the best of their other active teams and this one's new ceiling.
        others = [teams_access.CEILING_ROLES[t.ceiling] for t in _person_active_teams(db, team.org_id, p.id)
                  if t.id != team.id and t.ceiling in teams_access.CEILING_ROLES]
        if master:
            acting_after = Role.owner
        else:
            best = max([*others, to_role], key=teams_access.rank)
            acting_after = teams_access.lower(p.role, best)
        acting_before = before_acting.get(p.id, Role.lite)
        if tr_before == tr_after and acting_before == acting_after:
            continue
        loses, gains = [], []
        for level in (Role.steward, Role.staff):
            if teams_access.rank(acting_before) >= teams_access.rank(level) > teams_access.rank(acting_after):
                loses.append(LOSES[level])
            if teams_access.rank(acting_after) >= teams_access.rank(level) > teams_access.rank(acting_before):
                gains.append(LOSES[level])
        row = PreviewPerson(user_id=p.id, name=_name(p), team_role_before=_label(tr_before),
                            team_role_after=_label(tr_after), acting_before=teams_access.label(acting_before),
                            acting_after=teams_access.label(acting_after), loses=loses, gains=gains)
        changes.append(row)
        if m.is_lead and tr_after is not None and teams_access.rank(tr_after) < teams_access.rank(Role.staff):
            leads_lost.append(row)
    held, open_count, routes = [], 0, []
    needs_destination = ceiling == "lite" and team.ceiling != "lite"
    if needs_destination:
        tickets = db.query(SupportTicket).filter(SupportTicket.org_id == team.org_id,
                                                 SupportTicket.team_id == team.id,
                                                 SupportTicket.status != "resolved").all()
        open_count = len(tickets)
        names = ticket_flow.people(db, team.org_id, [t.assignee_id for t in tickets if t.assignee_id])
        held = [PreviewTicket(ticket_id=t.id, number=t.number, holder_name=names.get(t.assignee_id, {}).get("name", ""))
                for t in tickets if t.assignee_id]
        routes = sorted(r.category for r in db.query(TicketRoute).filter(
            TicketRoute.org_id == team.org_id, TicketRoute.team_id == team.id).all())
    affected = [(c.user_id, c.team_role_after, c.acting_after) for c in changes]
    token = ticket_flow.preview_token(team, [ceiling, affected, len(members)])
    return CeilingPreviewOut(team_id=team.id, team_name=ticket_flow.team_label(team), from_ceiling=team.ceiling,
                             to_ceiling=ceiling, people=changes, leads_lost=leads_lost, held_tickets=held,
                             open_tickets=open_count, routes=routes, needs_destination=needs_destination,
                             preview_token=token)


@router.get("/teams/{team_id}/ceiling-preview", response_model=CeilingPreviewOut)
def ceiling_preview(
    team_id: str,
    ceiling: str | None = Query(default=None, pattern="^(lite|staff|steward)$"),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.owner)),
):
    """Who loses what, by name, before a ceiling save.
    Computed, never written. `ceiling` is an enum; the team is looked up
    first, so another clinic's id is the same 404 whatever else is sent."""
    team = _team_or_404(db, user, team_id)
    if ceiling is None:
        raise HTTPException(422, "Choose a ceiling to preview.")
    if team.kind == "master_triage":
        raise HTTPException(409, "Master triage has no ceiling.")
    return _preview(db, team, ceiling)


# --- writes ---------------------------------------------------------------------


@router.post("/teams", response_model=TeamOut, status_code=201, responses=add_result.RESPONSES)
def create_team(body: TeamCreateIn, response: Response, db: Session = Depends(get_db),
                user: User = Depends(require_role(Role.owner))):
    """A new team (201, `X-Add-Result: created`). An active team's name, case
    aside, answers that team unchanged, as its own create did (201,
    `X-Add-Result: existing`): nothing is stored or audited. A 409 here would
    read to a web scanner (OWASP ZAP's User Agent Fuzzer, rule 10104) as a
    replay answering differently from the first create (app/add_result.py).
    The app shows today's "A team with that name already exists." for
    `existing`. A repeat stores nothing, so it is answered before the cap."""
    _check_text("name", body.name)
    _check_text("description", body.description)
    existing = _active_named(db, user.org_id, body.name)
    if existing is not None:
        return add_result.existing(response, _team_out(db, existing, True, _routes(db, user.org_id)))
    if _active_team_count(db, user.org_id) >= MAX_ACTIVE_TEAMS:
        raise HTTPException(409, f"A clinic can have at most {MAX_ACTIVE_TEAMS} active teams.")
    ticket_flow.ensure_clinic_structure(db, user.org_id)
    team = Team(org_id=user.org_id, kind="team", name=body.name, description=body.description or "",
                ceiling=body.ceiling, created_by_id=user.id, created_at=_now(), updated_at=_now())
    db.add(team)
    try:
        db.flush()
    except IntegrityError:
        # Two creates of one name at the same moment both passed the check
        # above; the loser's insert hit `uq_teams_name`. It answers like any
        # repeat (the stored team, `existing`), not 500; any other integrity
        # error (no stored match) is re-raised unchanged (as catalog.py
        # `_add_or_existing`).
        db.rollback()
        existing = _active_named(db, user.org_id, body.name)
        if existing is None:
            raise
        return add_result.existing(response, _team_out(db, existing, True, _routes(db, user.org_id)))
    audit.record(db, user, "team.created", team_id=team.id, ceiling=body.ceiling)
    db.commit()
    db.refresh(team)
    return add_result.created(response, _team_out(db, team, True, {}))


@router.patch("/teams/{team_id}", response_model=TeamOut)
def update_team(team_id: str, body: TeamUpdateIn, db: Session = Depends(get_db),
                user: User = Depends(require_role(Role.owner))):
    """A name or description, and/or a ceiling (with its preview token, and a
    destination when dropping to Lite)."""
    _check_text("name", body.name)
    _check_text("description", body.description)
    team = _team_or_404(db, user, team_id)
    if team.archived_at is not None:
        raise HTTPException(409, "This team is archived.")
    fields = []
    if body.name is not None and body.name != team.name:
        if team.kind in FIXED_NAMES:
            raise HTTPException(409, f"{FIXED_NAMES[team.kind]} keeps its name.")
        if _name_taken(db, user.org_id, body.name, except_id=team.id):
            raise HTTPException(409, "A team with that name already exists.")
        fields.append("name")
    if body.description is not None and body.description != (team.description or ""):
        fields.append("description")
    # No markup in team text: a changed name is a
    # name, a changed description free text; an unchanged one resent passes.
    if "name" in fields:
        markup_guard.check_name("name", body.name)
    if "description" in fields:
        markup_guard.check_text("description", body.description)
    ceiling_change = body.ceiling is not None and body.ceiling != team.ceiling
    destination = None
    if ceiling_change:
        if team.kind == "master_triage":
            raise HTTPException(409, "Master triage has no ceiling.")
        if not body.preview_token:
            raise HTTPException(422, "Review the change first.")
        if body.preview_token != _preview(db, team, body.ceiling).preview_token:
            raise HTTPException(409, "The effect changed. Review it again.")
        if body.ceiling == "lite":
            if not body.destination_team_id:
                raise HTTPException(422, "Choose where this team's tickets and ticket kinds go.")
            destination = _body_team(db, user, body.destination_team_id)
            if destination.id == team.id or not teams_access.is_active_queue(destination):
                raise HTTPException(400, _TEAM_NOT_FOUND)
            if not teams_access.can_work_tickets(db, destination):
                raise HTTPException(409, f"No one on {ticket_flow.team_label(destination) or 'that team'} "
                                         "can answer tickets yet")
    if "name" in fields:
        team.name = body.name
        try:
            db.flush()
        except IntegrityError:
            # A create or rename of the same name committed between `_name_taken` above and this
            # flush; the rename hit `uq_teams_name`. It answers the check's own
            # 409, not 500; any other integrity error is re-raised unchanged
            # (as `create_team`).
            db.rollback()
            if not _name_taken(db, user.org_id, body.name, except_id=team_id):
                raise
            raise HTTPException(409, "A team with that name already exists.")
    if "description" in fields:
        team.description = body.description
    if fields:
        team.updated_at = _now()
        audit.record(db, user, "team.updated", team_id=team.id, fields=fields)
    if ceiling_change:
        previous = team.ceiling
        roles_before = _team_roles(db, team)
        result = ticket_flow.apply_team_change(db, team, {
            "kind": "ceiling", "ceiling": body.ceiling, "actor": user,
            "destination_team_id": destination.id if destination else None})
        roles_after = _team_roles(db, team)
        moved = _acting_audits(db, user, result["before"], result["after"], "ceiling")
        affected = set(moved) | {uid for uid in roles_after if roles_after[uid] != roles_before.get(uid)}
        audit.record(db, user, "team.ceiling_changed", team_id=team.id, **{"from": previous, "to": body.ceiling},
                     affected_count=len(affected))
        _tell(db, affected, team, user, "ceiling", result["before"], result["after"])
    db.commit()
    db.refresh(team)
    return _team_out(db, team, True, _routes(db, user.org_id))


def _team_roles(db: Session, team: Team) -> dict[str, Role | None]:
    ids = [m.user_id for m in db.query(TeamMember).filter(TeamMember.team_id == team.id).all()]
    return {p.id: teams_access.team_role(db, p, team)
            for p in clinic_people(db, team.org_id).filter(User.id.in_(ids or ["-"])).all()}


def _routes(db: Session, org_id: str) -> dict[str, str]:
    return {r.category: r.team_id for r in db.query(TicketRoute).filter(TicketRoute.org_id == org_id).all()}


def _last_team_people(db: Session, team: Team, person_ids=None) -> list[User]:
    """Non-Masters for whom this is their last active team."""
    ids = [m.user_id for m in db.query(TeamMember).filter(TeamMember.team_id == team.id).all()]
    if person_ids is not None:
        ids = [i for i in ids if i in set(person_ids)]
    out = []
    for p in clinic_people(db, team.org_id).filter(User.id.in_(ids or ["-"])).order_by(User.id).all():
        if teams_access.is_master(p):
            continue
        others = [t for t in _person_active_teams(db, team.org_id, p.id) if t.id != team.id]
        if not others:
            out.append(p)
    return out


@router.post("/teams/{team_id}/archive", response_model=TeamOut)
def archive_team(team_id: str, body: TeamArchiveIn = Body(default=TeamArchiveIn()),  # noqa: B008  (an empty body's default; read, never changed)
                 db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    team = _team_or_404(db, user, team_id)
    if team.kind == "master_triage":
        raise HTTPException(409, "Master triage can never be archived.")
    if team.archived_at is not None:
        raise HTTPException(409, "This team is already archived.")
    stranded = _last_team_people(db, team)
    if stranded:
        names = ", ".join(_name(p) for p in stranded)
        raise HTTPException(409, f"This is the only team of: {names}. Place them on another team first.")
    open_count = db.query(func.count(SupportTicket.id)).filter(
        SupportTicket.org_id == team.org_id, SupportTicket.team_id == team.id,
        SupportTicket.status != "resolved").scalar()
    has_routes = db.query(TicketRoute).filter(TicketRoute.org_id == team.org_id,
                                              TicketRoute.team_id == team.id).first() is not None
    destination = _body_team(db, user, body.destination_team_id)
    if destination is not None:
        if destination.id == team.id or not teams_access.is_active_queue(destination):
            raise HTTPException(400, _TEAM_NOT_FOUND)
        if not teams_access.can_work_tickets(db, destination):
            raise HTTPException(409, f"No one on {ticket_flow.team_label(destination) or 'that team'} "
                                     "can answer tickets yet")
    elif open_count or has_routes:
        raise HTTPException(422, "Choose where this team's open tickets and ticket kinds go.")
    result = ticket_flow.apply_team_change(db, team, {
        "kind": "archive", "actor": user, "destination_team_id": destination.id if destination else None})
    _acting_audits(db, user, result["before"], result["after"], "membership")
    audit.record(db, user, "team.archived", team_id=team.id,
                 destination_team_id=destination.id if destination else None,
                 moved_count=result["reconcile"]["moved"])
    _tell(db, result["person_ids"], team, user, "archived", result["before"], result["after"])
    db.commit()
    db.refresh(team)
    return _team_out(db, team, True, _routes(db, user.org_id))


@router.put("/teams/{team_id}/members/{user_id}", response_model=MemberOut)
def put_member(team_id: str, user_id: str, body: MembershipIn = Body(default=MembershipIn()),  # noqa: B008  (an empty body's default; read, never changed)
               db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    """Place a person on a team (which takes them off All staff),
    or change their lead flag. Adding someone to an Advanced team grants
    Advanced, which alerts the clinic's other Masters."""
    # The membership check below runs before the flow's locks, so two adds at
    # once can both insert it; the second runs again and finds the member, as a
    # repeat does, instead of answering 500.
    return once_more_on_clash(db, "team_members_pkey", lambda: _put_member(team_id, user_id, body, db, user),
                              reset=ticket_flow.reset_lock_trace)


def _put_member(team_id: str, user_id: str, body: MembershipIn, db: Session, user: User):
    team = _team_or_404(db, user, team_id)
    person = _person(db, user, user_id)
    if team.kind == "master_triage":
        raise HTTPException(409, "Master triage has no members; its workers are the clinic's Masters.")
    if team.archived_at is not None:
        raise HTTPException(409, "This team is archived.")
    existing = db.get(TeamMember, (team.id, person.id))
    if existing is None:
        if team.kind == "all_staff":
            raise HTTPException(409, "All staff takes no new members. Place people on a team.")
        if len(_person_active_teams(db, user.org_id, person.id)) >= MAX_TEAMS_PER_PERSON \
                and not teams_access.is_master(person):
            raise HTTPException(409, f"A person can be on at most {MAX_TEAMS_PER_PERSON} teams.")
        members = db.query(func.count(TeamMember.user_id)).filter(TeamMember.team_id == team.id).scalar()
        if members >= MAX_MEMBERS_PER_TEAM:
            raise HTTPException(409, f"A team can have at most {MAX_MEMBERS_PER_TEAM} members.")
    if body.is_lead:
        role_there = Role.owner if teams_access.is_master(person) else teams_access.lower(
            person.role, teams_access.CEILING_ROLES.get(team.ceiling, Role.lite))
        if teams_access.rank(role_there) < teams_access.rank(Role.staff):
            raise HTTPException(409, "A lead needs Basic or above on this team.")
    if existing is not None:
        if bool(existing.is_lead) != bool(body.is_lead):
            ticket_flow.apply_team_change(db, team, {"kind": "set_lead", "user_id": person.id,
                                                     "is_lead": body.is_lead, "actor": user})
            audit.record(db, user, "team.lead_changed", team_id=team.id, subject_id=person.id,
                         is_lead=bool(body.is_lead))
            db.commit()
        return next(m for m in _members_out(db, team) if m.user_id == person.id)

    all_staff = [t.id for t in _person_active_teams(db, user.org_id, person.id)
                 if t.kind == "all_staff"] if team.kind == "team" else []
    result = ticket_flow.apply_team_change(db, team, {
        "kind": "add_member", "user_id": person.id, "is_lead": body.is_lead, "actor": user,
        "also_teams": all_staff})
    audit.record(db, user, "team.member_added", team_id=team.id, subject_id=person.id)
    if body.is_lead:
        audit.record(db, user, "team.lead_changed", team_id=team.id, subject_id=person.id, is_lead=True)
    for other in all_staff:
        audit.record(db, user, "team.member_removed", team_id=other, subject_id=person.id)
    _acting_audits(db, user, result["before"], result["after"], "membership")
    _tell(db, [person.id], team, user, "membership", result["before"], result["after"])
    db.commit()
    return next(m for m in _members_out(db, team) if m.user_id == person.id)


@router.delete("/teams/{team_id}/members/{user_id}", status_code=204)
def delete_member(team_id: str, user_id: str, db: Session = Depends(get_db),
                  user: User = Depends(require_role(Role.owner))):
    team = _team_or_404(db, user, team_id)
    person = _person(db, user, user_id)
    if db.get(TeamMember, (team.id, person.id)) is None:
        raise HTTPException(404, "Not a member of this team")
    if team.archived_at is None and _last_team_people(db, team, [person.id]):
        raise HTTPException(409, f"This is the only team of: {_name(person)}. Place them on another team first.")
    result = ticket_flow.apply_team_change(db, team, {"kind": "remove_member", "user_id": person.id, "actor": user})
    audit.record(db, user, "team.member_removed", team_id=team.id, subject_id=person.id)
    _acting_audits(db, user, result["before"], result["after"], "membership")
    _tell(db, [person.id], team, user, "removed", result["before"], result["after"])
    db.commit()
    return Response(status_code=204)


# --- routes -----------------------------------------------------------------------


def _routes_out(db: Session, org_id: str) -> list[RouteOut]:
    teams = {t.id: t for t in db.query(Team).filter(Team.org_id == org_id).all()}
    routes = _routes(db, org_id)
    out = []
    for category in (*ROUTED_CATEGORIES, *LOCKED_CATEGORIES):
        if category in LOCKED_CATEGORIES:
            tri = ticket_flow.triage_team(db, org_id)
            out.append(RouteOut(category=category, team_id=tri.id if tri else None, team_name=ticket_flow.TRIAGE_NAME,
                                locked=True, to_masters=True))
            continue
        team = teams.get(routes.get(category))
        if team is None or not (team.kind == "master_triage" or teams_access.can_work_tickets(db, team)):
            tri = ticket_flow.triage_team(db, org_id)
            out.append(RouteOut(category=category, team_id=tri.id if tri else None,
                                team_name=ticket_flow.TRIAGE_NAME, to_masters=True))
        else:
            out.append(RouteOut(category=category, team_id=team.id, team_name=ticket_flow.team_label(team),
                                to_masters=team.kind == "master_triage"))
    return out


@router.get("/ticket-routes", response_model=list[RouteOut])
def list_ticket_routes(db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite))):
    """Where each kind of ticket goes right now ("Goes to: Referrals team"),
    for the Ask or report drawer. Computed, never written."""
    return _routes_out(db, user.org_id)


@router.put("/ticket-routes", response_model=list[RouteOut])
def put_ticket_routes(body: dict[str, str] = Body(...), db: Session = Depends(get_db),
                      user: User = Depends(require_role(Role.owner))):
    """`{category: team_id}` for routed categories only; the target is Master
    triage or a team that can work tickets, checked under the locks (the
    old and new targets and triage)."""
    if not body or len(body) > len(ROUTED_CATEGORIES):
        raise HTTPException(422, "Name at least one kind of ticket.")
    for category, team_id in body.items():
        if category not in ROUTED_CATEGORIES:
            raise HTTPException(422, "Only directory, prior-auth and question tickets can be routed.")
        if not isinstance(team_id, str) or not team_id.strip() or len(team_id) > 64:
            # An empty id would read as "no team" below; a route always has a team.
            raise HTTPException(422, "A team id is expected.")
    targets = {c: _body_team(db, user, tid) for c, tid in body.items()}
    triage = ticket_flow.ensure_clinic_structure(db, user.org_id)
    existing = {c: db.get(TicketRoute, (user.org_id, c)) for c in body}
    ticket_flow.lock_teams(db, [triage.id, *[t.id for t in targets.values()],
                                *[r.team_id for r in existing.values() if r is not None]])
    # Read again under the locks (triage is in every set, so two saves take
    # turns); read only before them, two first routes of one category could
    # both insert it (a 500).
    existing = {c: db.get(TicketRoute, (user.org_id, c), populate_existing=True) for c in body}
    now = _now()
    for category, target in sorted(targets.items()):
        if target.archived_at is not None or not (target.kind == "master_triage"
                                                  or teams_access.can_work_tickets(db, target)):
            raise HTTPException(409, f"No one on {ticket_flow.team_label(target) or 'that team'} can answer tickets yet")
        row = existing[category]
        previous = row.team_id if row is not None else None
        if previous == target.id:
            continue
        if row is None:
            row = TicketRoute(org_id=user.org_id, category=category, team_id=target.id)
            db.add(row)
        else:
            row.team_id = target.id
        row.updated_at = now
        row.updated_by_id = user.id
        target.updated_at = now
        if previous:
            old = ticket_flow.get_team(db, user.org_id, previous)
            if old is not None:
                old.updated_at = now
        audit.record(db, user, "ticket_route.changed", category=category, from_team_id=previous,
                     to_team_id=target.id, reason="set")
    db.commit()
    return _routes_out(db, user.org_id)
