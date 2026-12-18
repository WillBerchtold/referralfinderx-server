"""Raw activity log viewer + CSV export, for the Master role only. Filter by
event type, by user, and by date range. /analytics/summary covers aggregates;
this covers the raw, filterable, exportable record."""
import csv
import io
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .. import audit
from ..auth import require_role
from ..db import get_db
from ..models import Role, UsageEvent, User

router = APIRouter(tags=["logs"])

# `user_id`, `event_type` and `days` are bounded. A fuzzer's malformed UUID,
# oversized string or absurd range must never reach the ORM filter below --
# FastAPI's own request validation rejects each with a clean 422 before the
# route body runs.
MAX_EVENT_TYPE_LENGTH = 64
# An event type is a fixed code -- lowercase
# letters, digits, `_` and `.`, starting with a letter, at most 64 characters.
# Every real one matches (ALLOWED_EVENT_TYPES, ADMIN_EVENT_TYPES,
# SERVER_EVENT_TYPES, `contributors.account_included`; pinned by
# tests/test_markup_guard.py). Anything else is FastAPI's own 422 before the
# route body runs, so the export never writes a filter it would then show
# back in GET /logs.
EVENT_TYPE_PATTERN = r"^[a-z][a-z0-9_.]{0,63}$"
MAX_DAYS = 3650  # ten years -- generous, but bounded so an absurd range can't
                 # ask the database to scan an unbounded span.

# The export's ceiling and how it reads. Rows are read in chunks of
# EXPORT_CHUNK_ROWS, each in its own short transaction that ends before the
# chunk is written out, and each chunk is one thread-pool hop. A single long
# read would hold its connection while the file streams: a large export can
# then outlive Postgres's 60 s idle-in-transaction cutoff (app/db.py), have its
# connection cut, and make every other request wait for a connection. Loading
# every row as an ORM object has a second cost: the audit commit expires them
# all, and each is then re-read with its own SELECT. tests/test_logs.py pins
# the file's exact bytes.
EXPORT_MAX_ROWS = 50_000
EXPORT_CHUNK_ROWS = 1_000

# A cell opening with =, +, -, or @ gets read as a formula by Excel/Sheets --
# prefix with an apostrophe so an export always round-trips as plain text
# (CSV/formula injection, OWASP-standard mitigation).
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _sanitize_csv_cell(value: str | None) -> str:
    # None is an empty cell: users.email is nullable (a username sign-in has
    # none), and a None here would fail the whole export with a 500.
    if value is None:
        return ""
    return f"'{value}" if value.startswith(_CSV_FORMULA_PREFIXES) else value


def _query(db: Session, org_id: str, event_type: str | None, user_id: str | None, days: int | None):
    q = db.query(UsageEvent).filter(UsageEvent.org_id == org_id)
    if event_type:
        q = q.filter(UsageEvent.event_type == event_type)
    if user_id:
        q = q.filter(UsageEvent.user_id == user_id)
    if days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        q = q.filter(UsageEvent.created_at >= since)
    return q.order_by(UsageEvent.created_at.desc())


def _user_lookup(db: Session, org_id: str) -> dict[str, User]:
    return {u.id: u for u in db.query(User).filter(User.org_id == org_id).all()}


@router.get("/logs")
def list_logs(
    event_type: str | None = Query(default=None, max_length=MAX_EVENT_TYPE_LENGTH, pattern=EVENT_TYPE_PATTERN),
    person: UUID | None = None,
    user_id: UUID | None = Query(default=None, include_in_schema=False),  # older name for `person`
    days: int | None = Query(default=30, ge=1, le=MAX_DAYS),
    limit: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.owner)),
):
    person = person if person is not None else user_id
    q = _query(db, user.org_id, event_type, str(person) if person is not None else None, days)
    total = q.count()
    rows = q.offset(offset).limit(limit).all()
    users = _user_lookup(db, user.org_id)
    return {
        "total": total,
        "rows": [
            {
                "id": r.id,
                "event_type": r.event_type,
                "details": r.details,
                "created_at": r.created_at,
                "user_id": r.user_id,
                "user_email": users[r.user_id].email if r.user_id in users else None,
            }
            for r in rows
        ],
    }


@router.get("/logs/event-types", response_model=list[str])
def list_event_types(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    rows = db.query(UsageEvent.event_type).filter(UsageEvent.org_id == user.org_id).distinct().all()
    return sorted(r[0] for r in rows)


@router.post("/logs/export")
def export_logs(
    event_type: str | None = Query(default=None, max_length=MAX_EVENT_TYPE_LENGTH, pattern=EVENT_TYPE_PATTERN),
    person: UUID | None = None,
    user_id: UUID | None = Query(default=None, include_in_schema=False),  # older name for `person`
    days: int | None = Query(default=None, ge=1, le=MAX_DAYS),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.owner)),
):
    """The log as a CSV file. A POST, with no GET alias: it writes its own
    `logs.exported` audit row, and a GET that writes makes two reads of /logs
    and /analytics differ, which a web scanner such as OWASP ZAP reads as
    answers that vary with the browser. Filters go in the query string."""
    person = person if person is not None else user_id
    user_id_str = str(person) if person is not None else None
    org_id = user.org_id
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None

    def _filtered(*columns):
        # The same filters as _query, with the time window fixed once for the
        # whole export so every chunk reads the same span.
        q = db.query(*columns).filter(UsageEvent.org_id == org_id)
        if event_type:
            q = q.filter(UsageEvent.event_type == event_type)
        if user_id_str:
            q = q.filter(UsageEvent.user_id == user_id_str)
        if since is not None:
            q = q.filter(UsageEvent.created_at >= since)
        return q

    # One short transaction before streaming: where the export ends, how many
    # rows it carries, the emails, and the audit record. Rows written after
    # this point -- this export's own record among them -- have a higher id
    # than `newest_id`, so no chunk ever includes them.
    newest_id = _filtered(func.max(UsageEvent.id)).scalar()
    count = 0
    if newest_id is not None:
        capped = _filtered(UsageEvent.id).filter(UsageEvent.id <= newest_id).limit(EXPORT_MAX_ROWS)
        count = db.query(func.count()).select_from(capped.subquery()).scalar()
    # Through the one pinned users read (tests/test_support_identity.py); read
    # into plain strings before the commit below.
    emails = {uid: u.email for uid, u in _user_lookup(db, org_id).items()}

    # Record the export before streaming it. This is the one export that
    # carries staff email addresses out of the system, so it leaves a trace in
    # the trail it exports. The filters
    # and the count say what left; the rows themselves never go into the
    # record. The export stops at the rows that existed before this record,
    # so it does not contain its own event. The count is of the rows there
    # when the export began: if a prune deletes some while it streams, the
    # file carries fewer rows than the record says. Committed here because a
    # StreamingResponse has no later point on this path where a commit could
    # happen.
    audit.record(db, user, "logs.exported",
                 filter_event_type=event_type, filter_user_id=user_id_str, days=days, rows=count)
    db.commit()

    def _csv_text(rows) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in rows:
            writer.writerow(row)
        return buf.getvalue()

    def _chunks():
        yield _csv_text([["timestamp", "event_type", "user_email", "details"]])
        sent, last_id, last_at = 0, None, None
        while sent < count:
            q = _filtered(UsageEvent.id, UsageEvent.created_at, UsageEvent.event_type,
                          UsageEvent.user_id, UsageEvent.details).filter(UsageEvent.id <= newest_id)
            if last_id is not None:
                # Keyset: strictly after the last row sent, in the export's
                # own order. Compared with the stored time itself (a subquery,
                # not a bound value), so no driver round-trip of a timestamp
                # can move the boundary; if that row has been deleted since
                # (a prune mid-export), the time as read stands in for it, so
                # the export carries on rather than ending early. The extra
                # `<= at` lets the (org_id, created_at) index bound each
                # chunk's scan.
                at = func.coalesce(
                    select(UsageEvent.created_at).where(UsageEvent.id == last_id)
                    .correlate(None).scalar_subquery(),
                    last_at)
                q = q.filter(UsageEvent.created_at <= at,
                             or_(UsageEvent.created_at < at,
                                 and_(UsageEvent.created_at == at, UsageEvent.id < last_id)))
            rows = (q.order_by(UsageEvent.created_at.desc(), UsageEvent.id.desc())
                    .limit(min(EXPORT_CHUNK_ROWS, count - sent)).all())
            # End the read's transaction before the chunk is written out: the
            # connection goes back to the pool, and nothing is left idle in a
            # transaction while the client reads.
            db.commit()
            if not rows:
                break
            sent += len(rows)
            last_id, last_at = rows[-1].id, rows[-1].created_at
            yield _csv_text([
                r.created_at.isoformat(),
                _sanitize_csv_cell(r.event_type),
                _sanitize_csv_cell(emails[r.user_id] if r.user_id in emails else ""),
                _sanitize_csv_cell(str(r.details or {})),
            ] for r in rows)

    return StreamingResponse(
        _chunks(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=referralfinderx-logs.csv"},
    )
