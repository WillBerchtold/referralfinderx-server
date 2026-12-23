"""Master-only report of matches in personal notes, ticket subjects and messages.

The report returns field labels and rule names. A page containing private
note findings records a phi_review.viewed event. The removals section
reads the separate daily sweep's events for this organization.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import (
    audit,
    engine_user,
    phi,
    phi_guard,
    phi_sweep,  # noqa: F401  (unused here; kept so the router loads the same modules as before)
)
from ..auth import require_role
from ..db import get_db
from ..models import Office, PersonalNote, Role, SupportTicket, TicketMessage, UsageEvent, User
from ..system_name import SYSTEM_NAME, shown_name

router = APIRouter(tags=["phi-review"])

# The three things this report scans. Subjects are split out from messages
# rather than folded in because they are a different row with a different id --
# a flagged subject is fixed by editing the ticket, a flagged message by editing
# the thread, and a report that called both "ticket_message" would send a
# reviewer looking for text that is not where it said it was.
KINDS = ("note", "ticket_subject", "ticket_message")

# The same shape of ceiling the rest of the API uses -- a safety bound, not a
# page size. Lower than history.py's 200 on purpose: a page containing notes
# records their ids in an audit row, and `MAX_AUDIT_DETAILS_CHARS` bounds that
# row at 2,000 characters. 100 ids fit inside it with room to spare; 200 would
# be sailing close enough that a future id format could silently truncate the
# record of what was read.
MAX_LIMIT = 100
DEFAULT_LIMIT = 50

# How many rows of each source one request will read before it stops.
#
# The scan is a regex pass in Python over free text, not a query the database
# can answer, so cost is linear in rows and there is no index that changes that.
# At the ceilings the application already enforces -- 1,000 notes per account
# (notes.py) and 200 messages per ticket (tickets.py) -- 5,000 rows per source
# is far above real volumes and still bounds a
# single request to roughly 15,000 short regex passes, which is tens of
# milliseconds. If a source is ever genuinely larger than this, the honest
# answer is that this endpoint needs a stored flag column and a migration, not a
# bigger number here: see `complete` on the response.
MAX_SCAN_ROWS = 5_000

# Rows pulled per round trip while scanning. Keeps the whole table off the
# session identity map at once; the scan only needs a few columns and never
# needs the ORM objects afterwards.
SCAN_BATCH = 500


def _scan(rows, kind: str, build) -> tuple[list[dict], int]:
    """Run the heuristic over `rows`, returning flagged items and rows seen.

    `build` turns one row into the item's non-detector fields. Called only for
    rows that actually flagged, so the per-row cost of a clean scan stays the
    regex pass and nothing else.
    """
    items: list[dict] = []
    seen = 0
    for row in rows:
        seen += 1
        findings = phi.detect(row.text or "")
        if not findings:
            continue
        item = build(row)
        item["kind"] = kind
        item["rules"] = [f.rule for f in findings]
        item["labels"] = [f.label for f in findings]
        # No `samples` -- this screen never shows the matched words. The row's
        # own author reads it in the app they wrote it in; nobody reviewing
        # this report needs to.
        items.append(item)
    return items, seen


def _batched(query, limit: int):
    """Up to `limit` rows from `query`, in SCAN_BATCH-sized round trips.

    `yield_per` rather than manual offset paging: offset paging over a growing
    table can repeat or skip rows between round trips, and a report that
    silently skipped the row it exists to find would be worse than no report.
    """
    return query.limit(limit).yield_per(SCAN_BATCH)


def _label(display_name: Optional[str], username: Optional[str], fallback: Optional[str]) -> str:
    """Who wrote it, as a name a person reads.

    Display names rather than ids or emails, the same choice history.py makes:
    the client has no user directory to resolve an id against, and this report
    has no business carrying staff email addresses when /logs already does and
    is separately gated.

    `fallback` is the name written onto the row at deletion time -- a ticket
    outlives its submitter, so a thread whose author is gone still reads.
    """
    if engine_user.is_engine_username(username or ""):
        return SYSTEM_NAME
    fallback = shown_name(fallback)
    return (phi_guard.safe_label(display_name, phi_guard.PROSE_RULES) or phi_guard.safe_label(username)
            or phi_guard.safe_label(fallback, phi_guard.PROSE_RULES)).strip() or "Unknown"


def _ticket_reference(ticket) -> str:
    """A ticket is named by when it was filed, never by its subject -- the
    subject is exactly the free text this report no longer shows."""
    when = ticket.created_at.date().isoformat() if ticket.created_at else "an unknown date"
    return f"Ticket filed {when}"


# How many of the organization's `phi.swept` events the "removed by the daily
# check" section shows. A ceiling, not a page size -- this section is a recent
# record, not a full history of every sweep this organization has ever run.
MAX_REMOVALS = 100


def _removals(db: Session, org_id: str) -> tuple[list[dict], int]:
    """The organization's most recent daily-sweep clears, newest first.

    Reads `phi.swept` events rather than a table of its own -- the sweep
    (app/phi_sweep.py) already writes one per cleared value, with no text in
    `details`, and reusing it means this section can never disagree with the
    audit trail about what was cleared. The office name is resolved live, so a
    later rename shows correctly; a personal-note removal carries no office
    and no author, since a note's author is gone the moment it is deleted.

    `.limit(MAX_REMOVALS)` plus a separate `.count()`, not `.all()`
    then slicing in Python: this section only ever shows the newest
    `MAX_REMOVALS`, so an organization with years of daily sweeps behind it
    should not have every one of those rows loaded to display the newest
    hundred.
    """
    base = db.query(UsageEvent).filter(UsageEvent.org_id == org_id, UsageEvent.event_type == "phi.swept")
    total = base.count()
    page = (
        base.order_by(UsageEvent.created_at.desc(), UsageEvent.id.desc())
        .limit(MAX_REMOVALS)
        .all()
    )

    office_ids = {d.get("office_id") for r in page if (d := (r.details or {})).get("office_id")}
    offices = {}
    if office_ids:
        offices = {
            o.id: phi_guard.safe_label(o.provider_name)
            for o in db.query(Office).filter(Office.org_id == org_id, Office.id.in_(office_ids)).all()
        }

    out = []
    for row in page:
        details = row.details or {}
        rules = details.get("rules") or []
        office_id = details.get("office_id")
        out.append({
            "when": row.created_at,
            "source": details.get("source", ""),
            "field_label": _field_label(details.get("source", ""), details.get("field", "")),
            "office": (
                {"id": office_id, "name": offices.get(office_id, "")}
                if office_id is not None else None
            ),
            "rules": rules,
            "labels": [_RULE_LABELS.get(rule, rule) for rule in rules],
        })
    return out, total


# rule name -> label, built once from phi.RULES so the removals section shows
# the same wording the review items and the browser warning use, without a
# second hardcoded copy of the list.
_RULE_LABELS = {name: label for name, label, _ in phi.RULES}


def _field_label(source: str, field: str) -> str:
    """A plain label for a sweep source, e.g. 'offices.notes' -> 'Office
    notes'. A 'copy' source's field is already a plain word ('reason',
    'subject') and falls straight through to the raw-field-name fallback
    below, same as anything else this map hasn't been taught, rather than
    raising: a display fallback, not a validation."""
    table = source.split(".", 1)[0]
    return phi_guard.FIELD_LABELS.get((table, field), field or source)


@router.get("/phi-review")
def phi_review(
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    kind: Optional[str] = Query(default=None, max_length=32),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.owner)),
):
    """Free text in this organization that the PHI heuristic flagged.

    Master-only. Personal notes are private to their author everywhere else;
    this is the documented exception, and a page that shows any note writes
    `phi_review.viewed` before returning.

    An unrecognized `kind` is refused rather than answered with an empty page --
    "nothing matched" and "that is not a thing" look identical in a table, and
    only one of them is the caller's to fix. Same rule history.py applies to its
    filters.
    """
    if kind is not None and kind not in KINDS:
        raise HTTPException(400, f"Unknown kind. Expected one of {sorted(KINDS)}")

    items: list[dict] = []
    scanned: dict[str, int] = {}

    if kind in (None, "note"):
        # Scoped through the office join, exactly as notes.py does it:
        # personal_notes carries no org_id, so the office is what ties a note to
        # a tenant. Without this join a note attached to another org's office
        # would appear in this org's report.
        notes = (
            db.query(PersonalNote, Office, User)
            .join(Office, Office.id == PersonalNote.office_id)
            .outerjoin(User, User.id == PersonalNote.user_id)
            .filter(Office.org_id == user.org_id)
            .order_by(PersonalNote.created_at.desc(), PersonalNote.id.desc())
        )
        found, seen = _scan(
            (_NoteRow(n, o, u) for n, o, u in _batched(notes, MAX_SCAN_ROWS)),
            "note",
            lambda r: {
                "id": r.note.id,
                "author": _label(
                    r.author.display_name if r.author else None,
                    r.author.username if r.author else None,
                    None,
                ),
                "reference": phi_guard.safe_label(r.office.provider_name),
                "reference_id": str(r.office.id),
                "created_at": r.note.created_at,
            },
        )
        items += found
        scanned["note"] = seen

    if kind in (None, "ticket_subject"):
        subjects = (
            db.query(SupportTicket, User)
            .outerjoin(User, User.id == SupportTicket.user_id)
            .filter(SupportTicket.org_id == user.org_id)
            .order_by(SupportTicket.created_at.desc(), SupportTicket.id)
        )
        found, seen = _scan(
            (_SubjectRow(t, u) for t, u in _batched(subjects, MAX_SCAN_ROWS)),
            "ticket_subject",
            lambda r: {
                "id": r.ticket.id,
                "author": _label(
                    r.author.display_name if r.author else None,
                    r.author.username if r.author else None,
                    r.ticket.submitted_by_name,
                ),
                "reference": _ticket_reference(r.ticket),
                "reference_id": r.ticket.id,
                "created_at": r.ticket.created_at,
            },
        )
        items += found
        scanned["ticket_subject"] = seen

    if kind in (None, "ticket_message"):
        # Joined to the ticket rather than filtered on the message, because
        # ticket_messages carries no org_id -- the ticket is what scopes it, the
        # same shape as the note/office join above.
        messages = (
            db.query(TicketMessage, SupportTicket, User)
            .join(SupportTicket, SupportTicket.id == TicketMessage.ticket_id)
            .outerjoin(User, User.id == TicketMessage.author_id)
            .filter(SupportTicket.org_id == user.org_id)
            .order_by(TicketMessage.created_at.desc(), TicketMessage.id.desc())
        )
        found, seen = _scan(
            (_MessageRow(m, t, u) for m, t, u in _batched(messages, MAX_SCAN_ROWS)),
            "ticket_message",
            lambda r: {
                "id": r.message.id,
                "author": _label(
                    r.author.display_name if r.author else None,
                    r.author.username if r.author else None,
                    r.message.author_name,
                ),
                "reference": _ticket_reference(r.ticket),
                "reference_id": r.ticket.id,
                "created_at": r.message.created_at,
            },
        )
        items += found
        scanned["ticket_message"] = seen

    # Newest first across all three sources. Sorted here rather than in SQL
    # because the sources are separate queries and the heuristic, not the
    # database, decides which rows survive. `created_at` can be null on a row
    # written before its server_default landed, so it sorts oldest rather than
    # raising on the comparison.
    items.sort(key=lambda i: (i["created_at"] is not None, i["created_at"]), reverse=True)

    total = len(items)
    page = items[offset:offset + limit]

    # Audited on the page actually returned, not on everything the scan found:
    # the record should say what was shown to a human, not what a query touched.
    note_ids = [i["id"] for i in page if i["kind"] == "note"]
    if note_ids:
        audit.record(
            db, user, "phi_review.viewed",
            note_count=len(note_ids),
            note_ids=note_ids,
            # Which rules, so the log says what kind of review this was without
            # ever carrying the text that tripped them.
            rules=sorted({r for i in page if i["kind"] == "note" for r in i["rules"]}),
        )
        # A GET that commits, which is unusual enough to say why: audit.record
        # deliberately does not commit, so that the row lands in the caller's
        # transaction with the action it describes (see app/audit.py). Here the
        # action *is* the read, so this is the commit that makes the record
        # atomic with it. Nothing else in this request writes.
        db.commit()

    removals, removals_total = _removals(db, user.org_id)

    return {
        "total": total,
        "items": page,
        # What the scan actually covered, so an empty report can say "nothing
        # was flagged" rather than leaving the reader to guess whether anything
        # ran. `complete` goes false when a source hit MAX_SCAN_ROWS, which is
        # the difference between "clean" and "clean as far as we looked".
        "scanned": scanned,
        "complete": all(n < MAX_SCAN_ROWS for n in scanned.values()),
        # The rule list, in the browser's order, so the surface can name what it
        # checked for without hardcoding a second copy of the list.
        "rules": list(phi.RULE_NAMES),
        # "Removed by the daily check" -- the organization's own phi.swept
        # events, newest first, capped at MAX_REMOVALS. Never the text.
        "removals": removals,
        "removals_total": removals_total,
    }


class _NoteRow:
    """One scannable row. `text` is what the heuristic reads; the rest is what
    the item is built from.

    These wrappers exist so `_scan` has one attribute to read across three
    sources whose text lives on differently-named columns (`text`, `subject`,
    `body`) -- rather than passing a getter per source and making the scan loop
    the place a typo turns into a silently unscanned table.
    """
    __slots__ = ("note", "office", "author", "text")

    def __init__(self, note, office, author):
        self.note, self.office, self.author = note, office, author
        self.text = note.text


class _SubjectRow:
    __slots__ = ("ticket", "author", "text")

    def __init__(self, ticket, author):
        self.ticket, self.author = ticket, author
        self.text = ticket.subject


class _MessageRow:
    __slots__ = ("message", "ticket", "author", "text")

    def __init__(self, message, ticket, author):
        self.message, self.ticket, self.author = message, ticket, author
        self.text = message.body
