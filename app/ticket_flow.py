"""The ticket flow: the one writer of every ticket row.

This module is the only code that constructs a `SupportTicket`,
`TicketMessage` or `TicketEvent`, or writes a ticket's `status`, `team_id`,
`assignee_id` or `resolved_at` (`tests/test_one_ticket_writer.py` walks
`app/` and the top-level scripts and fails on any other writer).

Every open ticket always satisfies:
- N1: exactly one queue holds it -- an active team that can work tickets,
  or Master triage;
- N2: a queue can work tickets only if it is Master triage or an active team
  (kind team or all_staff) with ceiling Basic or Advanced and at least one
  enabled member whose team role is Basic or above;
- N3: a held ticket's holder is enabled and can work its queue;
- N4: every state names its next actor.

**Locks.** Every write that reads or changes who can work a
queue, or puts a ticket into one, takes row locks in one order -- the
`users` rows it depends on, then every `teams` row it may touch (Master
triage whenever it may route), then the `support_tickets` rows it changes,
each set in id order, each `SELECT ... FOR NO KEY UPDATE`
(`with_for_update(key_share=True)`), re-read with `populate_existing`. The
locks are no-ops on SQLite; `db.info["ticket_lock_trace"]` records each lock
statement's kind and ids so the tests can assert the order on every dialect.

**The safety net.** A `before_flush` listener records who and which teams a
flush changed (role, disabled, a deleted user or membership, a ceiling or an
archive); an
`after_flush_postexec` listener then runs `reconcile` (reason `system`) for
every id no route marked as handled. Both are registered on the `Session`
class at import, as `phi_guard` registers its guard.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import event, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import get_history

from . import audit, markup_guard, phi_guard, teams_access, ticket_tech
from .models import (
    LOCKED_CATEGORIES,
    ROUTED_CATEGORIES,
    ChangeRequest,
    Notification,
    Office,
    Role,
    SupportTicket,
    Team,
    TeamMember,
    TicketEvent,
    TicketMessage,
    TicketRoute,
    User,
    VendorRequest,
)
from .notifications import create_notification

# --- vocabulary ---------------------------------------------------------------

OPEN_STATES = ("open", "in_progress", "waiting")
STATES = OPEN_STATES + ("resolved",)
TRIAGE_REASONS = ("belongs_to_other_team", "needs_master_decision", "might_be_app_problem")
RECONCILE_REASONS = ("removed", "disabled", "deleted", "role_changed", "ceiling", "archived", "system")

CATEGORY_LABELS = {
    "data_problem": "Wrong or missing directory info",
    "prior_auth": "Prior authorization",
    "question": "How do I...? (using ReferralFinderX)",
    "access": "I can't get in, or need different access",
    "bug": "Something in the app is broken",
    "feature_request": "An idea for the app",
    "addition": "Add to the standard lists",
}

# Ticket text limits.
MAX_OPEN_TICKETS_PER_USER = 20
MAX_MESSAGES_PER_TICKET = 200
MAX_SUBJECT = 200
MAX_BODY = 4000
MAX_NOTE = 2000

TRIAGE_NAME = "Master triage"

# The allow-listed page patterns (a copy of the web app's routes in its `src/App.tsx`).
_CONTEXT_ROUTES_FILE = Path(__file__).resolve().parent / "ticket_context_routes.json"
CONTEXT_ROUTES: frozenset[str] = frozenset(
    json.loads(_CONTEXT_ROUTES_FILE.read_text(encoding="utf-8"))["patterns"]
)

# The ids and codes a ticket or team notification may carry.
NOTIFY_NEW = "ticket_new"
NOTIFY_MOVED_IN = "ticket_moved_in"
NOTIFY_ESCALATED = "ticket_escalated"
NOTIFY_ASSIGNED = "ticket_assigned"
NOTIFY_REPLY = "ticket_reply"
NOTIFY_STATUS = "ticket_status_changed"
NOTIFY_TEAM_ACCESS = "team_access_changed"
_STALE_POPUP_TYPES = (NOTIFY_NEW, NOTIFY_MOVED_IN, NOTIFY_ESCALATED)

_EASTERN = ZoneInfo("America/New_York")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# Names the app files under. Kept here so a deleted person whose display name
# happened to match one is still not mistaken for the app: see file_ticket,
# which marks every system ticket's first message as authored by the name
# with no author id.
_SYSTEM_NAMES: dict[str, str] = {"Prior-auth source watch": "Prior-auth source watch",
                                 # The engine's signed messages on a sent ticket.
                                 "Data hygiene engine": "Data hygiene engine"}
ENGINE_NAME = "Data hygiene engine"
# An engine draft a person edited before sending is signed
# "<operator display name> and Data hygiene engine".
_SIGNED_SUFFIX = " and " + ENGINE_NAME


def is_system_author(name: str | None) -> bool:
    """True for a name the app itself writes under (`_SYSTEM_NAMES`), and for an engine draft a person edited and
    sent, "<name> and Data hygiene engine" (a non-blank name before the suffix). The one test of `_SYSTEM_NAMES`
    membership: every reader goes through it."""
    if not isinstance(name, str) or not name:
        return False
    if name in _SYSTEM_NAMES:
        return True
    return name.endswith(_SIGNED_SUFFIX) and bool(name[:-len(_SIGNED_SUFFIX)].strip())


def system_author_clause(column):
    """`is_system_author` spelled in SQL over an author-name column: one of the system names, or ending in
    " and Data hygiene engine" after at least one character (NULL is not a system author)."""
    from sqlalchemy import and_, func, or_

    return or_(column.in_(sorted(_SYSTEM_NAMES)),
               and_(column.like("%" + _SIGNED_SUFFIX), func.length(func.trim(func.substr(
                   column, 1, func.length(column) - len(_SIGNED_SUFFIX)))) > 0))


def engine_signature(signed_by: str | None) -> str:
    """The author name an engine message carries: the engine alone, or "<signed_by> and Data hygiene engine"."""
    who = (signed_by or "").strip()
    return f"{who}{_SIGNED_SUFFIX}" if who else ENGINE_NAME


# --- locks -----------------------------------------------------


def lock_stmt(model, ids: Iterable[str]):
    """`SELECT ... WHERE id IN (...) ORDER BY id FOR NO KEY UPDATE` for one
    table -- the only lock shape this module issues."""
    ids = sorted({i for i in ids if i})
    return (
        select(model).where(model.id.in_(ids)).order_by(model.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


def _trace(db: Session, kind: str, ids) -> None:
    db.info.setdefault("ticket_lock_trace", []).append((kind, tuple(sorted({i for i in ids if i}))))


def _lock(db: Session, model, kind: str, ids) -> dict:
    """Locks the rows of one kind this transaction has not locked yet, in id
    order, re-reading each (`populate_existing`). Users before teams before
    tickets: a lock of an earlier kind after a later one is recorded in
    `ticket_lock_violations` (the lock tests assert it stays empty) -- never
    raised, because a request that failed half way through must not poison
    the next one on a shared test session."""
    wanted = sorted({str(i) for i in ids if i})
    if not wanted:
        return {}
    locked = db.info.setdefault("ticket_locked", {"users": set(), "teams": set(), "tickets": set()})
    new = [i for i in wanted if i not in locked[kind]]
    if new:
        stage = {"users": 0, "teams": 1, "tickets": 2}[kind]
        last = db.info.get("ticket_lock_stage", -1)
        if stage < last and not db.info.get("ticket_lock_relaxed"):
            db.info.setdefault("ticket_lock_violations", []).append((kind, tuple(new)))
        db.info["ticket_lock_stage"] = max(last, stage)
        _trace(db, kind, new)
        db.execute(lock_stmt(model, new)).scalars().all()
        locked[kind].update(new)
    rows = db.query(model).filter(model.id.in_(wanted)).all()
    return {r.id: r for r in rows}


def lock_users(db: Session, ids) -> dict[str, User]:
    return _lock(db, User, "users", ids)


def lock_teams(db: Session, ids) -> dict[str, Team]:
    return _lock(db, Team, "teams", ids)


def lock_tickets(db: Session, ids) -> dict[str, SupportTicket]:
    return _lock(db, SupportTicket, "tickets", ids)


def reset_lock_trace(db: Session) -> None:
    """For tests: forget what this transaction has locked and traced."""
    for key in ("ticket_lock_stage", "ticket_locked", "ticket_lock_trace", "ticket_lock_violations"):
        db.info.pop(key, None)


# --- structure ---------------------------------------------------


def triage_team(db: Session, org_id: str) -> Team | None:
    return db.query(Team).filter(Team.org_id == org_id, Team.kind == "master_triage").first()


def ensure_clinic_structure(db: Session, org_id: str) -> Team:
    """Creates only the Master triage row, and only when none exists, inside a
    SAVEPOINT so two first filings racing `uq_teams_one_triage` both succeed.
    It never creates, refills or re-enables All staff."""
    existing = triage_team(db, org_id)
    if existing is not None:
        return existing
    try:
        with db.begin_nested():
            row = Team(org_id=org_id, kind="master_triage", name=TRIAGE_NAME, description="",
                       ceiling=None, updated_at=_now())
            db.add(row)
            db.flush()
    except IntegrityError:
        pass
    return triage_team(db, org_id)


def get_team(db: Session, org_id: str, team_id: str | None) -> Team | None:
    if not team_id:
        return None
    return db.query(Team).filter(Team.org_id == org_id, Team.id == str(team_id)).first()


def team_label(team: Team | None) -> str:
    """The name to show, resolved when read. `''` means the daily check
    cleared it; the client prints "Unnamed team (name removed)"."""
    if team is None:
        return ""
    return team.name or ""


# --- people and names -------------------------------------------


def people(db: Session, org_id: str, user_ids: Iterable[str]) -> dict[str, dict]:
    """`{user_id: {"name"}}` for one response, batched. The name is the
    display name, else the username."""
    ids = sorted({str(i) for i in user_ids if i})
    if not ids:
        return {}
    rows = db.query(User).filter(User.id.in_(ids), User.org_id == org_id).all()
    out: dict[str, dict] = {}
    for r in rows:
        out[r.id] = {"name": (r.display_name or r.username or "")}
    return out


# --- reading and permission -------------------------------


class Viewer:
    """What one person may do with one ticket, computed once per request."""

    def __init__(self, db: Session, user: User, ticket: SupportTicket, team: Team | None):
        self.user = user
        # A disabled account can never sign in (`auth._usable_account`); the
        # flow refuses one anyway, so a script or a stale session cannot act
        # as a worker or a Master through it.
        enabled = user.disabled_at is None
        self.is_master = enabled and teams_access.is_master(user)
        self.is_raiser = enabled and ticket.user_id is not None and ticket.user_id == user.id
        self.team_role = teams_access.team_role(db, user, team) if team is not None else None
        self.is_worker = teams_access.is_worker(db, user, team)
        self.advanced = self.is_master or (
            self.team_role is not None and teams_access.rank(self.team_role) >= teams_access.rank(Role.steward)
            and team is not None and team.kind != "master_triage")
        # Reads as the clinic's Master: an enabled Master.
        self.reads_as_master = enabled and teams_access.is_master(user)
        self.can_read = self.reads_as_master or self.is_master or self.is_raiser or self.is_worker
        self.reads_notes = self.is_master or self.is_worker or self.reads_as_master


def not_found() -> HTTPException:
    return HTTPException(404, "Ticket not found")


def visible_ticket(db: Session, user: User, ticket_id: str) -> tuple[SupportTicket, Team | None, Viewer]:
    """The ticket and what this caller may do with it; 404 for anything the
    caller may not read (never 403)."""
    ticket = db.query(SupportTicket).filter(
        SupportTicket.id == str(ticket_id), SupportTicket.org_id == user.org_id).first()
    if ticket is None:
        raise not_found()
    team = get_team(db, ticket.org_id, ticket.team_id)
    viewer = Viewer(db, user, ticket, team)
    if not viewer.can_read:
        raise not_found()
    return ticket, team, viewer


def worked_team_ids(db: Session, user: User) -> set[str]:
    """Every queue this person works: teams where their team role is Basic
    or above (and Master triage for a Master)."""
    if user.disabled_at is not None:
        return set()
    if teams_access.is_master(user):
        return {t.id for t in db.query(Team).filter(Team.org_id == user.org_id).all()}
    out = set()
    for team, _member in teams_access.teams_of(db, user):
        if teams_access.is_worker(db, user, team):
            out.add(team.id)
    return out


def can_read(db: Session, user: User, ticket: SupportTicket) -> bool:
    if user is None or user.org_id != ticket.org_id or user.disabled_at is not None:
        return False
    team = get_team(db, ticket.org_id, ticket.team_id)
    return Viewer(db, user, ticket, team).can_read


# --- about-links ------------------------------------------------

ABOUT_KINDS = ("office", "change_request")
_ABOUT_NOT_FOUND = "That item was not found"
_ABOUT_HIDDEN_LABELS = {
    "office": "A linked office (you can't open it)",
    "change_request": "A linked update request (you can't open it)",
}


def _about_object(db: Session, org_id: str, kind: str, about_id):
    try:
        if kind == "office":
            return db.query(Office).filter(Office.org_id == org_id, Office.id == int(about_id)).first()
        if kind == "change_request":
            return db.query(ChangeRequest).filter(
                ChangeRequest.org_id == org_id, ChangeRequest.id == str(about_id)).first()
    except (TypeError, ValueError):
        return None
    return None


def may_read_about(db: Session, user: User | None, kind: str, obj) -> bool:
    """The object's own read rule under the person's acting role. `user=None` is the app itself, which may read none of them."""
    if obj is None:
        return False
    if user is None:
        return False
    if kind == "office":
        return True
    if kind == "change_request":
        return obj.submitted_by == user.id or teams_access.role_at_least(db, user, Role.steward)
    return False


def check_about(db: Session, org_id: str, raiser: User | None, about) -> tuple[str, str, int | None] | None:
    """Validates an about-link for filing: the identical 400 for a missing
    object and for one the raiser may not read, so a 201 against a 400
    reveals nothing."""
    if about is None:
        return None
    kind, about_id, version = about
    if kind not in ABOUT_KINDS or raiser is None:
        raise HTTPException(400, _ABOUT_NOT_FOUND)
    obj = _about_object(db, org_id, kind, about_id)
    if not may_read_about(db, raiser, kind, obj):
        raise HTTPException(400, _ABOUT_NOT_FOUND)
    return kind, str(about_id), version


def about_view(db: Session, viewer: User, ticket: SupportTicket) -> dict | None:
    """The label, resolved for each viewer when read, never stored."""
    kind = ticket.about_kind
    if not kind:
        return None
    obj = _about_object(db, ticket.org_id, kind, ticket.about_id)
    readable = may_read_about(db, viewer, kind, obj)
    if not readable:
        return {"kind": kind, "id": None, "label": _ABOUT_HIDDEN_LABELS.get(kind, "A linked item"),
                "can_open": False}
    if kind == "office":
        where = f" ({obj.location})" if getattr(obj, "location", None) else ""
        label = f"{obj.provider_name or 'Office'}{where}"
    else:
        label = "Update request"
    return {"kind": kind, "id": str(ticket.about_id), "label": label, "can_open": True}


def clean_context_route(value: str | None) -> str:
    """Stored only if exactly one of the allow-listed patterns, else ''."""
    value = value or ""
    return value if value in CONTEXT_ROUTES else ""


# --- events, messages, notifications -----------------------------------------


def _event(db: Session, ticket: SupportTicket, type_: str, actor: User | None, *,
           from_team_id=None, to_team_id=None, subject_user_id=None,
           from_value=None, to_value=None) -> TicketEvent:
    row = TicketEvent(
        org_id=ticket.org_id, ticket_id=ticket.id, type=type_,
        actor_kind="person" if actor is not None else "system",
        actor_id=actor.id if actor is not None else None,
        from_team_id=from_team_id, to_team_id=to_team_id, subject_user_id=subject_user_id,
        from_value=from_value, to_value=to_value, created_at=_now(),
    )
    db.add(row)
    return row


def _message(db: Session, ticket: SupportTicket, author: User | None, body: str, kind: str = "reply",
             author_name: str | None = None) -> TicketMessage:
    row = TicketMessage(ticket_id=ticket.id, author_id=author.id if author else None,
                        author_name=author_name, body=body, kind=kind, created_at=_now())
    db.add(row)
    return row


def _payload(ticket: SupportTicket, **extra) -> dict:
    out = {"ticket_id": ticket.id, "number": ticket.number}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _notify(db: Session, ticket: SupportTicket, recipients: Iterable[User | str], type_: str,
            payload: dict, actor: User | None) -> int:
    """Recipients are checked when the row is written -- nobody is told
    about a ticket they cannot open, of their own action, or while
    disabled."""
    seen: set[str] = set()
    sent = 0
    for r in recipients:
        user = r if isinstance(r, User) else db.get(User, r)
        if user is None or user.id in seen:
            continue
        seen.add(user.id)
        if actor is not None and user.id == actor.id:
            continue
        if user.disabled_at is not None or user.org_id != ticket.org_id:
            continue
        if not can_read(db, user, ticket):
            continue
        create_notification(db, user.id, type_, dict(payload))
        sent += 1
    return sent


def _queue_recipients(db: Session, team: Team) -> tuple[list[User], bool]:
    """Leads of the queue, else its workers; every enabled Master for Master
    triage. The flag is `quiet` for a lead-less All staff."""
    if team.kind == "master_triage":
        return teams_access.people_acting_at_least(db, team.org_id, Role.owner), False
    leads = teams_access.queue_leads(db, team)
    if leads:
        return leads, False
    return teams_access.queue_workers(db, team), team.kind == "all_staff"


def _notify_landing(db: Session, ticket: SupportTicket, team: Team, type_: str, actor: User | None,
                    extra: dict | None = None) -> None:
    recipients, quiet = _queue_recipients(db, team)
    payload = _payload(ticket, category=ticket.category, team_id=team.id,
                       actor_id=actor.id if actor else None, **(extra or {}))
    if quiet:
        payload["quiet"] = True
    _notify(db, ticket, recipients, type_, payload, actor)


def dismiss_stale_popups(db: Session, ticket: SupportTicket) -> int:
    """When a ticket leaves New, every undismissed ticket_new, ticket_moved_in
    and ticket_escalated row for it goes, in the same transaction (6.1)."""
    rows = (
        db.query(Notification)
        .filter(Notification.type.in_(_STALE_POPUP_TYPES), Notification.dismissed_at.is_(None),
                Notification.payload["ticket_id"].as_string() == ticket.id)
        .all()
    )
    now = _now()
    for row in rows:
        row.dismissed_at = now
    return len(rows)


# --- routing ----------------------------------------------------


def _route_row(db: Session, org_id: str, category: str) -> TicketRoute | None:
    return db.get(TicketRoute, (org_id, category))


def route(db: Session, org_id: str, category: str, chosen: Team | None = None) -> tuple[Team, bool]:
    """Where a ticket lands: a locked category goes to Master triage; else a
    chosen team that can work tickets; else the clinic's route if it can;
    else Master triage with `no_worker`. Called under the locks."""
    triage = triage_team(db, org_id) or ensure_clinic_structure(db, org_id)
    if category in LOCKED_CATEGORIES:
        return triage, False
    if chosen is not None:
        if chosen.kind == "master_triage":
            return triage, False
        if teams_access.can_work_tickets(db, chosen):
            return chosen, False
    row = _route_row(db, org_id, category)
    if row is not None:
        target = get_team(db, org_id, row.team_id)
        if target is not None and target.kind == "master_triage":
            return triage, False
        if target is not None and teams_access.can_work_tickets(db, target):
            return target, False
    return triage, True


def _route_candidates(db: Session, org_id: str, category: str, chosen_id: str | None) -> list[str]:
    ids = []
    triage = triage_team(db, org_id)
    if triage is not None:
        ids.append(triage.id)
    if chosen_id:
        ids.append(chosen_id)
    row = _route_row(db, org_id, category)
    if row is not None:
        ids.append(row.team_id)
    return ids


# --- numbering ----------------------------------------------


def _next_number(db: Session, org_id: str) -> int:
    top = db.query(func.max(SupportTicket.number)).filter(SupportTicket.org_id == org_id).scalar()
    return int(top or 0) + 1


# --- filing -------------------------------------------------------------------


def _clean(value: str, field: str, empty_message: str) -> str:
    text = (value or "").strip()
    if not text:
        raise HTTPException(400, empty_message)
    phi_guard.check_text(field, text)
    # The one cleaner every ticket text
    # passes through -- no tag-shaped text ("x < 3" saves).
    markup_guard.check_text(field, text)
    return text


def unresolved_count(db: Session, org_id: str, user_id: str) -> int:
    return (
        db.query(func.count(SupportTicket.id))
        .filter(SupportTicket.org_id == org_id, SupportTicket.user_id == user_id,
                SupportTicket.status != "resolved")
        .scalar()
    )


def file_ticket(db: Session, *, org_id: str, raiser: User | None, category: str, body: str,
                subject: str = "", system_name: str | None = None, team_id: str | None = None,
                about=None, context_route: str | None = "", tech_details=None) -> SupportTicket:
    """File one ticket: `POST /tickets` comes here. The tag-shape check runs before any database
    work; the ticket is numbered, routed, linked and notified like any other.
    Does not commit."""
    if category not in LOCKED_CATEGORIES and category not in ROUTED_CATEGORIES:
        raise HTTPException(422, "Unknown category")
    if raiser is None and not system_name:
        raise ValueError("a ticket with no raiser must name the system that filed it")
    subject = (subject or "").strip() or CATEGORY_LABELS[category]
    subject = subject[:MAX_SUBJECT]
    phi_guard.check_text("subject", subject)
    markup_guard.check_text("subject", subject)
    text = _clean(body, "body", "Write a message before sending it")

    if raiser is not None and unresolved_count(db, org_id, raiser.id) >= MAX_OPEN_TICKETS_PER_USER:
        raise HTTPException(
            429,
            f"You already have {MAX_OPEN_TICKETS_PER_USER} tickets open. Add to an existing one, "
            "or wait for some to be resolved, before filing another.")

    about_link = check_about(db, org_id, raiser, about)
    chosen = None
    if team_id:
        chosen = get_team(db, org_id, team_id)
        if chosen is None or not teams_access.is_active_queue(chosen):
            raise HTTPException(400, "That team was not found")

    ensure_clinic_structure(db, org_id)
    if raiser is not None:
        lock_users(db, [raiser.id])
    lock_teams(db, _route_candidates(db, org_id, category, chosen.id if chosen else None))
    team, no_worker = route(db, org_id, category, chosen)

    ticket = None
    for attempt in (0, 1):
        try:
            with db.begin_nested():
                ticket = SupportTicket(
                    org_id=org_id, user_id=raiser.id if raiser else None,
                    submitted_by_name=system_name if raiser is None else None,
                    category=category, subject=subject, status="open",
                    number=_next_number(db, org_id), team_id=team.id, assignee_id=None,
                    about_kind=about_link[0] if about_link else None,
                    about_id=about_link[1] if about_link else None,
                    about_version=about_link[2] if about_link else None,
                    context_route=clean_context_route(context_route),
                    tech_details=ticket_tech.clean(tech_details),
                )
                db.add(ticket)
                db.flush()
            break
        except IntegrityError:
            ticket = None
            if attempt:
                raise
    _message(db, ticket, raiser, text, "reply", author_name=system_name if raiser is None else None)
    _event(db, ticket, "created", raiser, to_team_id=team.id, to_value="open")
    if no_worker:
        _event(db, ticket, "routed", None, to_team_id=team.id, to_value="no_worker")
    db.flush()
    _notify_landing(db, ticket, team, NOTIFY_NEW, raiser)
    return ticket


# --- the transitions -----------------------------------


def _load_locked(db: Session, actor: User, ticket_id: str, *, extra_users=(), extra_teams=(),
                 may_route=False) -> tuple[SupportTicket, Team | None, Viewer]:
    """Reads the ticket (404 if invisible), then takes the locks in order --
    the actor and any named users, every team the write may touch (triage
    when it may route), then the ticket -- and decides again on the re-read
    rows. Every ticket write passes through here."""
    ticket, team, _viewer = visible_ticket(db, actor, ticket_id)
    lock_users(db, [actor.id, ticket.assignee_id, *extra_users])
    team_ids = [ticket.team_id, *extra_teams]
    if may_route:
        tri = triage_team(db, ticket.org_id) or ensure_clinic_structure(db, ticket.org_id)
        team_ids.append(tri.id)
        row = _route_row(db, ticket.org_id, ticket.category)
        if row is not None:
            team_ids.append(row.team_id)
    lock_teams(db, team_ids)
    before_team = ticket.team_id
    locked = lock_tickets(db, [ticket.id]).get(ticket.id)
    if locked is None:
        raise not_found()
    if locked.team_id != before_team:
        raise HTTPException(409, "This ticket just moved. Reload it and try again.")
    team = get_team(db, locked.org_id, locked.team_id)
    viewer = Viewer(db, actor, locked, team)
    if not viewer.can_read:
        # Visible when read, gone under the lock: a demotion or a move that
        # committed first. The caller already saw the ticket, so this is a
        # refusal, not a 404.
        raise HTTPException(403, "You no longer have access to this ticket.")
    return locked, team, viewer


def _touch(ticket: SupportTicket) -> None:
    ticket.updated_at = _now()


def _set_status(db: Session, ticket: SupportTicket, status: str) -> None:
    previous = ticket.status
    ticket.status = status
    if status == "resolved":
        ticket.resolved_at = _now()
    elif previous == "resolved":
        ticket.resolved_at = None
    _touch(ticket)
    # Keep the Masters' request list current without reading a clinic ticket.
    state = "resolved" if status == "resolved" else "open"
    for req in db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id,
                                             VendorRequest.closed_at.is_(None)).all():
        if req.ticket_state != state:
            req.ticket_state = state
            req.updated_at = _now()


def _message_count(db: Session, ticket: SupportTicket) -> int:
    return db.query(func.count(TicketMessage.id)).filter(TicketMessage.ticket_id == ticket.id).scalar()


def _check_room(db: Session, ticket: SupportTicket) -> None:
    if _message_count(db, ticket) >= MAX_MESSAGES_PER_TICKET:
        raise HTTPException(409, f"This ticket has reached {MAX_MESSAGES_PER_TICKET} messages. "
                                 "Open a new one to carry on.")


def _holder_name(db: Session, ticket: SupportTicket) -> str:
    if not ticket.assignee_id:
        return "Someone"
    row = people(db, ticket.org_id, [ticket.assignee_id]).get(ticket.assignee_id)
    return (row or {}).get("name") or "Someone"


def _holder_eligible(db: Session, ticket: SupportTicket, team: Team | None) -> bool:
    """The holder is enabled and can work the queue."""
    if not ticket.assignee_id or team is None:
        return False
    holder = db.get(User, ticket.assignee_id)
    return holder is not None and teams_access.is_worker(db, holder, team)


def _status_audit(db, actor, ticket, previous, current, reason=None):
    details = {"ticket_id": ticket.id, "previous": previous, "current": current}
    if reason:
        details["reason"] = reason
    audit.record(db, actor, "ticket.status_changed", **details)


def _reroute_if_needed(db: Session, actor: User | None, ticket: SupportTicket, team: Team | None) -> Team:
    """A reopened ticket whose queue can no longer work tickets is routed
    again (`route()` under the locks already taken)."""
    if team is not None and teams_access.can_work_tickets(db, team):
        return team
    new_team, no_worker = route(db, ticket.org_id, ticket.category)
    if team is None or new_team.id != team.id:
        _event(db, ticket, "routed", actor, from_team_id=ticket.team_id, to_team_id=new_team.id,
               to_value="no_worker" if no_worker else "reopened")
        ticket.team_id = new_team.id
        ticket.assignee_id = None
        _notify_landing(db, ticket, new_team, NOTIFY_MOVED_IN, actor, {"reason": "no_worker"})
    return new_team


def add_message(db: Session, actor: User, ticket_id: str, *, body: str, kind: str = "reply",
                ask_raiser: bool = False) -> SupportTicket:
    """A reply, an internal note, or a reply that asks the raiser (4.4, 4.5)."""
    if kind not in ("reply", "note"):
        raise HTTPException(422, "kind must be reply or note")
    limit = MAX_NOTE if kind == "note" else MAX_BODY
    text = _clean(body, "body", "Write a message before sending it")
    if len(text) > limit:
        raise HTTPException(422, f"At most {limit} characters")
    ticket, team, viewer = _load_locked(db, actor, ticket_id, may_route=True)
    _check_room(db, ticket)

    if kind == "note":
        if ask_raiser:
            raise HTTPException(422, "A note cannot ask the raiser")
        if not viewer.reads_notes:
            raise HTTPException(403, "Only people who work this ticket's queue can write internal notes.")
        _message(db, ticket, actor, text, "note")
        _touch(ticket)
        return ticket  # a note never takes and never reopens

    if ask_raiser:
        return _ask_raiser(db, actor, ticket, team, viewer, text)

    previous = ticket.status
    if viewer.is_raiser:
        _message(db, ticket, actor, text, "reply")
        if previous in ("waiting", "resolved"):
            if previous == "resolved":
                team = _reroute_if_needed(db, actor, ticket, team)
            if _holder_eligible(db, ticket, team):
                _set_status(db, ticket, "in_progress")
            else:
                ticket.assignee_id = None
                _set_status(db, ticket, "open")
            _event(db, ticket, "reopened", actor, from_value=previous, to_value=ticket.status)
            _status_audit(db, actor, ticket, previous, ticket.status, "raiser_replied")
        else:
            _touch(ticket)
        # Notifies the holder, else the queue's leads, else its workers.
        if ticket.assignee_id:
            recipients = [ticket.assignee_id]
        else:
            recipients, _q = _queue_recipients(db, team) if team is not None else ([], False)
        _notify(db, ticket, recipients, NOTIFY_REPLY,
                _payload(ticket, actor_id=actor.id, team_id=ticket.team_id), actor)
        return ticket

    # A worker's (or a Master's) reply.
    _message(db, ticket, actor, text, "reply")
    if previous == "resolved":
        team = _reroute_if_needed(db, actor, ticket, team)
        if viewer.is_master or teams_access.is_worker(db, actor, team):
            ticket.assignee_id = actor.id
            _set_status(db, ticket, "in_progress")
        else:
            ticket.assignee_id = None
            _set_status(db, ticket, "open")
        _event(db, ticket, "reopened", actor, from_value="resolved", to_value=ticket.status,
               subject_user_id=ticket.assignee_id)
        _status_audit(db, actor, ticket, "resolved", ticket.status, "reply")
        dismiss_stale_popups(db, ticket)
    elif previous == "open" and not ticket.assignee_id:
        # "Replying takes it".
        ticket.assignee_id = actor.id
        _set_status(db, ticket, "in_progress")
        _event(db, ticket, "taken", actor, subject_user_id=actor.id)
        audit.record(db, actor, "ticket.taken", ticket_id=ticket.id)
        dismiss_stale_popups(db, ticket)
    else:
        _touch(ticket)
    recipients = []
    if ticket.user_id:
        recipients.append(ticket.user_id)
    if ticket.assignee_id and ticket.assignee_id != actor.id:
        recipients.append(ticket.assignee_id)
    _notify(db, ticket, recipients, NOTIFY_REPLY,
            _payload(ticket, actor_id=actor.id, team_id=ticket.team_id), actor)
    if previous == "resolved" and ticket.user_id:
        _notify(db, ticket, [ticket.user_id], NOTIFY_STATUS,
                _payload(ticket, actor_id=actor.id, previous="resolved", current=ticket.status), actor)
    return ticket


def _ask_raiser(db, actor, ticket, team, viewer, text) -> SupportTicket:
    if ticket.user_id is None:
        if ticket.submitted_by_name and not _raiser_was_person(db, ticket):
            raise HTTPException(409, "The app raised this ticket. There is no one to ask.")
        raise HTTPException(409, "The person who raised this ticket is no longer here.")
    if not viewer.reads_notes:
        raise HTTPException(403, "Only people who work this ticket's queue can ask the raiser.")
    if ticket.status not in ("open", "in_progress"):
        raise HTTPException(409, "Only a ticket that is new or being worked on can ask the raiser.")
    if ticket.assignee_id and ticket.assignee_id != actor.id and not viewer.advanced:
        raise HTTPException(403, f"{_holder_name(db, ticket)} is working on this. Ask them, "
                                 "or an Advanced teammate.")
    previous = ticket.status
    _message(db, ticket, actor, text, "reply")
    if not ticket.assignee_id:
        ticket.assignee_id = actor.id
    _set_status(db, ticket, "waiting")
    _event(db, ticket, "asked_raiser", actor, from_value=previous, to_value="waiting",
           subject_user_id=ticket.assignee_id)
    _status_audit(db, actor, ticket, previous, "waiting", "ask_raiser")
    dismiss_stale_popups(db, ticket)
    _notify(db, ticket, [ticket.user_id], NOTIFY_STATUS,
            _payload(ticket, actor_id=actor.id, previous=previous, current="waiting", team_id=ticket.team_id),
            actor)
    return ticket


def _raiser_was_person(db: Session, ticket: SupportTicket) -> bool:
    """A ticket with no raiser id was either the app's (its first message has
    no author and carries the system name) or a person's who was deleted."""
    first = (db.query(TicketMessage).filter(TicketMessage.ticket_id == ticket.id)
             .order_by(TicketMessage.id).first())
    if first is None:
        return False
    return not (first.author_id is None and first.author_name == ticket.submitted_by_name
                and is_system_author(ticket.submitted_by_name))


def is_system_raised(db: Session, ticket: SupportTicket) -> bool:
    return ticket.user_id is None and not _raiser_was_person(db, ticket)


def take(db: Session, actor: User, ticket_id: str) -> SupportTicket:
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if not viewer.reads_notes:
        raise HTTPException(403, "Only people who work this ticket's queue can take it.")
    if ticket.status != "open" or ticket.assignee_id:
        if ticket.assignee_id and ticket.assignee_id != actor.id:
            raise HTTPException(409, f"{_holder_name(db, ticket)} took it")
        raise HTTPException(409, "Only a new ticket can be taken.")
    ticket.assignee_id = actor.id
    _set_status(db, ticket, "in_progress")
    _event(db, ticket, "taken", actor, subject_user_id=actor.id)
    audit.record(db, actor, "ticket.taken", ticket_id=ticket.id)
    dismiss_stale_popups(db, ticket)
    return ticket


def release(db: Session, actor: User, ticket_id: str) -> SupportTicket:
    """Hand back: the holder, Advanced in the team, or a Master."""
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if ticket.status not in ("in_progress", "waiting") or not ticket.assignee_id:
        raise HTTPException(409, "Nobody holds this ticket.")
    if ticket.assignee_id != actor.id and not viewer.advanced:
        if not viewer.reads_notes:
            raise HTTPException(403, "Only people who work this ticket's queue can hand it back.")
        raise HTTPException(403, f"{_holder_name(db, ticket)} is working on this. Only they, an "
                                 "Advanced teammate or a Master can hand it back.")
    holder = ticket.assignee_id
    ticket.assignee_id = None
    _set_status(db, ticket, "open")
    _event(db, ticket, "released", actor, subject_user_id=holder, to_value="handed_back")
    audit.record(db, actor, "ticket.released", ticket_id=ticket.id, reason="handed_back")
    return ticket


def assign(db: Session, actor: User, ticket_id: str, user_id: str) -> SupportTicket:
    """Advanced in the team, or a Master; `user_id` must work the queue."""
    ticket, team, viewer = _load_locked(db, actor, ticket_id, extra_users=[str(user_id)])
    if not viewer.advanced:
        if viewer.reads_notes:
            raise HTTPException(403, "Needs Advanced on this team, or a Master, to assign a ticket.")
        raise HTTPException(403, "Only Advanced people on this team, or a Master, can assign a ticket.")
    if ticket.status not in OPEN_STATES:
        raise HTTPException(409, "A resolved ticket cannot be assigned. Reply to reopen it.")
    assignee = teams_access.clinic_people(db, ticket.org_id).filter(User.id == str(user_id)).first()
    if assignee is None or not teams_access.is_worker(db, assignee, team):
        raise HTTPException(400, "That person cannot work this ticket's queue")
    ticket.assignee_id = assignee.id
    if ticket.status != "waiting":
        _set_status(db, ticket, "in_progress")
    else:
        _touch(ticket)
    _event(db, ticket, "assigned", actor, subject_user_id=assignee.id)
    audit.record(db, actor, "ticket.assigned", ticket_id=ticket.id, subject_id=assignee.id)
    dismiss_stale_popups(db, ticket)
    if assignee.id != actor.id:
        _notify(db, ticket, [assignee], NOTIFY_ASSIGNED,
                _payload(ticket, actor_id=actor.id, team_id=ticket.team_id), actor)
    return ticket


def resolve(db: Session, actor: User, ticket_id: str, reply: str) -> SupportTicket:
    """Resolve with a reply. A raiser who does not work the queue
    resolves as "I don't need this any more" (the matrix's R column)."""
    text = _clean(reply, "reply", "Write a reply before resolving")
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if ticket.status not in OPEN_STATES:
        raise HTTPException(409, "This ticket is already resolved.")
    if not viewer.reads_notes:
        if viewer.is_raiser:
            _check_room(db, ticket)
            _message(db, ticket, actor, text, "reply")
            return _withdraw_locked(db, actor, ticket)
        raise HTTPException(403, "Only people who work this ticket's queue can resolve it.")
    if ticket.assignee_id and ticket.assignee_id != actor.id and not viewer.advanced:
        name = _holder_name(db, ticket)
        raise HTTPException(403, f"{name} is working on this. Reply, or ask {name} or an Advanced "
                                 "teammate to resolve it.")
    _check_room(db, ticket)
    previous = ticket.status
    _message(db, ticket, actor, text, "reply")
    _set_status(db, ticket, "resolved")
    _event(db, ticket, "resolved", actor, from_value=previous, to_value="resolved")
    _status_audit(db, actor, ticket, previous, "resolved")
    dismiss_stale_popups(db, ticket)
    if ticket.user_id:
        _notify(db, ticket, [ticket.user_id], NOTIFY_STATUS,
                _payload(ticket, actor_id=actor.id, previous=previous, current="resolved"), actor)
    return ticket


def withdraw(db: Session, actor: User, ticket_id: str) -> SupportTicket:
    """The raiser's "I don't need this any more"."""
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if not viewer.is_raiser:
        raise HTTPException(403, "Only the person who raised this ticket can withdraw it.")
    if ticket.status not in OPEN_STATES:
        raise HTTPException(409, "This ticket is already resolved.")
    return _withdraw_locked(db, actor, ticket)


def _withdraw_locked(db, actor, ticket) -> SupportTicket:
    previous = ticket.status
    _set_status(db, ticket, "resolved")
    _event(db, ticket, "withdrawn", actor, from_value=previous, to_value="resolved")
    _status_audit(db, actor, ticket, previous, "resolved", "withdrawn")
    dismiss_stale_popups(db, ticket)
    if ticket.assignee_id and ticket.assignee_id != actor.id:
        _notify(db, ticket, [ticket.assignee_id], NOTIFY_STATUS,
                _payload(ticket, actor_id=actor.id, previous=previous, current="resolved"), actor)
    return ticket


def move(db: Session, actor: User, ticket_id: str, team_id: str, note: str = "") -> tuple[SupportTicket, Team]:
    """Advanced in the owning team, or a Master, to any other queue that can
    work tickets. Lands as New with no holder; notes move with it."""
    note = (note or "").strip()
    if note:
        phi_guard.check_text("note", note)
        markup_guard.check_text("note", note)
        if len(note) > MAX_NOTE:
            raise HTTPException(422, f"At most {MAX_NOTE} characters")
    target = get_team(db, actor.org_id, team_id)
    if target is None or not teams_access.is_active_queue(target):
        # Visibility first: an invisible ticket is a 404 before a body id
        # is judged.
        visible_ticket(db, actor, ticket_id)
        raise HTTPException(400, "That team was not found")
    ticket, team, viewer = _load_locked(db, actor, ticket_id, extra_teams=[target.id],
                                        may_route=True)
    if not viewer.advanced:
        if viewer.is_worker:
            raise HTTPException(403, f"Needs Advanced on {team_label(team) or 'this team'}. "
                                     f"You're {teams_access.label(viewer.team_role)} there.")
        raise HTTPException(403, "Only Advanced people on this team, or a Master, can move a ticket.")
    if ticket.status not in OPEN_STATES:
        raise HTTPException(409, "A resolved ticket cannot be moved. Reply to reopen it.")
    if target.id == ticket.team_id:
        raise HTTPException(409, "The ticket is already there.")
    if not teams_access.can_work_tickets(db, target):
        raise HTTPException(409, f"No one on {team_label(target) or 'that team'} can answer tickets yet")
    if note:
        _check_room(db, ticket)
        _message(db, ticket, actor, note, "note")
    from_team = ticket.team_id
    ticket.team_id = target.id
    ticket.assignee_id = None
    _set_status(db, ticket, "open")
    _event(db, ticket, "moved", actor, from_team_id=from_team, to_team_id=target.id, to_value="moved")
    audit.record(db, actor, "ticket.moved", ticket_id=ticket.id, from_team_id=from_team, to_team_id=target.id)
    dismiss_stale_popups(db, ticket)
    _notify_landing(db, ticket, target, NOTIFY_MOVED_IN, actor)
    return ticket, target


def send_to_triage(db: Session, actor: User, ticket_id: str, reason: str,
                   suggested_team_id: str | None = None, note: str = "") -> SupportTicket:
    """Any worker of the owning team."""
    if reason not in TRIAGE_REASONS:
        raise HTTPException(422, "Pick a reason")
    note = (note or "").strip()
    if note:
        phi_guard.check_text("note", note)
        markup_guard.check_text("note", note)
        if len(note) > MAX_NOTE:
            raise HTTPException(422, f"At most {MAX_NOTE} characters")
    suggested = None
    if suggested_team_id:
        suggested = get_team(db, actor.org_id, suggested_team_id)
        if suggested is None or not teams_access.is_active_queue(suggested) or suggested.kind == "master_triage":
            visible_ticket(db, actor, ticket_id)
            raise HTTPException(400, "That team was not found")
    ticket, team, viewer = _load_locked(db, actor, ticket_id, may_route=True)
    if team is not None and team.kind == "master_triage":
        raise HTTPException(409, "This ticket is already with the Masters.")
    if viewer.is_master:
        # A Master is Master triage: they move the ticket instead.
        raise HTTPException(403, "A Master moves a ticket instead of sending it to Master triage.")
    if not viewer.is_worker:
        raise HTTPException(403, "Only people who work this ticket's queue can send it to Master triage.")
    if ticket.status not in OPEN_STATES:
        raise HTTPException(409, "A resolved ticket cannot be sent up. Reply to reopen it.")
    triage = triage_team(db, ticket.org_id)
    if note:
        _check_room(db, ticket)
        _message(db, ticket, actor, note, "note")
    from_team = ticket.team_id
    ticket.team_id = triage.id
    ticket.assignee_id = None
    _set_status(db, ticket, "open")
    ticket.escalated_at = _now()
    ticket.escalated_by_id = actor.id
    # The destination is always Master triage, so `to_team_id` carries the
    # suggested team (the one "Move to ..." button), and `to_value` the reason.
    _event(db, ticket, "sent_to_triage", actor, from_team_id=from_team,
           to_team_id=suggested.id if suggested else None, to_value=reason)
    audit.record(db, actor, "ticket.escalated", ticket_id=ticket.id, reason=reason,
                 suggested_team_id=suggested.id if suggested else None)
    dismiss_stale_popups(db, ticket)
    _notify(db, ticket, teams_access.people_acting_at_least(db, ticket.org_id, Role.owner),
            NOTIFY_ESCALATED,
            _payload(ticket, actor_id=actor.id, reason=reason, category=ticket.category,
                     team_id=suggested.id if suggested else from_team),
            actor)
    return ticket


def change_category(db: Session, actor: User, ticket_id: str, category: str) -> SupportTicket:
    """Master only; no change of queue or state."""
    if category not in LOCKED_CATEGORIES and category not in ROUTED_CATEGORIES:
        raise HTTPException(422, "Unknown category")
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if not viewer.is_master:
        raise HTTPException(403, "Only a Master can change a ticket's category.")
    previous = ticket.category
    if previous == category:
        return ticket
    ticket.category = category
    _touch(ticket)
    _event(db, ticket, "category_changed", actor, from_value=previous, to_value=category)
    audit.record(db, actor, "ticket.category_changed", ticket_id=ticket.id, previous=previous, current=category)
    for req in db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id,
                                             VendorRequest.closed_at.is_(None)).all():
        req.category = category
        req.updated_at = _now()
    return ticket


def mark_seen(db: Session, actor: User, ticket_id: str) -> SupportTicket:
    """Opening a ticket clears the caller's own notes for it and sets the
    ReferralFinderX seen marker (6.1, 5.5). Writes only the caller's rows."""
    ticket, team, viewer = visible_ticket(db, actor, ticket_id)
    now = _now()
    for row in (db.query(Notification)
                .filter(Notification.user_id == actor.id, Notification.dismissed_at.is_(None),
                        Notification.payload["ticket_id"].as_string() == ticket.id)
                .all()):
        row.dismissed_at = now
    for req in db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id).all():
        if viewer.is_master:
            req.masters_seen_at = now
        if viewer.is_raiser:
            req.raiser_seen_at = now
    return ticket


# --- the Masters' request inbox -------------------------


def send_to_vendor(db: Session, actor: User, ticket_id: str) -> tuple[VendorRequest, bool]:
    """Master only, any category, no body. A second press while one is open
    returns the open request (`created` False)."""
    from . import alerts

    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if not viewer.is_master:
        raise HTTPException(403, "Only a Master can send a ticket to ReferralFinderX.")
    open_req = db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id,
                                              VendorRequest.closed_at.is_(None)).first()
    if open_req is not None:
        return open_req, False
    now = _now()
    req = VendorRequest(org_id=ticket.org_id, ticket_id=ticket.id, ticket_number=ticket.number or 0,
                        category=ticket.category,
                        ticket_state="resolved" if ticket.status == "resolved" else "open",
                        sent_by_id=actor.id, sent_at=now, status="sent", owner_note="",
                        updated_at=now)
    # Every writer takes the ticket
    # lock above, but a writer that skips it (a reopen run outside the flow) can open a request between the check
    # and this insert. The insert runs in a savepoint; a collision with uq_vendor_requests_open_ticket rolls back
    # to it and answers as a second press does (the open request, `created` False: the route's 200). Any other
    # integrity failure, or a collision that leaves nothing open to read, still raises.
    try:
        with db.begin_nested():
            db.add(req)
            db.flush()
    except IntegrityError:
        open_req = db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id,
                                                  VendorRequest.closed_at.is_(None)).first()
        if open_req is None:
            raise
        return open_req, False
    _event(db, ticket, "sent_to_vendor", actor, to_value="sent")
    audit.record(db, actor, "ticket.sent_to_vendor", ticket_id=ticket.id, request_id=req.id)
    alerts.write_operator_alert(
        "ticket_received", org_id=ticket.org_id,
        details={"ticket_id": ticket.id, "ref": f"T-{ticket.number}", "category": ticket.category},
        after_commit_of=db)
    return req, True


def withdraw_vendor(db: Session, actor: User, ticket_id: str) -> VendorRequest:
    ticket, team, viewer = _load_locked(db, actor, ticket_id)
    if not viewer.is_master:
        raise HTTPException(403, "Only a Master can withdraw a request to ReferralFinderX.")
    req = db.query(VendorRequest).filter(VendorRequest.ticket_id == ticket.id,
                                         VendorRequest.closed_at.is_(None)).first()
    if req is None:
        raise HTTPException(409, "Nothing is open with ReferralFinderX for this ticket.")
    now = _now()
    req.status = "withdrawn"
    req.closed_at = now
    req.updated_at = now
    _event(db, ticket, "vendor_withdrawn", actor, from_value=None, to_value="withdrawn")
    audit.record(db, actor, "ticket.vendor_withdrawn", ticket_id=ticket.id, request_id=req.id)
    return req


ADDITION_SUBJECTS = {"insurer": "Add an insurer to the standard list", "specialty": "Add a specialty to the standard list",
                     "town": "Add a town to the standard list"}


def file_addition_request(db: Session, actor: User, *, kind: str, text: str = "",
                          lines: Sequence[str] = (), tech_details=None,
                          name_lines: Sequence[str] = ()) -> tuple[SupportTicket, VendorRequest]:
    """One ticket (category `addition`, Master triage), its first message (the text, through
    phi_guard and markup_guard as every ticket text is), the `vendor_requests` row carrying `addition_kind`, the
    `sent_to_vendor` event, the audit row and the content-free `ticket_received` alert (written after the caller's
    commit). The caller checks the role and the kind; this does not commit. The subject is fixed words.

    With `name_lines` (the route's `Specialty: <name>` lines, each already screened) and no
    text, the first message is those lines, one per line, in order; the same ticket, row and alert otherwise."""
    from . import alerts

    if name_lines:
        body = "\n".join(name_lines)
    else:
        body = text.strip()
        if lines:
            body = f"{body}\nLines: {', '.join(lines)}"
    ticket = file_ticket(db, org_id=actor.org_id, raiser=actor, category="addition",
                         subject=ADDITION_SUBJECTS[kind], body=body, tech_details=tech_details)
    now = _now()
    req = VendorRequest(org_id=ticket.org_id, ticket_id=ticket.id, ticket_number=ticket.number or 0,
                        category=ticket.category, ticket_state="open", sent_by_id=actor.id, sent_at=now,
                        status="sent", owner_note="", updated_at=now, addition_kind=kind)
    db.add(req)
    db.flush()
    _event(db, ticket, "sent_to_vendor", actor, to_value="sent")
    audit.record(db, actor, "ticket.sent_to_vendor", ticket_id=ticket.id, request_id=req.id)
    alerts.write_operator_alert(
        "ticket_received", org_id=ticket.org_id,
        details={"ticket_id": ticket.id, "ref": f"T-{ticket.number}", "category": ticket.category},
        after_commit_of=db)
    return ticket, req


# --- the engine on a sent ticket ----


def _engine_locked(db: Session, request_id: str, *, ticket_open: bool = False) -> tuple[VendorRequest, SupportTicket]:
    """The open request and its ticket, the ticket row locked as `_load_locked` locks it (no-op on SQLite), then the
    request row re-read FOR UPDATE (`populate_existing`) and checked again under the locks, so an answer or a close
    that committed after the caller's first read is seen. No `User` actor: the engine is a
    system author. 404 when the request is unknown, closed or withdrawn, and (with `ticket_open`) when the ticket
    is resolved."""
    first = db.get(VendorRequest, str(request_id))
    if first is None:
        raise not_found()
    locked = lock_tickets(db, [first.ticket_id]).get(first.ticket_id)
    req = (db.query(VendorRequest).filter(VendorRequest.id == str(request_id))
           .with_for_update().execution_options(populate_existing=True).one_or_none())
    if req is None or req.closed_at is not None or req.status == "withdrawn":
        raise not_found()
    if locked is None or locked.org_id != req.org_id or locked.id != req.ticket_id:
        raise not_found()
    if ticket_open and locked.status == "resolved":
        raise not_found()
    return req, locked


def engine_locked(db: Session, request_id: str, *, ticket_open: bool = False) -> tuple[VendorRequest, SupportTicket]:
    """The one lock order on an open request's engine flow (send, answer, draft and confirm alike): its ticket row, then its
    request row (`_engine_locked`), then the caller's triage row, then its draft rows. The draft send, the inbox
    answer, the machine draft post and the triage confirm take this first, before any triage or draft row, so two
    of them on one request never wait on each other in opposite orders. Taking it again later in the same
    transaction (`engine_message` does) waits on nothing."""
    return _engine_locked(db, request_id, ticket_open=ticket_open)


def engine_mark_received(db: Session, request_id: str) -> VendorRequest:
    """`sent` -> `received` on an open request, with the `vendor_received` event (actor system). A request already
    past `sent` is left as it is. Changes no ticket status and no assignee; writes no message."""
    req, ticket = _engine_locked(db, request_id)
    if req.status != "sent":
        return req
    now = _now()
    req.status = "received"
    req.updated_at = now
    _event(db, ticket, "vendor_received", None, from_value="sent", to_value="received")
    return req


def engine_message(db: Session, request_id: str, body: str, signed_by: str | None = None) -> TicketMessage:
    """One reply on the ticket of an open request, author NULL and signed "Data hygiene engine" (kind reply), or,
    with `signed_by` (a person edited the engine's draft before sending it), signed
    "<signed_by> and Data hygiene engine". The raiser (and the holder, if any) is notified as for a staff reply.
    Changes no ticket status and no assignee. The body is the caller's text, checked here like any reply."""
    text = _clean(body, "body", "Write a message before sending it")
    if len(text) > MAX_BODY:
        raise HTTPException(422, f"At most {MAX_BODY} characters")
    req, ticket = _engine_locked(db, request_id, ticket_open=True)
    _check_room(db, ticket)
    row = _message(db, ticket, None, text, "reply", author_name=engine_signature(signed_by))
    _touch(ticket)
    recipients = [r for r in (ticket.user_id, ticket.assignee_id) if r]
    _notify(db, ticket, recipients, NOTIFY_REPLY, _payload(ticket, team_id=ticket.team_id), None)
    return row


def engine_resolve(db: Session, request_id: str) -> SupportTicket:
    """The engine's closing reply also resolves the ticket, in the sender's transaction: the
    `resolved` event with actor system, `resolved_at`, and the open requests' `ticket_state`. Call it after
    `engine_message` and before the request is closed. A ticket already resolved is left as it is. No status
    notification: the reply `engine_message` wrote already told the raiser. A clinic reply reopens the ticket as
    for any resolved ticket."""
    _req, ticket = _engine_locked(db, request_id)
    if ticket.status not in OPEN_STATES:
        return ticket
    previous = ticket.status
    _set_status(db, ticket, "resolved")
    _event(db, ticket, "resolved", None, from_value=previous, to_value="resolved")
    dismiss_stale_popups(db, ticket)
    return ticket


def engine_resolved_from(db: Session, ticket: SupportTicket) -> str | None:
    """The status a resolved ticket had before `engine_resolve` closed it, when that is still the ticket's latest
    close (its latest resolved, reopened or withdrawn event is the engine's `resolved`); else None: a person resolved
    or withdrew it, or it is not resolved."""
    if ticket.status != "resolved":
        return None
    last = (db.query(TicketEvent)
            .filter(TicketEvent.ticket_id == ticket.id,
                    TicketEvent.type.in_(("resolved", "reopened", "withdrawn")))
            .order_by(TicketEvent.created_at.desc(), TicketEvent.id.desc()).first())
    if last is None or last.type != "resolved" or last.actor_kind != "system":
        return None
    return last.from_value if last.from_value in OPEN_STATES else "open"


def engine_reopen(db: Session, ticket: SupportTicket, status: str) -> None:
    """A Master's undo of an engine close (operator_triage_autonomy.reopen_engine_close) puts a ticket the engine
    resolved back to `status` (`engine_resolved_from`), with the `reopened` event, actor system. The caller holds the
    ticket lock and has reopened the request first, so `_set_status` marks its `ticket_state` open."""
    _set_status(db, ticket, status)
    _event(db, ticket, "reopened", None, from_value="resolved", to_value=status)


# --- the daily check's text removal ------------------------------------------------


def record_text_removed(db: Session, ticket: SupportTicket, field: str) -> TicketEvent | None:
    """The ticket's `text_removed` event for a cleared subject or reply. A
    removed internal note writes none."""
    if field not in ("subject", "reply"):
        return None
    return _event(db, ticket, "text_removed", None, to_value=field)


# --- reconcile --------------------------------------------------


def _mark_handled(db: Session, team_ids=(), person_ids=()) -> None:
    handled = db.info.setdefault("ticket_reconcile_handled", {"teams": set(), "persons": set()})
    handled["teams"].update(i for i in team_ids if i)
    handled["persons"].update(i for i in person_ids if i)


def reconcile(db: Session, *, org_id: str, team_ids: Sequence[str] = (), person_ids: Sequence[str] = (),
              reason: str = "system", destination_team_id: str | None = None,
              actor: User | None = None) -> dict:
    """Idempotent; runs after the change it follows has been flushed, in the
    same transaction, and reads the flushed rows. Writes nothing when
    nothing needs it. Returns counts."""
    if reason not in RECONCILE_REASONS:
        raise ValueError(f"unknown reconcile reason {reason!r}")
    team_ids = sorted({t for t in team_ids if t})
    person_ids = sorted({p for p in person_ids if p})
    result = {"released": 0, "moved": 0, "routes": 0, "leads": 0, "raiser_gone": 0}
    if not team_ids and not person_ids:
        return result
    triage = triage_team(db, org_id)
    if triage is None:
        return result

    # Teams: every affected team, the destination and triage, in one statement.
    lock_users(db, person_ids)
    teams = lock_teams(db, [*team_ids, destination_team_id, triage.id])
    triage = teams.get(triage.id, triage)
    dead: dict[str, str] = {}
    for tid in team_ids:
        team = teams.get(tid)
        if team is None or team.org_id != org_id or team.kind == "master_triage":
            continue
        if team.archived_at is not None:
            dead[tid] = "archived"
        elif not teams_access.can_work_tickets(db, team):
            dead[tid] = "no_worker"
    destination = teams.get(destination_team_id) if destination_team_id else None
    if destination is None or destination.org_id != org_id or destination.id in dead or not (
            destination.kind == "master_triage" or teams_access.can_work_tickets(db, destination)):
        destination = triage

    # Candidate tickets, then one lock of all of them in id order.
    open_q = db.query(SupportTicket.id).filter(SupportTicket.org_id == org_id,
                                                SupportTicket.status.in_(OPEN_STATES))
    held_ids = set()
    if person_ids:
        held_ids |= {r[0] for r in open_q.filter(SupportTicket.assignee_id.in_(person_ids)).all()}
    if team_ids:
        held_ids |= {r[0] for r in open_q.filter(SupportTicket.team_id.in_(team_ids),
                                                 or_(SupportTicket.assignee_id.isnot(None),
                                                     SupportTicket.status != "open")).all()}
    move_ids = {r[0] for r in open_q.filter(SupportTicket.team_id.in_(list(dead)))} if dead else set()
    gone_q = db.query(SupportTicket.id).filter(SupportTicket.org_id == org_id,
                                               SupportTicket.status == "waiting")
    gone_ids = set()
    if person_ids:
        gone_ids |= {r[0] for r in gone_q.filter(SupportTicket.user_id.in_(person_ids)).all()}
    gone_ids |= {r[0] for r in gone_q.filter(SupportTicket.user_id.is_(None)).all()}
    tickets = lock_tickets(db, held_ids | move_ids | gone_ids)

    def team_of(t):
        return teams.get(t.team_id) or get_team(db, org_id, t.team_id)

    # 1. Release every held ticket whose holder no longer satisfies the holder rule.
    for tid in sorted(held_ids):
        t = tickets.get(tid)
        if t is None or t.status not in OPEN_STATES:
            continue
        if t.assignee_id and _holder_eligible(db, t, team_of(t)):
            continue
        if not t.assignee_id and t.status == "open":
            continue
        holder = t.assignee_id
        t.assignee_id = None
        _set_status(db, t, "open")
        _event(db, t, "released", actor, subject_user_id=holder, to_value=reason)
        result["released"] += 1

    # 2. Lead flags that no longer qualify.
    lead_rows = db.query(TeamMember).filter(TeamMember.is_lead.is_(True), TeamMember.org_id == org_id)
    if team_ids or person_ids:
        lead_rows = lead_rows.filter(or_(TeamMember.team_id.in_(team_ids or ["-"]),
                                         TeamMember.user_id.in_(person_ids or ["-"])))
    for m in lead_rows.all():
        team = teams.get(m.team_id) or get_team(db, org_id, m.team_id)
        person = db.get(User, m.user_id)
        tr = teams_access.team_role(db, person, team) if person is not None and team is not None else None
        if tr is None or teams_access.rank(tr) < teams_access.rank(Role.staff):
            m.is_lead = False
            if team is not None:
                team.updated_at = _now()
            result["leads"] += 1

    # 3. Every team that can no longer work tickets, or was archived.
    for dead_id, why in sorted(dead.items()):
        team = teams[dead_id]
        for tid in sorted(move_ids):
            t = tickets.get(tid)
            if t is None or t.team_id != dead_id or t.status not in OPEN_STATES:
                continue
            t.team_id = destination.id
            t.assignee_id = None
            _set_status(db, t, "open")
            _event(db, t, "moved", actor, from_team_id=dead_id, to_team_id=destination.id, to_value=why)
            dismiss_stale_popups(db, t)
            _notify_landing(db, t, destination, NOTIFY_MOVED_IN, actor, {"reason": why})
            result["moved"] += 1
        for r in db.query(TicketRoute).filter(TicketRoute.org_id == org_id, TicketRoute.team_id == dead_id).all():
            r.team_id = destination.id
            r.updated_at = _now()
            r.updated_by_id = actor.id if actor is not None else None
            result["routes"] += 1
            if actor is not None:
                audit.record(db, actor, "ticket_route.changed", category=r.category,
                             from_team_id=dead_id, to_team_id=destination.id, reason=why)

    # 4. Waiting tickets whose raiser is gone or disabled.
    for tid in sorted(gone_ids):
        t = tickets.get(tid)
        if t is None or t.status != "waiting":
            continue
        if t.user_id is not None:
            raiser = db.get(User, t.user_id)
            if raiser is not None and raiser.disabled_at is None:
                continue
        elif not _raiser_was_person(db, t):
            continue
        if _holder_eligible(db, t, team_of(t)):
            _set_status(db, t, "in_progress")
        else:
            t.assignee_id = None
            _set_status(db, t, "open")
        _event(db, t, "raiser_gone", actor, from_value="waiting", to_value=t.status)
        result["raiser_gone"] += 1
    return result


# --- team and person changes -------------------------------


def _team_member_ids(db: Session, team_id: str) -> list[str]:
    return [m.user_id for m in db.query(TeamMember).filter(TeamMember.team_id == team_id).all()]


def _acting_map(db: Session, org_id: str, user_ids) -> dict[str, Role]:
    return teams_access.bulk_acting_roles(db, org_id, user_ids)


def apply_team_change(db: Session, team: Team, change: dict) -> dict:
    """The one path for a team write that can take a worker away: locks, marks the ids as handled, applies the change, flushes,
    then reconciles on the flushed state. `change["kind"]` is one of
    `ceiling`, `archive`, `add_member`, `set_lead`, `remove_member`.
    Returns `{"before", "after", "reconcile"}` (acting roles per affected
    person). `teams.py` never writes a ticket's status, team or holder."""
    db.flush()  # the caller's own unflushed edits must survive the re-read under the locks
    kind = change["kind"]
    actor = change.get("actor")
    org_id = team.org_id
    person_ids = set()
    if kind in ("add_member", "set_lead", "remove_member"):
        person_ids.add(change["user_id"])
    else:
        person_ids.update(_team_member_ids(db, team.id))
    also_teams = list(change.get("also_teams") or [])
    destination_id = change.get("destination_team_id")
    triage = triage_team(db, org_id) or ensure_clinic_structure(db, org_id)

    lock_users(db, person_ids)
    locked = lock_teams(db, [team.id, destination_id, triage.id, *also_teams])
    team = locked.get(team.id, team)
    before = _acting_map(db, org_id, person_ids)
    _mark_handled(db, [team.id, *also_teams], person_ids)
    now = _now()
    reason = {"ceiling": "ceiling", "archive": "archived", "remove_member": "removed",
              "add_member": "removed", "set_lead": "removed"}[kind]

    if kind == "ceiling":
        team.ceiling = change["ceiling"]
    elif kind == "archive":
        team.archived_at = now
    elif kind == "add_member":
        db.add(TeamMember(org_id=org_id, team_id=team.id, user_id=change["user_id"], team_kind=team.kind,
                          is_lead=bool(change.get("is_lead")), added_at=now,
                          added_by_id=actor.id if actor else None))
        for other_id in also_teams:  # placing someone takes them off All staff
            row = db.get(TeamMember, (other_id, change["user_id"]))
            if row is not None:
                db.delete(row)
                if other_id in locked:
                    locked[other_id].updated_at = now
    elif kind == "set_lead":
        row = db.get(TeamMember, (team.id, change["user_id"]))
        row.is_lead = bool(change.get("is_lead"))
    elif kind == "remove_member":
        row = db.get(TeamMember, (team.id, change["user_id"]))
        if row is not None:
            db.delete(row)
    team.updated_at = now
    db.flush()
    rec = reconcile(db, org_id=org_id, team_ids=[team.id, *also_teams], person_ids=sorted(person_ids),
                    reason=reason, destination_team_id=destination_id, actor=actor)
    after = _acting_map(db, org_id, person_ids)
    return {"before": before, "after": after, "reconcile": rec, "person_ids": sorted(person_ids)}


def apply_person_change(db: Session, person: User, *, role: Role | None = None, disabled: bool | None = None,
                        team_ids: Sequence[str] | None = None, actor: User | None = None) -> dict:
    """`PATCH /users/{id}`'s path for a role, a disable and a set of teams:
    locks the person, every team they are on or join, and triage; applies;
    flushes; reconciles."""
    db.flush()  # the caller's own unflushed edits must survive the re-read under the locks
    org_id = person.org_id
    joining = list(team_ids or [])
    triage = triage_team(db, org_id) or ensure_clinic_structure(db, org_id)
    lock_users(db, [person.id])
    # Read under the person's lock: read
    # before it, two changes at once both added the same membership (a 500).
    current = [m.team_id for m in db.query(TeamMember).filter(TeamMember.user_id == person.id).all()]
    teams = lock_teams(db, [*current, *joining, triage.id])
    before = _acting_map(db, org_id, [person.id])
    _mark_handled(db, [*current, *joining], [person.id])
    now = _now()
    reason = "system"
    if role is not None and teams_access.rank(role) != teams_access.rank(person.role):
        person.role = Role(role)
        reason = "role_changed"
    if disabled is not None:
        if disabled and person.disabled_at is None:
            person.disabled_at = now
            person.sessions_valid_from = now
            reason = "disabled"
        elif not disabled:
            person.disabled_at = None
    joined, left = [], []
    if team_ids is not None:
        wanted = set(joining)
        for tid in current:
            if tid not in wanted:
                row = db.get(TeamMember, (tid, person.id))
                if row is not None:
                    db.delete(row)
                    left.append(tid)
                    if tid in teams:
                        teams[tid].updated_at = now
                    if reason == "system":
                        reason = "removed"
        for tid in joining:
            if tid not in current and tid in teams:
                db.add(TeamMember(org_id=org_id, team_id=tid, user_id=person.id, team_kind=teams[tid].kind,
                                  is_lead=False, added_at=now, added_by_id=actor.id if actor else None))
                joined.append(tid)
                teams[tid].updated_at = now
    db.flush()
    rec = reconcile(db, org_id=org_id, team_ids=[*current, *joining], person_ids=[person.id],
                    reason=reason if reason != "system" else "role_changed", actor=actor)
    after = _acting_map(db, org_id, [person.id])
    return {"before": before, "after": after, "reconcile": rec, "joined": joined, "left": left}


def before_person_delete(db: Session, person: User, *, actor: User | None = None) -> list[str]:
    """`delete_user`'s step before the delete: releases every
    ticket they hold (naming them while their row exists), moves their
    waiting tickets on, freezes their name onto their tickets, messages and
    events, clears every reference the database would refuse, and removes
    their memberships. Returns the teams they were on, for the reconcile
    after the delete."""
    db.flush()
    org_id = person.org_id
    label = person.display_name or person.username or ""
    team_ids = [m.team_id for m in db.query(TeamMember).filter(TeamMember.user_id == person.id).all()]
    triage = triage_team(db, org_id)
    lock_users(db, [person.id])
    lock_teams(db, [*team_ids, triage.id if triage else None])
    _mark_handled(db, team_ids, [person.id])

    held = {r[0] for r in db.query(SupportTicket.id).filter(
        SupportTicket.org_id == org_id, SupportTicket.assignee_id == person.id).all()}
    waiting = {r[0] for r in db.query(SupportTicket.id).filter(
        SupportTicket.org_id == org_id, SupportTicket.user_id == person.id,
        SupportTicket.status == "waiting").all()}
    tickets = lock_tickets(db, held | waiting)
    for tid in sorted(held):
        t = tickets.get(tid)
        if t is None:
            continue
        t.assignee_id = None
        if t.status in ("in_progress", "waiting"):
            _set_status(db, t, "open")
        _event(db, t, "released", actor, subject_user_id=person.id, to_value="deleted")
    for tid in sorted(waiting):
        t = tickets.get(tid)
        if t is None or t.status != "waiting":
            continue
        if t.assignee_id and _holder_eligible(db, t, get_team(db, org_id, t.team_id)):
            _set_status(db, t, "in_progress")
        else:
            t.assignee_id = None
            _set_status(db, t, "open")
        _event(db, t, "raiser_gone", actor, from_value="waiting", to_value=t.status)
    db.flush()

    # Freeze the name (today's rule: these columns only speak for the dead).
    db.query(SupportTicket).filter(SupportTicket.user_id == person.id).update(
        {"submitted_by_name": label}, synchronize_session=False)
    db.query(TicketMessage).filter(TicketMessage.author_id == person.id).update(
        {"author_name": label}, synchronize_session=False)
    db.query(TicketEvent).filter(TicketEvent.actor_id == person.id).update(
        {"actor_name": label, "actor_id": None}, synchronize_session=False)
    db.query(TicketEvent).filter(TicketEvent.subject_user_id == person.id).update(
        {"subject_user_name": label, "subject_user_id": None}, synchronize_session=False)
    # References the database would otherwise refuse (they have no ON DELETE
    # action on SQLite or in the model): SET NULL by hand.
    db.query(Team).filter(Team.created_by_id == person.id).update(
        {"created_by_id": None}, synchronize_session=False)
    db.query(TeamMember).filter(TeamMember.added_by_id == person.id).update(
        {"added_by_id": None}, synchronize_session=False)
    db.query(TicketRoute).filter(TicketRoute.updated_by_id == person.id).update(
        {"updated_by_id": None}, synchronize_session=False)
    db.query(VendorRequest).filter(VendorRequest.sent_by_id == person.id).update(
        {"sent_by_id": None}, synchronize_session=False)
    for row in db.query(TeamMember).filter(TeamMember.user_id == person.id).all():
        db.delete(row)
    db.flush()
    return team_ids


def after_person_delete(db: Session, org_id: str, person_id: str, team_ids: Sequence[str],
                        actor: User | None = None) -> dict:
    """The reconcile after `db.delete(user)` and the flush."""
    return reconcile(db, org_id=org_id, team_ids=team_ids, person_ids=[person_id], reason="deleted",
                     actor=actor)


# --- the safety net: flush listeners ------------------------------


def _pending(session: Session, org_id: str) -> dict:
    root = session.info.setdefault("ticket_reconcile_pending", {})
    return root.setdefault(org_id, {"teams": set(), "persons": set()})


def _changed(obj, attr: str) -> bool:
    hist = get_history(obj, attr)
    return bool(hist.added or hist.deleted)


def _before_flush(session: Session, flush_context, instances) -> None:
    if session.info.get("_ticket_reconciling"):
        return
    now = _now()
    with session.no_autoflush:
        for obj in list(session.new):
            if isinstance(obj, TeamMember):
                team = session.get(Team, obj.team_id)
                if team is not None:
                    team.updated_at = now
        for obj in list(session.dirty):
            if isinstance(obj, User) and (_changed(obj, "role") or _changed(obj, "disabled_at")):
                pend = _pending(session, obj.org_id)
                pend["persons"].add(obj.id)
                pend["teams"].update(m.team_id for m in session.query(TeamMember).filter(
                    TeamMember.user_id == obj.id).all())
            elif isinstance(obj, Team) and (_changed(obj, "ceiling") or _changed(obj, "archived_at")):
                _pending(session, obj.org_id)["teams"].add(obj.id)
        for obj in list(session.deleted):
            if isinstance(obj, User):
                pend = _pending(session, obj.org_id)
                pend["persons"].add(obj.id)
                pend["teams"].update(m.team_id for m in session.query(TeamMember).filter(
                    TeamMember.user_id == obj.id).all())
            elif isinstance(obj, TeamMember):
                pend = _pending(session, obj.org_id)
                pend["teams"].add(obj.team_id)
                pend["persons"].add(obj.user_id)
                team = session.get(Team, obj.team_id)
                if team is not None and team not in session.deleted:
                    team.updated_at = now


def _after_flush_postexec(session: Session, flush_context) -> None:
    if session.info.get("_ticket_reconciling"):
        return
    pending = session.info.pop("ticket_reconcile_pending", None)
    if not pending:
        return
    handled = session.info.get("ticket_reconcile_handled", {"teams": set(), "persons": set()})
    session.info["_ticket_reconciling"] = True
    relaxed = session.info.get("ticket_lock_relaxed")
    session.info["ticket_lock_relaxed"] = True
    try:
        for org_id, sets in pending.items():
            teams = sets["teams"] - handled["teams"]
            persons = sets["persons"] - handled["persons"]
            if teams or persons:
                reconcile(session, org_id=org_id, team_ids=sorted(teams), person_ids=sorted(persons),
                          reason="system")
    finally:
        session.info.pop("_ticket_reconciling", None)
        if relaxed is None:
            session.info.pop("ticket_lock_relaxed", None)


def _clear_marks(session: Session, *args) -> None:
    for key in ("ticket_reconcile_pending", "ticket_reconcile_handled", "ticket_lock_stage",
                "ticket_locked"):
        session.info.pop(key, None)


def register_listeners() -> None:
    """Idempotent (event.listen of the same function twice is a no-op)."""
    for name, fn in (("before_flush", _before_flush), ("after_flush_postexec", _after_flush_postexec),
                     ("after_commit", _clear_marks), ("after_soft_rollback", _clear_marks)):
        if not event.contains(Session, name, fn):
            event.listen(Session, name, fn)


register_listeners()


# --- lists, counts, overdue -----------------------------

WORK_START_HOUR = 8
WORK_END_HOUR = 17
_WORK_DAY_HOURS = WORK_END_HOUR - WORK_START_HOUR


def working_hours_between(start: datetime, end: datetime) -> float:
    """Working time between two instants: Monday to Friday, 8:00 to 17:00 US
    Eastern, no holidays. A pure function."""
    start, end = _aware(start), _aware(end)
    if start is None or end is None or end <= start:
        return 0.0
    s = start.astimezone(_EASTERN)
    e = end.astimezone(_EASTERN)
    total = 0.0
    day = s.date()
    while day <= e.date():
        if day.weekday() < 5:
            open_at = datetime(day.year, day.month, day.day, WORK_START_HOUR, tzinfo=_EASTERN)
            close_at = datetime(day.year, day.month, day.day, WORK_END_HOUR, tzinfo=_EASTERN)
            lo = max(open_at, s)
            hi = min(close_at, e)
            if hi > lo:
                total += (hi - lo).total_seconds() / 3600.0
        day = day + timedelta(days=1)
    return total


def working_days_between(start: datetime, end: datetime) -> float:
    return working_hours_between(start, end) / _WORK_DAY_HOURS


_STATE_EVENTS = ("created", "routed", "taken", "assigned", "released", "moved", "sent_to_triage",
                 "asked_raiser", "resolved", "reopened", "withdrawn", "raiser_gone", "migrated")


def overdue_reason(ticket: SupportTicket, events: list[TicketEvent], messages: list[TicketMessage],
                   team: Team | None, now: datetime | None = None) -> str | None:
    """Computed when read, never written. For a migrated ticket
    every clock starts at its `migrated` event."""
    now = _aware(now) or _now()
    if ticket.status == "resolved":
        return None
    migrated = [e for e in events if e.type == "migrated"]
    floor = _aware(migrated[0].created_at) if migrated else None

    def since(t):
        t = _aware(t)
        if floor is not None and (t is None or t < floor):
            return floor
        return t

    if ticket.escalated_at is not None and migrated:
        acted = [e for e in events if e.type != "migrated" and e.actor_kind == "person"]
        if not acted and _aware(ticket.escalated_at) <= floor:
            return "escalated_before_upgrade"
    moves = [e for e in events if e.type == "moved"]
    if len(moves) >= 3:
        return "moved_often"
    state_events = [e for e in events if e.type in _STATE_EVENTS]
    entered = since(max((_aware(e.created_at) for e in state_events), default=_aware(ticket.created_at)))
    if ticket.status == "open":
        if working_days_between(entered, now) > 2:
            return "new_in_triage" if team is not None and team.kind == "master_triage" else "new_in_team"
    elif ticket.status == "in_progress":
        worker_msgs = [_aware(m.created_at) for m in messages
                       if m.author_id and m.author_id != ticket.user_id]
        last = max([entered, *[since(m) for m in worker_msgs]])
        last_event = max((_aware(e.created_at) for e in events), default=None)
        if last_event is not None:
            last = max(last, since(last_event))
        if working_days_between(last, now) > 4:
            return "no_progress"
    elif ticket.status == "waiting":
        if working_days_between(entered, now) > 5:
            return "no_reply"
    return None


def preview_token(team: Team, affected: Sequence) -> str:
    """A hash of the affected set and the team's `updated_at`."""
    payload = json.dumps({"updated_at": str(_aware(team.updated_at)), "affected": list(affected)},
                         sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]
