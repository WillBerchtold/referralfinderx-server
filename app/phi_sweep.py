"""The daily sweep: clear stored values that look like patient information,
the once-a-day backstop behind the door check in `app/phi_guard.py`.

The sweep uses the field rules in phi_guard for stored prose, typed fields,
change-request keys and values, and selected copies. It reports identity and
administrative matches for manual correction.

- **A stored value longer than `phi.MAX_INPUT_CODEPOINTS` (20,000 code
  points) is never scanned at all.** `phi.detect` itself never looks past
  that ceiling (it answers one `rule="too_long"` `Finding` instead; see
  `phi.TOO_LONG_LABEL`), but this module checks the length itself first
  (`_bounded_findings`, `_clear_matches`), before ever calling `phi.detect`,
  exactly as `phi.detect`'s own docstring asks the two callers meant to bound
  it themselves to do (this module and the door's `phi_guard.check_text`).
  Checking the length here first, and skipping the call to `phi.detect`
  entirely, is cheaper and keeps this module correct even if a caller
  elsewhere forgets to check `rule`, and it means this module never reaches
  that finding at all.
  A too-long value is left exactly as it was -- not cleared, since
  nothing here can say whether it matches -- and counted in a run's
  `flagged` total instead, so the summary says how many values in each
  source need a person to open the record and read it directly, rather than
  silently reporting a source clean that it never actually looked at.

- The "copies" pass: server-built duplicates of a field the sources above
  already clear -- a rejection reason echoed into its own audit row and into
  the submitter's notification, a ticket subject echoed into a reply or
  status-change notification, and a bounced or complained mail's subject
  echoed into a Master's `security_alert` notification (older rows can hold
  one, so the sweep still reads that source).
  The
  source's own clear already told whoever needed telling, so a copy's clear
  writes `phi.swept` with source `"copy"` and queues no notice of its own.

Two entry points:

- `run(db, org_id=None, max_rows=..., dry_run=False)` -- the library call,
  used directly by tests and importable from anywhere that already has a
  session. Applies by default.
- `phi_sweep.py` at the repository root -- the CLI: defaults to
  `--dry-run`, needs `--apply` to actually clear
  anything. That asymmetry is deliberate: a script invoked by a human or a
  scheduled workflow should have to ask to write, while a library call from a
  test or another module means the caller already decided to.

"""
from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm.attributes import flag_modified

from . import phi, phi_guard
from .models import (
    ChangeRequest,
    Notification,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    Organization,
    PersonalNote,
    Role,
    Snapshot,
    SupportTicket,
    TicketMessage,
    UsageEvent,
    User,
)
from .notifications import create_notification
from .snapshots import SNAPSHOT_RETENTION_DAYS, cleanup_old_snapshots

# Far above real volumes (about 900 offices per organization, and a
# 1,000-note-per-user ceiling in notes.py) -- a backstop, not a working
# limit. Hitting it marks the run INCOMPLETE rather than reporting a false
# all-clear.
DEFAULT_MAX_ROWS = 50_000

# What a matching name becomes. A name cannot be "" (an office needs one; a
# saved filter, an area or a custom column is unique by name), so a matching
# name is replaced: an office's by this, the others' by a label with the
# row's id (`_removed_label`).
REMOVED_NAME = "Name removed"


# At most this many `phi_removed` notices to one recipient in one run, so a
# dirty first sweep cannot flood one inbox. The rest fold into one summary.
NOTICE_CAP_PER_RECIPIENT = 20


@dataclass
class SweepResult:
    scanned: dict[str, int] = field(default_factory=dict)
    cleared: dict[str, int] = field(default_factory=dict)
    # Identity and audit matches, and values outside the scan bounds, need manual attention.
    flagged: dict[str, int] = field(default_factory=dict)
    incomplete: list[str] = field(default_factory=list)
    events_written: int = 0
    notices_sent: int = 0

    @property
    def complete(self) -> bool:
        return not self.incomplete

    @property
    def total_cleared(self) -> int:
        return sum(self.cleared.values())

    @property
    def total_flagged(self) -> int:
        return sum(self.flagged.values())


class _Notifier:
    """Writes each `phi_removed` notice as its source finds it, so it commits
    in the same transaction as that source's clears. Queuing every notice in
    memory and writing them all in one commit after the whole run would mean
    a later source raising loses the notices for every earlier source too,
    even ones already durably committed (`run` commits per source, so the
    clears and the `phi.swept` events have that per-source durability; the
    notices get it the same way).

    The per-recipient cap (`NOTICE_CAP_PER_RECIPIENT`) is still a property of
    the whole run, not of any one source: `_sent_count` and `_summary`
    persist on this one `_Notifier` for the run's whole lifetime, so the cap
    still counts a recipient's total across every source. Each write lands
    as its source runs -- the first `NOTICE_CAP_PER_RECIPIENT`
    payloads for a recipient become individual notices right away; every one
    after that updates a single running summary notice in place (created on
    the first overflow, then its `count` and `labels` are re-set as more
    arrive, however many sources that takes) instead of waiting to fold them
    all in at the end."""

    def __init__(self, db):
        self.db = db
        self._sent_count: dict[str, int] = defaultdict(int)
        self._summary: dict[str, Notification] = {}
        self._summary_labels: dict[str, set] = defaultdict(set)
        self.sent = 0

    def queue(self, recipient_id: str | None, payload: dict) -> None:
        if not recipient_id:
            return
        if self._sent_count[recipient_id] < NOTICE_CAP_PER_RECIPIENT:
            create_notification(self.db, recipient_id, "phi_removed", payload)
            self._sent_count[recipient_id] += 1
            self.sent += 1
            return
        labels = self._summary_labels[recipient_id]
        labels.update(payload.get("labels", []))
        summary = self._summary.get(recipient_id)
        if summary is None:
            summary = create_notification(self.db, recipient_id, "phi_removed", {
                "summary": True,
                "count": 1,
                "labels": sorted(labels),
            })
            self._summary[recipient_id] = summary
            self.sent += 1
        else:
            new_payload = dict(summary.payload or {})
            new_payload["count"] = new_payload.get("count", 0) + 1
            new_payload["labels"] = sorted(labels)
            summary.payload = new_payload
            flag_modified(summary, "payload")


# A sentinel distinct from "no findings": "too long to judge" is not
# "genuinely clean". `phi.detect` reports that case as a `rule="too_long"`
# `Finding` (`phi.TOO_LONG_LABEL`), but this module never makes that call
# for a too-long value in the first place -- see `_bounded_findings` below --
# so it needs its own sentinel: a too-long value is left exactly as it is
# (nothing here can say whether it matches), never cleared as though it were
# checked and found clean, and never handed to `phi.detect` at all,
# consistent with the finding `phi.py` would report for it. `phi.detect`'s
# own docstring names this module as one of the two callers meant to check
# the ceiling themselves, before calling it.
_TOO_LONG = object()


def _bounded_findings(text: str, rules=None):
    """`phi.detect(text)`, or the `_TOO_LONG` sentinel when `text` is longer
    than `phi.MAX_INPUT_CODEPOINTS` code points -- never both, and never a
    call into `phi.detect` for the too-long case: scanning past the ceiling
    is unsafe (NFKC has no bound of its own), and this module runs
    unattended, over every organization's rows, on a schedule -- it must
    never be the thing that triggers the stall the ceiling exists to
    prevent. `len()` on a `str` already counts code points (Python strings
    are sequences of code points, not UTF-16 units), so this needs no
    normalization of its own before comparing against the ceiling.

    `phi.detect` itself would report this same case as one
    `Finding(rule="too_long", ...)` (see `phi.TOO_LONG_LABEL`). This
    function's own length check runs first and short-circuits before that
    call happens, so every caller here reads "flagged, never scanned";
    `rule == "too_long"` is never a value this function's own callers have
    to recognize, because they never see it. A caller elsewhere that does
    call `phi.detect`
    directly (`app/routers/phi_review.py`'s on-demand scan, which this
    module does not bound) sees that finding on its own terms instead."""
    if len(text) > phi.MAX_INPUT_CODEPOINTS:
        return _TOO_LONG
    return phi_guard.field_findings(text, rules)


def _masters(db, org_id: str) -> list[User]:
    """Enabled Master (`Role.owner`) accounts in `org_id`. Used as the fallback
    recipient for a field with no single author, or whose author's account is
    gone or disabled -- see the module docstring's "else Masters"."""
    return (
        db.query(User)
        .filter(User.org_id == org_id, User.role == Role.owner, User.disabled_at.is_(None))
        .order_by(User.id)
        .all()
    )


def _live_user_id(db, user_id: str | None, org_id: str | None = None) -> str | None:
    """`user_id`, if that account still exists, is enabled and (given
    `org_id`) belongs to that clinic -- else None, so the caller falls back to
    Masters. A cross-clinic author is never told about another clinic's row."""
    if not user_id:
        return None
    user = db.get(User, user_id)
    if user is None or user.disabled_at is not None:
        return None
    if org_id is not None and user.org_id != org_id:
        return None
    return user.id


def _record(db, notifier: _Notifier | None, results: SweepResult, *, source: str,
            field_key: str, field_label: str, org_id: str, office_id: int | None,
            office_name: str, ref_id: str, rules: tuple[str, ...], labels: tuple[str, ...],
            recipients: list[str], extra_payload: dict | None = None) -> None:
    """One cleared value: the event, and a queued notice per recipient. Never
    receives the text -- only ids, the field key and rule/label names.

    `extra_payload` adds source-specific, still-text-free keys to the notice
    only -- never to the audit event -- for a source whose "where" needs more
    than an office (a ticket source's `ticket_filed`/`category`, which the
    web app reads when `office_name` is blank)."""
    details = {
        "source": source, "field": field_key,
        "office_id": office_id, "ref_id": str(ref_id), "rules": list(rules),
    }
    db.add(UsageEvent(org_id=org_id, user_id=None, event_type="phi.swept", details=details))
    results.events_written += 1
    if notifier is None:
        return
    if office_name and _bounded_findings(office_name, phi_guard.NAME_RULES):
        office_name = REMOVED_NAME
    payload = {
        "source": source, "field_label": field_label,
        "office_id": office_id, "office_name": (office_name or "")[:120],
        "rules": list(rules), "labels": list(labels),
        "removed_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_payload:
        payload.update(extra_payload)
    for recipient_id in recipients:
        notifier.queue(recipient_id, payload)


def _recipients_for(db, org_id: str, author_id: str | None) -> list[str]:
    """The author if they can still be told; the organization's Masters
    otherwise. Never both, and never empty unless the org has no enabled
    Master left."""
    live = _live_user_id(db, author_id, org_id)
    if live:
        return [live]
    return [m.id for m in _masters(db, org_id)]


# --- offices.notes --------------------------------------------------------

def _sweep_offices_notes(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source, field_key = "offices.notes", "notes"
    label = phi_guard.FIELD_LABELS[("offices", "notes")]
    q = db.query(Office).order_by(Office.id)
    if org_id:
        q = q.filter(Office.org_id == org_id)
    scanned = cleared = flagged = 0
    for office in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(source)
            break
        scanned += 1
        findings = _bounded_findings(office.notes or "")
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if not dry_run:
            office.notes = ""
            _record(
                db, notifier, results, source=source, field_key=field_key, field_label=label,
                org_id=office.org_id, office_id=office.id, office_name=office.provider_name,
                ref_id=str(office.id), rules=tuple(f.rule for f in findings),
                labels=tuple(f.label for f in findings),
                recipients=[m.id for m in _masters(db, office.org_id)],
            )
    results.scanned[source] = scanned
    results.cleared[source] = cleared
    results.flagged[source] = flagged


# --- personal_notes.text ----------------------------------------------------

def _sweep_personal_notes(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source, field_key = "personal_notes.text", "text"
    label = phi_guard.FIELD_LABELS[("personal_notes", "text")]
    q = db.query(PersonalNote, Office).join(Office, Office.id == PersonalNote.office_id)
    if org_id:
        q = q.filter(Office.org_id == org_id)
    q = q.order_by(PersonalNote.id)
    scanned = cleared = flagged = 0
    to_delete = []
    for note, office in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(source)
            break
        scanned += 1
        findings = _bounded_findings(note.text or "")
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if not dry_run:
            _record(
                db, notifier, results, source=source, field_key=field_key, field_label=label,
                org_id=office.org_id, office_id=office.id, office_name=office.provider_name,
                ref_id=str(note.id), rules=tuple(f.rule for f in findings),
                labels=tuple(f.label for f in findings),
                recipients=_recipients_for(db, office.org_id, note.user_id),
            )
            # A note is only its text -- notes.py already refuses an empty one,
            # so an emptied row is a state the app cannot otherwise create.
            to_delete.append(note)
    for note in to_delete:
        db.delete(note)
    results.scanned[source] = scanned
    results.cleared[source] = cleared
    results.flagged[source] = flagged


# --- office_closures.reason / .notes ----------------------------------------

def _sweep_office_closures(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source = "office_closures"
    q = db.query(OfficeClosure, Office).join(Office, Office.id == OfficeClosure.office_id)
    if org_id:
        q = q.filter(Office.org_id == org_id)
    q = q.order_by(OfficeClosure.office_id)
    scanned = 0
    cleared_by_field = {"reason": 0, "notes": 0}
    flagged_by_field = {"reason": 0, "notes": 0}
    incomplete = False
    for closure, office in q.yield_per(500):
        if scanned >= max_rows:
            incomplete = True
            break
        scanned += 1
        for column in ("reason", "notes"):
            text = getattr(closure, column) or ""
            findings = _bounded_findings(text)
            if findings is _TOO_LONG:
                flagged_by_field[column] += 1
                continue
            if not findings:
                continue
            cleared_by_field[column] += 1
            if dry_run:
                continue
            setattr(closure, column, "")
            _record(
                db, notifier, results, source=f"{source}.{column}", field_key=column,
                field_label=phi_guard.FIELD_LABELS[("office_closures", column)],
                org_id=office.org_id, office_id=office.id, office_name=office.provider_name,
                ref_id=str(office.id), rules=tuple(f.rule for f in findings),
                labels=tuple(f.label for f in findings),
                recipients=[m.id for m in _masters(db, office.org_id)],
            )
    for column, count in cleared_by_field.items():
        results.scanned[f"{source}.{column}"] = scanned
        results.cleared[f"{source}.{column}"] = count
        results.flagged[f"{source}.{column}"] = flagged_by_field[column]
        if incomplete:
            results.incomplete.append(f"{source}.{column}")


# --- office_custom_values.value ---------------------------------------------

def _sweep_office_custom_values(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source, field_key = "office_custom_values.value", "value"
    label = phi_guard.FIELD_LABELS[("office_custom_values", "value")]
    q = (
        db.query(OfficeCustomValue, Office)
        .join(Office, Office.id == OfficeCustomValue.office_id)
    )
    if org_id:
        q = q.filter(Office.org_id == org_id)
    q = q.order_by(OfficeCustomValue.office_id, OfficeCustomValue.column_id)
    scanned = cleared = flagged = 0
    for value_row, office in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(source)
            break
        scanned += 1
        findings = _bounded_findings(value_row.value or "")
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        value_row.value = ""
        _record(
            db, notifier, results, source=source, field_key=field_key, field_label=label,
            org_id=office.org_id, office_id=office.id, office_name=office.provider_name,
            ref_id=f"{value_row.office_id}:{value_row.column_id}",
            rules=tuple(f.rule for f in findings), labels=tuple(f.label for f in findings),
            recipients=[m.id for m in _masters(db, office.org_id)],
        )
    results.scanned[source] = scanned
    results.cleared[source] = cleared
    results.flagged[source] = flagged


# --- change_requests ---------------------------------------------------------

def _office_name_for(db, cr: ChangeRequest) -> tuple[int | None, str]:
    """The office this request names, and its name -- or, for a pending
    `add_office`/`add_offices` where no office exists yet, the name the
    submitter proposed (a notice naming no office at all would leave someone
    with several requests open guessing which one this was).

    `payload["provider_name"]` is judged string by string, never by its
    `str()` repr: a legacy or malformed pending row
    could carry a list or dict there, and `str(...)` would place that
    container's Python repr -- which can itself look like patient text --
    into the `phi_removed` notice's `office_name` field. A non-string value
    proposes no name at all, and a proposed name that the name rules match
    reads as `REMOVED_NAME`, so the notice never carries it."""
    office_id = cr.office_id or (cr.office_ids[0] if cr.office_ids else None)
    # Defense in depth: an id naming another organization's office is read as no office at all, so
    # the notice to this request's submitter never names (or numbers) the other clinic's office.
    office = db.get(Office, office_id) if office_id is not None else None
    if office is not None and office.org_id != cr.org_id:
        office_id, office = None, None
    if office_id is None:
        raw = cr.payload.get("provider_name") if isinstance(cr.payload, dict) else None
        proposed = raw.strip() if isinstance(raw, str) else ""
        if proposed and _bounded_findings(proposed, phi_guard.NAME_RULES):
            proposed = REMOVED_NAME
        return None, proposed[:120]
    return office_id, (office.provider_name if office else "")


def _sweep_change_requests(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source = "change_requests"
    q = db.query(ChangeRequest).order_by(ChangeRequest.id)
    if org_id:
        q = q.filter(ChangeRequest.org_id == org_id)
    scanned = 0
    fields = ("changes_summary", "payload", "rejection_reason",
              *(f"payload.{key}" for key in phi_guard.PAYLOAD_RULES))
    cleared = dict.fromkeys(fields, 0)
    flagged = dict.fromkeys(fields, 0)
    incomplete = False
    for cr in q.yield_per(500):
        if scanned >= max_rows:
            incomplete = True
            break
        scanned += 1
        office_id, office_name = None, ""

        summary_findings = _bounded_findings(cr.changes_summary or "")
        if summary_findings is _TOO_LONG:
            flagged["changes_summary"] += 1
            summary_findings = None
        if summary_findings:
            cleared["changes_summary"] += 1
            if not dry_run:
                cr.changes_summary = ""
                office_id, office_name = _office_name_for(db, cr)
                _record(
                    db, notifier, results, source=f"{source}.changes_summary",
                    field_key="changes_summary",
                    field_label=phi_guard.FIELD_LABELS[("change_requests", "changes_summary")],
                    org_id=cr.org_id, office_id=office_id, office_name=office_name,
                    ref_id=cr.id, rules=tuple(f.rule for f in summary_findings),
                    labels=tuple(f.label for f in summary_findings),
                    recipients=_recipients_for(db, cr.org_id, cr.submitted_by),
                )

        # Count dynamic plan names under a fixed label. Never persist a
        # client-supplied key in a removal notice, audit row or summary.
        payload = cr.payload
        if isinstance(payload, dict):
            cleaned = dict(payload)
            for key, value in payload.items():
                field = f"payload.{key}" if key in phi_guard.PAYLOAD_RULES else "payload"
                # A key is a field or plan name: the name rules, as at the door.
                key_hits = _bounded_findings(key, phi_guard.NAME_RULES)
                if key_hits is _TOO_LONG:
                    flagged[field] += 1
                    continue
                if key_hits:
                    del cleaned[key]
                    findings = key_hits
                else:
                    path = field if field != "payload" else "payload.other"
                    replacement, findings, oversized = _clear_matches(value, (), path=path)
                    if oversized:
                        flagged[field] += oversized
                        continue
                    if not findings:
                        continue
                    # Pending updates omit a cleared field so approval leaves the
                    # office's own value intact. New offices require a name.
                    if key == "provider_name" and isinstance(value, str) and (
                            cr.status != "Pending" or cr.change_type in ("add_office", "add_offices")):
                        cleaned[key] = REMOVED_NAME
                    elif cr.status == "Pending" and (
                            (key in phi_guard.OFFICE_FIELD_RULES and isinstance(value, str))
                            or key in ("specialties", "group_name", "group_website")):
                        del cleaned[key]
                    else:
                        cleaned[key] = replacement
                cleared[field] += 1
                if not dry_run:
                    office_id, office_name = _office_name_for(db, cr)
                    _record(
                        db, notifier, results, source=f"{source}.{field}", field_key=field,
                        field_label=phi_guard.FIELD_LABELS[("change_requests", field)],
                        org_id=cr.org_id, office_id=office_id, office_name=office_name,
                        ref_id=cr.id, rules=tuple(dict.fromkeys(f.rule for f in findings)),
                        labels=tuple(dict.fromkeys(f.label for f in findings)),
                        recipients=_recipients_for(db, cr.org_id, cr.submitted_by),
                    )
            if not dry_run and cleaned != payload:
                cr.payload = cleaned
        elif payload is not None:
            flagged["payload"] += 1

        reason_findings = _bounded_findings(cr.rejection_reason or "")
        if reason_findings is _TOO_LONG:
            flagged["rejection_reason"] += 1
            reason_findings = None
        if reason_findings:
            cleared["rejection_reason"] += 1
            if not dry_run:
                cr.rejection_reason = ""
                if office_id is None:
                    office_id, office_name = _office_name_for(db, cr)
                _record(
                    db, notifier, results, source=f"{source}.rejection_reason",
                    field_key="rejection_reason",
                    field_label=phi_guard.FIELD_LABELS[("change_requests", "rejection_reason")],
                    org_id=cr.org_id, office_id=office_id, office_name=office_name,
                    ref_id=cr.id, rules=tuple(f.rule for f in reason_findings),
                    labels=tuple(f.label for f in reason_findings),
                    recipients=_recipients_for(db, cr.org_id, cr.processed_by),
                )

    for key, count in cleared.items():
        results.scanned[f"{source}.{key}"] = scanned
        results.cleared[f"{source}.{key}"] = count
        results.flagged[f"{source}.{key}"] = flagged[key]
        if incomplete:
            results.incomplete.append(f"{source}.{key}")


# --- support_tickets.subject / ticket_messages.body -------------------------

def _ticket_notice_extra(ticket: SupportTicket) -> dict:
    """A ticket source names no office, so its notice carries the
    ticket's filed date and category instead -- read by the web app's
    `payload.ticket_filed` fallback. Never the subject -- that is exactly
    the text this clears.
    Same "an unknown date" fallback as phi_review.py's `_ticket_reference`,
    for a row written before `created_at`'s server_default landed.

    Plus `ticket_id` and `number`, so the notice opens the ticket."""
    when = ticket.created_at.date().isoformat() if ticket.created_at else "an unknown date"
    return {"ticket_filed": when, "category": ticket.category, "ticket_id": ticket.id,
            "number": getattr(ticket, "number", None)}


def _ticket_recipients(db, ticket: SupportTicket, author_id: str | None, *, note: bool) -> list[str]:
    """The author only while they can still read what was removed -- the
    ticket, and for a note its notes -- else the clinic's enabled Masters, so no notice goes to someone who
    cannot open it."""
    from . import ticket_flow

    live = _live_user_id(db, author_id, ticket.org_id)
    if live:
        author = db.get(User, live)
        team = ticket_flow.get_team(db, ticket.org_id, ticket.team_id)
        viewer = ticket_flow.Viewer(db, author, ticket, team)
        if viewer.can_read and (viewer.reads_notes or not note):
            return [live]
    return [m.id for m in _masters(db, ticket.org_id)]


def _sweep_support_tickets(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source, field_key = "support_tickets.subject", "subject"
    label = phi_guard.FIELD_LABELS[("support_tickets", "subject")]
    q = db.query(SupportTicket).order_by(SupportTicket.id)
    if org_id:
        q = q.filter(SupportTicket.org_id == org_id)
    scanned = cleared = flagged = 0
    for ticket in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(source)
            break
        scanned += 1
        findings = _bounded_findings(ticket.subject or "")
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        ticket.subject = ""
        _record(
            db, notifier, results, source=source, field_key=field_key, field_label=label,
            org_id=ticket.org_id, office_id=None, office_name="",
            ref_id=ticket.id, rules=tuple(f.rule for f in findings),
            labels=tuple(f.label for f in findings),
            recipients=_ticket_recipients(db, ticket, ticket.user_id, note=False),
            extra_payload=_ticket_notice_extra(ticket),
        )
        from . import ticket_flow

        ticket_flow.record_text_removed(db, ticket, "subject")
    results.scanned[source] = scanned
    results.cleared[source] = cleared
    results.flagged[source] = flagged


def _sweep_ticket_messages(db, org_id, max_rows, dry_run, notifier, results) -> None:
    source, field_key = "ticket_messages.body", "body"
    label = phi_guard.FIELD_LABELS[("ticket_messages", "body")]
    q = db.query(TicketMessage, SupportTicket).join(
        SupportTicket, SupportTicket.id == TicketMessage.ticket_id)
    if org_id:
        q = q.filter(SupportTicket.org_id == org_id)
    q = q.order_by(TicketMessage.id)
    scanned = cleared = flagged = 0
    for message, ticket in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(source)
            break
        scanned += 1
        findings = _bounded_findings(message.body or "")
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        message.body = ""
        is_note = (getattr(message, "kind", None) or "reply") == "note"
        _record(
            db, notifier, results, source=source, field_key=field_key, field_label=label,
            org_id=ticket.org_id, office_id=None, office_name="",
            ref_id=message.id, rules=tuple(f.rule for f in findings),
            labels=tuple(f.label for f in findings),
            recipients=_ticket_recipients(db, ticket, message.author_id, note=is_note),
            extra_payload=_ticket_notice_extra(ticket),
        )
        if not is_note:
            # A reply's `text_removed` event; a removed internal note writes
            # none, so a raiser learns nothing of a note they never saw.
            from . import ticket_flow

            ticket_flow.record_text_removed(db, ticket, "reply")
    results.scanned[source] = scanned
    results.cleared[source] = cleared
    results.flagged[source] = flagged


# --- nested free text (change_requests payloads) ----------------------------

# A backstop against a pathological nested shape, not a working limit -- a
# real payload is a handful of levels deep, never this. Mirrors the cap on
# the door check's own nested walk (`phi_guard.MAX_WALK_DEPTH`).
_MAX_NESTED_DEPTH = phi_guard.MAX_WALK_DEPTH


def _clear_matches(value, baseline_strings: Collection, depth: int = 0, rules=None, *, path=None):
    """`value` with every string leaf that is (a) absent from
    `baseline_strings` and (b) a `phi.detect` match, replaced with `""`, and
    every dict *key* meeting the same two conditions dropped
    along with its value -- a key cannot be blanked to `""` the way a value
    can without silently becoming a different key sitting in front of
    whatever else was already there, so the whole entry is removed instead,
    the same as the door refuses a matching key wholesale on the way in
    (`phi_guard.check_value`). List order and every other key are preserved.

    A payload path selects the field rules for that leaf. The last
    return value counts strings or subtrees outside the scan bounds.
    """
    if depth > _MAX_NESTED_DEPTH:
        return value, [], 1
    if isinstance(value, str):
        if value in baseline_strings:
            return value, [], 0
        if len(value) > phi.MAX_INPUT_CODEPOINTS:
            return value, [], 1
        findings = phi_guard.field_findings(value, phi_guard.payload_rules(path) if path else rules)
        if not findings:
            return value, [], 0
        return "", findings, 0
    if isinstance(value, dict):
        new_dict, all_findings, flagged = {}, [], 0
        for k, v in value.items():
            if isinstance(k, str) and k not in baseline_strings:
                if len(k) > phi.MAX_INPUT_CODEPOINTS:
                    flagged += 1
                else:
                    # A payload key is a field or plan name (the door's `key_rules`).
                    key_findings = phi.detect(k, phi_guard.NAME_RULES if path else rules)
                    if key_findings:
                        all_findings.extend(key_findings)
                        continue  # the whole entry is dropped, not just blanked
            new_v, findings, f = _clear_matches(v, baseline_strings, depth + 1, rules,
                                               path=f"{path}.{k}" if path else None)
            new_dict[k] = new_v
            all_findings.extend(findings)
            flagged += f
        return new_dict, all_findings, flagged
    if isinstance(value, list):
        new_list, all_findings, flagged = [], [], 0
        for i, item in enumerate(value):
            new_v, findings, f = _clear_matches(item, baseline_strings, depth + 1, rules,
                                               path=f"{path}.{i}" if path else None)
            new_list.append(new_v)
            all_findings.extend(findings)
            flagged += f
        return new_list, all_findings, flagged
    return value, [], 0


# --- copies of an already-cleared field --------------------------------------

# (notification.type, payload key) pairs this pass clears -- each a
# server-built duplicate of text a source above already judges and clears.
# See the module docstring's "copies" paragraph.
_COPY_NOTIFICATION_SOURCES: tuple[tuple[str, str], ...] = (
    ("change_request_rejected", "reason"),
    ("ticket_reply", "subject"),
    ("ticket_status_changed", "subject"),
)


def _sweep_copies(db, org_id, max_rows, dry_run, notifier, results) -> None:
    for notify_type, field_name in _COPY_NOTIFICATION_SOURCES:
        _sweep_notification_copy(db, org_id, max_rows, dry_run, notifier, results, notify_type, field_name)
    _sweep_usage_event_copy(db, org_id, max_rows, dry_run, notifier, results)
    _sweep_security_alert_copy(db, org_id, max_rows, dry_run, notifier, results)


_COPY_FIELD_LABELS = {
    "change_request_rejected": phi_guard.FIELD_LABELS[("change_requests", "rejection_reason")],
    "ticket_reply": phi_guard.FIELD_LABELS[("support_tickets", "subject")],
    "ticket_status_changed": phi_guard.FIELD_LABELS[("support_tickets", "subject")],
}


def _sweep_notification_copy(db, org_id, max_rows, dry_run, notifier, results,
                              notify_type: str, field_name: str) -> None:
    bucket = f"copies.notifications.{notify_type}"
    # Notification carries no org_id of its own -- User is what scopes it to
    # a tenant, the same join `_recipients_for`'s callers rely on elsewhere.
    q = (
        db.query(Notification, User)
        .join(User, User.id == Notification.user_id)
        .filter(Notification.type == notify_type)
    )
    if org_id:
        q = q.filter(User.org_id == org_id)
    q = q.order_by(Notification.id)

    scanned = cleared = flagged = 0
    for note, user in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(bucket)
            break
        scanned += 1
        payload = note.payload or {}
        value = payload.get(field_name)
        if not isinstance(value, str):
            continue
        findings = _bounded_findings(value)
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        new_payload = dict(payload)
        new_payload[field_name] = ""
        note.payload = new_payload
        flag_modified(note, "payload")
        _record(
            db, notifier, results, source="copy", field_key=field_name,
            field_label=_COPY_FIELD_LABELS[notify_type],
            org_id=user.org_id, office_id=None, office_name="",
            ref_id=note.id, rules=tuple(f.rule for f in findings),
            labels=tuple(f.label for f in findings),
            # No notice -- the field this copied already told whoever
            # needed telling (the module docstring's "copies" paragraph).
            recipients=[],
        )
    results.scanned[bucket] = scanned
    results.cleared[bucket] = cleared
    results.flagged[bucket] = flagged


def _sweep_usage_event_copy(db, org_id, max_rows, dry_run, notifier, results) -> None:
    bucket = "copies.usage_events.change_request_rejected"
    q = db.query(UsageEvent).filter(UsageEvent.event_type == "change_request.rejected")
    if org_id:
        q = q.filter(UsageEvent.org_id == org_id)
    q = q.order_by(UsageEvent.id)

    scanned = cleared = flagged = 0
    for event in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(bucket)
            break
        scanned += 1
        details = event.details or {}
        value = details.get("reason")
        if not isinstance(value, str):
            continue
        findings = _bounded_findings(value)
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        # Removed, not blanked -- audit.record's own convention for this key
        # is absence, not "": change_requests.py's reject route only ever
        # sets it with `**({"reason": reason} if reason else {})`.
        event.details = {k: v for k, v in details.items() if k != "reason"}
        flag_modified(event, "details")
        _record(
            db, notifier, results, source="copy", field_key="reason",
            field_label=phi_guard.FIELD_LABELS[("change_requests", "rejection_reason")],
            org_id=event.org_id, office_id=None, office_name="",
            ref_id=event.id, rules=tuple(f.rule for f in findings),
            labels=tuple(f.label for f in findings),
            recipients=[],
        )
    results.scanned[bucket] = scanned
    results.cleared[bucket] = cleared
    results.flagged[bucket] = flagged


def _sweep_security_alert_copy(db, org_id, max_rows, dry_run, notifier, results) -> None:
    """An older `security_alert` notification can carry a bounced or
    complained mail's subject at `payload.details.subject` -- a copy of text
    the door check judges before that mail goes out, kept on rows written
    before that check existed. Nested one level deeper than the other notification
    copies (`payload.details.subject`, not `payload.subject`), so it gets its
    own pass rather than reusing `_sweep_notification_copy`. Joined to `User`
    for `org_id` the same way `_sweep_notification_copy` is -- such a
    notification is not tied to one organization, so each recipient's own
    row is scoped by their own org, same as any other notification copy."""
    bucket = "copies.notifications.security_alert"
    q = (
        db.query(Notification, User)
        .join(User, User.id == Notification.user_id)
        .filter(Notification.type == "security_alert")
    )
    if org_id:
        q = q.filter(User.org_id == org_id)
    q = q.order_by(Notification.id)

    scanned = cleared = flagged = 0
    for note, user in q.yield_per(500):
        if scanned >= max_rows:
            results.incomplete.append(bucket)
            break
        scanned += 1
        payload = note.payload or {}
        details = payload.get("details")
        if not isinstance(details, dict):
            continue
        value = details.get("subject")
        if not isinstance(value, str):
            continue
        findings = _bounded_findings(value)
        if findings is _TOO_LONG:
            flagged += 1
            continue
        if not findings:
            continue
        cleared += 1
        if dry_run:
            continue
        new_details = dict(details)
        new_details["subject"] = ""
        new_payload = dict(payload)
        new_payload["details"] = new_details
        note.payload = new_payload
        flag_modified(note, "payload")
        _record(
            db, notifier, results, source="copy", field_key="details.subject",
            field_label="Bounced-mail subject",
            org_id=user.org_id, office_id=None, office_name="",
            ref_id=note.id, rules=tuple(f.rule for f in findings),
            labels=tuple(f.label for f in findings),
            recipients=[],
        )
    results.scanned[bucket] = scanned
    results.cleared[bucket] = cleared
    results.flagged[bucket] = flagged


# --- teams.name / teams.description -----------------------------------------

def _sweep_teams(db, org_id, max_rows, dry_run, notifier, results) -> None:
    """A matching team name or description is cleared to `''` (the client
    prints "Unnamed team (name removed)"), and the clinic's enabled Masters
    are told -- a shared field has no single author. No other row holds a
    team's name (ids only, resolved when read), so there is nothing else to
    clear."""
    from .models import Team

    for field_key in ("name", "description"):
        source = f"teams.{field_key}"
        label = phi_guard.FIELD_LABELS[("teams", field_key)]
        q = db.query(Team).order_by(Team.id)
        if org_id:
            q = q.filter(Team.org_id == org_id)
        scanned = cleared = flagged = 0
        for team in q.yield_per(500):
            if scanned >= max_rows:
                results.incomplete.append(source)
                break
            scanned += 1
            findings = _bounded_findings((team.name if field_key == "name" else team.description) or "")
            if findings is _TOO_LONG:
                flagged += 1
                continue
            if not findings:
                continue
            cleared += 1
            if dry_run:
                continue
            if field_key == "name":
                team.name = ""
            else:
                team.description = ""
            _record(
                db, notifier, results, source=source, field_key=field_key, field_label=label,
                org_id=team.org_id, office_id=None, office_name="",
                ref_id=team.id, rules=tuple(f.rule for f in findings),
                labels=tuple(f.label for f in findings),
                recipients=[m.id for m in _masters(db, team.org_id)],
                extra_payload={"team_id": team.id},
            )
        results.scanned[source] = scanned
        results.cleared[source] = cleared
        results.flagged[source] = flagged


# --- short typed fields (phi_guard.GUARDED_SHORT_COLUMNS) -------------------

def _removed_label(db, row) -> str:
    """Choose a free label even if a user has already taken the default."""
    from sqlalchemy import func

    noun = {"tags": "Tag", "saved_filters": "Saved filter", "regions": "Area", "custom_columns": "Column",
            "specialties": "Specialty", "subspecialties": "Subspecialty",
            "insurance_plans": "Plan"}[row.__tablename__]
    model = type(row)
    scope = model.user_id == row.user_id if row.__tablename__ == "saved_filters" else model.org_id == row.org_id
    base = f"{noun} {row.id} (name removed)"
    label = base
    suffix = 1
    while db.query(model.id).filter(scope, func.lower(model.name) == label.lower()).first():
        suffix += 1
        label = f"{base} {suffix}"
    return label


def _short_rows(db, table: str, org_id):
    """Yield each row with its organization, author and office where applicable."""
    from .models import (
        AdminAction,
        CustomColumn,
        InsurancePlan,
        Region,
        SavedFilter,
        Specialty,
        Subspecialty,
        Tag,
        TicketEvent,
        VendorRequest,
    )

    if table == "organizations":
        q = db.query(Organization).order_by(Organization.id)
        if org_id:
            q = q.filter(Organization.id == org_id)
        return ((org, org.id, None, None) for org in q.yield_per(500))
    if table == "offices":
        q = db.query(Office).order_by(Office.id)
        if org_id:
            q = q.filter(Office.org_id == org_id)
        return ((o, o.org_id, None, o) for o in q.yield_per(500))
    if table == "users":
        # Through clinic_people, the one roster query: the data hygiene engine's own account is no person.
        from .clinic_people import clinic_people

        org_ids = [org_id] if org_id else [oid for (oid,) in db.query(Organization.id).order_by(Organization.id)]
        return ((u, u.org_id, u.id, None) for oid in org_ids
                for u in clinic_people(db, oid).order_by(User.id).yield_per(500))
    if table == "saved_filters":
        q = db.query(SavedFilter, User).join(User, User.id == SavedFilter.user_id).order_by(SavedFilter.id)
        if org_id:
            q = q.filter(User.org_id == org_id)
        return ((f, u.org_id, u.id, None) for f, u in q.yield_per(500))
    if table == "ticket_messages":
        q = db.query(TicketMessage, SupportTicket.org_id).join(
            SupportTicket, SupportTicket.id == TicketMessage.ticket_id).order_by(TicketMessage.id)
        if org_id:
            q = q.filter(SupportTicket.org_id == org_id)
        return ((message, oid, None, None) for message, oid in q.yield_per(500))
    if table == "support_tickets":
        q = db.query(SupportTicket).order_by(SupportTicket.id)
        if org_id:
            q = q.filter(SupportTicket.org_id == org_id)
        return ((t, t.org_id, t.user_id, None) for t in q.yield_per(500))
    model = {"tags": Tag, "regions": Region, "custom_columns": CustomColumn, "insurance_plans": InsurancePlan,
             "specialties": Specialty, "subspecialties": Subspecialty, "vendor_requests": VendorRequest,
             "admin_actions": AdminAction, "ticket_events": TicketEvent}[table]
    q = db.query(model).order_by(model.id)
    if org_id:
        q = q.filter(model.org_id == org_id)
    return ((r, r.org_id, None, None) for r in q.yield_per(500))


def _sweep_short_columns(db, org_id, max_rows, dry_run, notifier, results) -> None:
    """Scan each table once. Leave identities and administrative evidence intact."""
    tables = {**phi_guard.GUARDED_SHORT_COLUMNS, "vendor_requests": {"owner_note": phi_guard.PROSE_RULES}}
    for table, columns in tables.items():
        sources = {key: f"{table}.{key}" for key in columns}
        for source in sources.values():
            results.scanned[source] = results.cleared[source] = results.flagged[source] = 0
        for index, (row, row_org, author_id, office) in enumerate(_short_rows(db, table, org_id)):
            if index >= max_rows:
                results.incomplete.extend(sources.values())
                break
            for column, rules in columns.items():
                source = sources[column]
                results.scanned[source] += 1
                value = getattr(row, column)
                new_value, findings, flagged = _clear_matches(value, (), rules=rules)
                if flagged:
                    results.flagged[source] += flagged
                    continue
                if not findings:
                    continue
                if (table, column) in phi_guard.REPORT_ONLY:
                    results.flagged[source] += 1
                    continue
                results.cleared[source] += 1
                if dry_run:
                    continue
                if source == "offices.provider_name":
                    new_value = REMOVED_NAME
                elif column == "name":
                    new_value = _removed_label(db, row)
                setattr(row, column, new_value)
                _record(
                    db, notifier, results, source=source, field_key=column,
                    field_label=phi_guard.FIELD_LABELS[(table, column)],
                    org_id=row_org, office_id=office.id if office is not None else None,
                    office_name=office.provider_name if office is not None else "",
                    ref_id=str(row.id), rules=tuple(dict.fromkeys(f.rule for f in findings)),
                    labels=tuple(dict.fromkeys(f.label for f in findings)),
                    recipients=_recipients_for(db, row_org, author_id),
                )


# The short columns run first: an office name they replace is then the name
# every later source's notice carries.
_SOURCES = (
    _sweep_short_columns,
    _sweep_offices_notes,
    _sweep_personal_notes,
    _sweep_office_closures,
    _sweep_office_custom_values,
    _sweep_change_requests,
    _sweep_support_tickets,
    _sweep_ticket_messages,
    _sweep_copies,
    _sweep_teams,
)


# --- snapshot expiry ---------------------------------------------------------

def _sweep_snapshot_expiry(db, org_id, dry_run, results) -> None:
    """The sweep also runs the snapshot-retention prune that otherwise
    fires only lazily, inside `create_snapshot` -- an
    organization that stops taking snapshots would keep every one past
    `SNAPSHOT_RETENTION_DAYS` forever. Counts only in a dry run: the same
    cutoff `cleanup_old_snapshots` uses, without deleting anything.

    Not a phi-detection source -- a snapshot's age is not a patient-
    information match, so this writes no `phi.swept` event and sends no
    notice; it shares this module only because it is the same daily job."""
    source = "snapshots"
    org_ids = (
        [org_id] if org_id
        else [oid for (oid,) in db.query(Organization.id).order_by(Organization.id).all()]
    )
    scanned = cleared = 0
    for oid in org_ids:
        scanned += 1
        if dry_run:
            cutoff = datetime.now(timezone.utc) - timedelta(days=SNAPSHOT_RETENTION_DAYS)
            cleared += (
                db.query(Snapshot)
                .filter(Snapshot.org_id == oid, Snapshot.created_at < cutoff)
                .count()
            )
        else:
            cleared += cleanup_old_snapshots(db, oid)
    results.scanned[source] = scanned
    results.cleared[source] = cleared


def run(db, org_id: str | None = None, max_rows: int = DEFAULT_MAX_ROWS, dry_run: bool = False) -> SweepResult:
    """Run every source's sweep once. Applies by default -- `dry_run=True`
    scans and counts without writing, committing, or notifying anyone.

    One call per organization when `org_id` is given; every organization in
    one pass when it is not, which is how the scheduled workflow runs it.

    Commits per source, not once for the whole run: a later source
    raising leaves an earlier source's clears durably committed rather than
    rolling them back. The `phi_removed` notices commit with their source
    too, not in one final commit after the whole run --
    `_Notifier` keeps the per-recipient cap run-scoped, and writes
    each notice as its source finds it (see its own docstring).
    """
    results = SweepResult()
    notifier = None if dry_run else _Notifier(db)
    for sweep_fn in _SOURCES:
        sweep_fn(db, org_id, max_rows, dry_run, notifier, results)
        if not dry_run:
            db.commit()
    _sweep_snapshot_expiry(db, org_id, dry_run, results)
    if dry_run:
        db.rollback()
    else:
        db.commit()
        if notifier is not None:
            results.notices_sent = notifier.sent
    return results


def main(argv: list[str] | None = None) -> int:
    """CLI entry point, invoked through `phi_sweep.py` at the repository
    root. Dry-run by default, the convention for anything that clears data
    unattended -- `--apply` is what makes it write. Returns the process exit
    code: 1 when any source hit `--max-rows` (an INCOMPLETE run must not look
    like a clean one), 0 otherwise.
    """
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    ap.add_argument("--apply", action="store_true",
                     help="actually clear matches (default: dry run, counts only)")
    ap.add_argument("--org-id", type=str, default=None,
                     help="restrict to one organization (default: every organization)")
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS,
                     help=f"per-source row ceiling (default: {DEFAULT_MAX_ROWS})")
    args = ap.parse_args(argv)

    # Imported here, not at module scope -- app.db builds the engine at import
    # time from DATABASE_URL, and this module is importable by tests and by
    # the review route, where that side effect is unwanted this early.
    from .db import SessionLocal

    session = SessionLocal()
    try:
        results = run(session, org_id=args.org_id, max_rows=args.max_rows, dry_run=not args.apply)
    finally:
        session.close()

    print_summary(results)
    return 1 if not results.complete else 0


def print_summary(results: SweepResult, file=None) -> None:
    """Counts only -- never a value, a sample, or a table row. This is the
    entire stdout contract the workflow's log is allowed to carry.

    Flagged values are left for manual attention.
    """
    file = file or sys.stdout
    for source in sorted(results.scanned):
        print(
            f"{source} scanned={results.scanned[source]} cleared={results.cleared[source]} "
            f"flagged={results.flagged.get(source, 0)}",
            file=file,
        )
    print(
        f"total cleared={results.total_cleared} flagged={results.total_flagged} "
        f"events={results.events_written} notices={results.notices_sent} "
        f"complete={results.complete}",
        file=file,
    )
    if not results.complete:
        print(f"INCOMPLETE: hit --max-rows on {sorted(results.incomplete)}", file=file)
