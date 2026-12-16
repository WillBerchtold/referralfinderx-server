"""Close an office on a later day.

A steward approves a `close_office` request as today. When its `closed_on` is after today (Eastern), the
approval stores one `office_scheduled_closures` row and changes nothing on the office: it stays open, in the
results and in every count, until its day. This module's hourly pass (`apply_due`) then closes each office whose
day has come, through `apply_closure`, the same closing write the approval makes for a day today or past: the
office's flag, its `office_closures` row (reason, notes and successor read from the approved request's payload with
the approval's own guards), the touch stamp and one audit row, signed by the organization's data hygiene engine
account. The scheduled row is deleted in the same commit, one commit per office, so a second run changes nothing.

Clinic-local only: nothing here reads or writes the master, files an engine job or leaves a hint.

"Today" for closures is the Eastern day (`today_eastern`); a closure opens at the start of its day, Eastern. A day
more than `MAX_DAYS_AHEAD` days after today is refused (`TOO_FAR`).

The pass runs inside the API process (started with the app in app/main.py), once an hour, unless `SCHEDULED_CLOSURES=0`. Two
processes may run it at once: each office's row is taken with `FOR UPDATE SKIP LOCKED` (Postgres), so one of them
closes it and the other skips it. Logger `app.scheduled_closures`: one INFO line per pass with counts only.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from . import audit, engine_user, touch
from .models import ChangeRequest, Office, OfficeClosure, OfficeScheduledClosure, Organization, User

EASTERN = ZoneInfo("America/New_York")
TABLE = OfficeScheduledClosure.__tablename__
MAX_DAYS_AHEAD = 365
TOO_FAR = "Pick a closing day within a year from today"
ALREADY_SCHEDULED = "This office already has a closing day. Cancel it first to pick another."
NOT_SCHEDULED = "This office has no closing day"
ENV_SWITCH = "SCHEDULED_CLOSURES"
INTERVAL_SECONDS = 3600
INITIAL_DELAY_SECONDS = 60.0
APPLIED_EVENT = "scheduled_closure.applied"
CANCELLED_EVENT = "scheduled_closure.cancelled"
DROPPED_EVENT = "scheduled_closure.dropped"
# How a closing day ended, by its audit row: what the history reads for a close event (`schedule_ended`).
END_EVENTS = {APPLIED_EVENT: "applied", CANCELLED_EVENT: "cancelled", DROPPED_EVENT: "dropped"}
OUTCOMES = ("closed", "dropped", "skipped", "failed")

logger = logging.getLogger("app.scheduled_closures")


def today_eastern(now: datetime | None = None) -> date:
    """The Eastern calendar day at `now` (default: this moment). The one "today" closures use."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(EASTERN).date()


def latest_closing_day(today: date) -> date:
    """The furthest day a closure may be set for: one year ahead (365 days after `today` is allowed, 366 is not)."""
    return today + timedelta(days=MAX_DAYS_AHEAD)


def seconds_until_next_run(now: datetime | None = None, interval_seconds: int = INTERVAL_SECONDS) -> float:
    """How long the loop sleeps after a pass: the hour, or less when the next Eastern midnight comes sooner (plus
    5 s, so the pass runs just after it), so an office closes at the start of its day, not up to an hour later.
    Midnight is built in the Eastern zone, so a daylight-saving change in between is counted right."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    midnight = datetime.combine(today_eastern(now) + timedelta(days=1), time(0), tzinfo=EASTERN)
    return min(float(interval_seconds), (midnight - now).total_seconds() + 5.0)


def enabled() -> bool:
    """The hourly pass runs unless SCHEDULED_CLOSURES is exactly "0" (read at start-up)."""
    return os.environ.get(ENV_SWITCH) != "0"


def scheduled_for(db: Session, office_id: int) -> OfficeScheduledClosure | None:
    return db.query(OfficeScheduledClosure).filter(OfficeScheduledClosure.office_id == office_id).first()


def schedule(db: Session, office: Office, cr: ChangeRequest, approver: User, effective_on: date,
             at: datetime) -> OfficeScheduledClosure:
    """Store an approved closure for a later day. Nothing on the office changes. No commit."""
    row = OfficeScheduledClosure(
        office_id=office.id, org_id=office.org_id, effective_on=effective_on,
        change_request_id=cr.id, approved_by_id=approver.id, approved_at=at,
    )
    db.add(row)
    return row


def apply_closure(db: Session, office: Office, *, closed_on: date, reason: str, notes: str,
                  successor_office_id: int | None, recorded_by_id: str | None, actor: User, at: datetime) -> None:
    """The one closing write, shared by an approval (a day today or past) and the pass: the office's flag, its
    closure row and the touch stamp. `recorded_by_id` is the steward who approved it; `actor` is who made the
    change now (the steward, or the engine on the day). No commit."""
    before = office.is_closed
    office.is_closed = True
    closure = db.query(OfficeClosure).filter_by(office_id=office.id).first()
    if closure is None:
        closure = OfficeClosure(office_id=office.id)
        db.add(closure)
    closure.closed_on = closed_on
    closure.reason = reason
    closure.notes = notes
    closure.successor_office_id = successor_office_id
    # The steward who approved it, not the person who proposed it -- the record of who made the closure official.
    closure.recorded_by_id = recorded_by_id
    touch.mark_touched(db, office, "is_closed", actor, before, at=at)


def _payload_values(db: Session, row: OfficeScheduledClosure, office: Office) -> dict:
    """Reason, notes and successor from the approved request, through the approval's own guards. A successor that
    no longer resolves becomes null. A request that is gone (its row deleted) leaves the values blank."""
    from .routers.change_requests import closure_values  # local import: the router imports this module

    cr = db.get(ChangeRequest, row.change_request_id) if row.change_request_id else None
    payload = cr.payload if cr is not None and isinstance(cr.payload, dict) else None
    if payload is None:
        return {"reason": "", "notes": "", "successor_office_id": None}
    values = closure_values(db, payload, office, office.org_id, successor_may_lapse=True)
    return {k: values[k] for k in ("reason", "notes", "successor_office_id")}


def _apply_one(db: Session, office_id: int, today: date, at: datetime) -> str:
    """One office, in the caller's transaction. Returns one of OUTCOMES (never "failed")."""
    row = (db.query(OfficeScheduledClosure)
           .filter(OfficeScheduledClosure.office_id == office_id, OfficeScheduledClosure.effective_on <= today)
           .with_for_update(skip_locked=True)
           .populate_existing()
           .first())
    if row is None:
        return "skipped"  # another process has it, or it was cancelled since the list was read
    office = (db.query(Office).filter(Office.id == office_id)
              .with_for_update().populate_existing().first())
    org = db.get(Organization, row.org_id)
    if office is None or office.org_id != row.org_id or office.is_closed or org is None or org.kind == "core":
        # Not an open office of the same clinic any more: nothing to close. The row goes, with one audit row
        # (ids only) signed by the clinic's engine account so the history can say the closing day ended; nothing
        # else changes. Never in the master, which has no engine account and never had a closing day.
        if org is not None and org.kind != "core":
            engine = db.get(User, engine_user.get_or_create(db, row.org_id))
            audit.record(db, engine, DROPPED_EVENT, office_id=row.office_id, request_id=row.change_request_id,
                         closing_on=row.effective_on.isoformat())
        db.delete(row)
        return "dropped"
    values = _payload_values(db, row, office)
    engine_id = engine_user.get_or_create(db, office.org_id)
    engine = db.get(User, engine_id)
    apply_closure(db, office, closed_on=row.effective_on, reason=values["reason"], notes=values["notes"],
                  successor_office_id=values["successor_office_id"], recorded_by_id=row.approved_by_id,
                  actor=engine, at=at)
    audit.record(db, engine, APPLIED_EVENT, office_id=office.id, request_id=row.change_request_id,
                 closed_on=row.effective_on.isoformat())
    db.delete(row)
    return "closed"


def _ensure_engine_users(db: Session, org_ids: list[str]) -> None:
    """Each clinic's engine account, made in its own short commit before any office row is taken: two processes
    making the same account at once collide on its unique name, and the loser simply finds the winner's (the
    collision is never inside an office's transaction, where it would cost that office this pass)."""
    for org_id in org_ids:
        try:
            org = db.get(Organization, org_id)
            if org is not None and org.kind != "core":
                engine_user.get_or_create(db, org_id)
                db.commit()
        except Exception:  # the other process made it first; the office's own call finds it
            db.rollback()
        finally:
            db.rollback()


def apply_due(db: Session, today: date | None = None, *, now: datetime | None = None) -> dict:
    """Close every office whose scheduled day is `today` (Eastern) or earlier. One commit per office; an office
    that fails is rolled back alone, keeps its row and is counted. Idempotent. Returns the counts."""
    today = today or today_eastern(now)
    found = (db.query(OfficeScheduledClosure.office_id, OfficeScheduledClosure.org_id)
             .filter(OfficeScheduledClosure.effective_on <= today)
             .order_by(OfficeScheduledClosure.office_id).all())
    due = [oid for oid, _org in found]
    db.rollback()  # the list read ends here; each office gets its own transaction
    _ensure_engine_users(db, sorted({org for _oid, org in found}))
    counts = {"due": len(due), **{k: 0 for k in OUTCOMES}}
    for office_id in due:
        try:
            outcome = _apply_one(db, office_id, today, now or datetime.now(timezone.utc))
            db.commit()
        except Exception as exc:  # never str(exc): it could carry a value
            db.rollback()
            counts["failed"] += 1
            # ERROR, so a log monitor counts it. Counts and the type only.
            logger.error("scheduled closures: an office was not closed (%s); due=%d failed=%d",
                         type(exc).__name__, counts["due"], counts["failed"])
            continue
        counts[outcome] += 1
    return counts


def run_once() -> dict:
    """One pass on the API's own database."""
    from .db import SessionLocal

    db = SessionLocal()
    try:
        return apply_due(db)
    finally:
        db.close()


def log_counts(counts: dict) -> None:
    logger.info("scheduled closures: due=%d closed=%d dropped=%d skipped=%d failed=%d",
                counts["due"], counts["closed"], counts["dropped"], counts["skipped"], counts["failed"])


async def run_forever(interval_seconds: int = INTERVAL_SECONDS, *,
                      initial_delay_seconds: float = INITIAL_DELAY_SECONDS) -> None:
    """The loop the app starts at startup: a pass, then a sleep to the next Eastern midnight or an hour, whichever is
    sooner (`seconds_until_next_run`). Each pass runs on a worker thread. Errors are logged by type and swallowed;
    only cancellation (app shutdown) ends it."""
    interval = max(1, int(interval_seconds))
    await asyncio.sleep(max(0.0, initial_delay_seconds))
    while True:
        try:
            log_counts(await asyncio.to_thread(run_once))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("scheduled closures: a pass failed (%s)", type(exc).__name__)
        await asyncio.sleep(max(1.0, seconds_until_next_run(interval_seconds=interval)))
