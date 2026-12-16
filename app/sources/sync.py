"""Bring a directory source's findings and closures into one organization's review queue
(`python -m app.admin source sync`).

Nothing the source says is written to an office. Each finding becomes a Pending `update` request and each closure
a Pending `close_office` request, raised by the organization's system account (`app/engine_user.py`), so they
read as the system's suggestion in the queue and in history, and a steward approves or rejects each one exactly
as any other request.

Tenancy: the source is asked only about the ids (`offices.source_ref`) the organization's own offices hold, every
answer is looked up among that organization's offices only, and every request is filed under that organization.
A finding about an office the organization does not hold is counted and dropped.

Every request passes the checks a person's request passes at submission (the patient-information guard, the
page-code guard, the status and closure rules); one that fails is counted and not filed. A finding that would
change nothing, or one already waiting in the queue, is not filed again, so a sync can run as often as wanted.
One audit row, `directory.source_synced`, records the counts. A dry run does it all and rolls back.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .. import audit, engine_user, markup_guard, phi_guard, scheduled_closures
from ..models import ChangeRequest, Office, Organization, Status, User
from ..phone import canonicalise_fields
from .base import DirectorySource

SYNC_EVENT = "directory.source_synced"
FINDING_SUMMARY = "Suggested by the directory source"
CLOSURE_SUMMARY = "The directory source reports this office closed"
#: A finding's field names (the source's) as the office's own.
FIELD_KEYS = {"name": "provider_name", "street": "address_line"}

_REFUSALS = (HTTPException, phi_guard.PhiRefused, phi_guard.InvalidText, phi_guard.TextTooLong,
             phi_guard.PhiPayloadTooDeep, markup_guard.MarkupRefused)


class SyncRefused(Exception):
    """Refused before anything changed. One plain sentence."""


@dataclass
class SyncReport:
    findings: int = 0
    closures: int = 0
    queued_changes: int = 0
    queued_closures: int = 0
    unchanged: int = 0
    already_queued: int = 0
    refused: int = 0
    not_found: int = 0
    applied: bool = False

    def counts(self) -> dict:
        return {"findings": self.findings, "closures": self.closures, "queued_changes": self.queued_changes,
                "queued_closures": self.queued_closures, "unchanged": self.unchanged,
                "already_queued": self.already_queued, "refused": self.refused, "not_found": self.not_found}

    def sentence(self) -> str:
        verb = "queued for review" if self.applied else "would be queued for review"
        return (f"{self.queued_changes} suggested changes and {self.queued_closures} closures {verb}; "
                f"{self.unchanged} would change nothing, {self.already_queued} already waiting, "
                f"{self.refused} refused by the checks, {self.not_found} for offices not in this directory "
                f"({self.findings} findings and {self.closures} closures from the source).")


def _current(office: Office, key: str) -> str:
    value = getattr(office, key)
    if isinstance(value, Status):
        return value.value
    return value or ""


def _checked_update(payload: dict) -> dict:
    """The submission checks of an `update` request (routers/change_requests.py), then its stored form."""
    from ..routers import change_requests as cr

    if phi_guard.normalize_office_nulls(payload):
        raise HTTPException(400, "empty")
    cr._reject_non_string_fields(payload, cr._TEXT_TYPE_CHECKED_KEYS)
    phi_guard.check_value("payload", payload, judge=cr._judge_payload_value)
    markup_guard.check_payload(payload)
    cr._validate_payload_statuses(payload)
    cr._reject_oversized_stored_values(payload)
    return canonicalise_fields(payload)


def _checked_closure(payload: dict) -> dict:
    from ..routers import change_requests as cr

    phi_guard.check_value("payload", payload, judge=cr._judge_payload_value)
    markup_guard.check_payload(payload)
    cr._validate_closure_payload(payload)
    return payload


def sync(db: Session, org: Organization, source: DirectorySource, *, apply: bool) -> SyncReport:
    """File `source`'s findings and closures for `org` as Pending requests (the module docstring). Commits on
    `apply`, else rolls back."""
    if org.kind != "tenant":
        raise SyncRefused("Only a clinic's own directory takes suggestions from a source.")
    report = SyncReport()
    try:
        offices = {o.source_ref: o for o in db.query(Office).filter(
            Office.org_id == org.id, Office.source_ref.isnot(None))}
        refs = sorted(offices)
        if not refs:
            db.rollback()
            return report
        findings = source.findings(org.slug, refs)
        closures = source.closures(org.slug, refs)
        report.findings, report.closures = len(findings), len(closures)
        system_id = engine_user.get_or_create(db, org.id)
        ids = [o.id for o in offices.values()]
        pending = db.query(ChangeRequest).filter(
            ChangeRequest.org_id == org.id, ChangeRequest.status == "Pending",
            ChangeRequest.office_id.in_(ids)).all()

        for finding in findings:
            office = offices.get(finding.ref)
            if office is None:
                report.not_found += 1
                continue
            changes = {FIELD_KEYS.get(k, k): v for k, v in finding.changes.items()}
            proposed = canonicalise_fields(changes)
            now = canonicalise_fields({k: _current(office, k) for k in changes})
            payload = {k: v for k, v in proposed.items() if v != now[k]}
            if not payload:
                report.unchanged += 1
                continue
            try:
                payload = _checked_update(payload)
            except _REFUSALS:
                report.refused += 1
                continue
            if any(p.office_id == office.id and p.change_type == "update" and p.submitted_by == system_id
                   and p.payload == payload for p in pending):
                report.already_queued += 1
                continue
            request = ChangeRequest(org_id=org.id, submitted_by=system_id, change_type="update",
                                    office_id=office.id, payload=payload,
                                    changes_summary=finding.note or FINDING_SUMMARY, status="Pending")
            db.add(request)
            pending.append(request)
            report.queued_changes += 1

        for closure in closures:
            office = offices.get(closure.ref)
            if office is None:
                report.not_found += 1
                continue
            if office.is_closed:
                report.unchanged += 1
                continue
            if any(p.office_id == office.id and p.change_type == "close_office" for p in pending) \
                    or scheduled_closures.scheduled_for(db, office.id) is not None:
                report.already_queued += 1
                continue
            payload = {"reason": closure.reason}
            if closure.closed_on is not None:
                payload["closed_on"] = closure.closed_on.isoformat()
            try:
                payload = _checked_closure(payload)
            except _REFUSALS:
                report.refused += 1
                continue
            request = ChangeRequest(org_id=org.id, submitted_by=system_id, change_type="close_office",
                                    office_id=office.id, payload=payload, changes_summary=CLOSURE_SUMMARY,
                                    status="Pending")
            db.add(request)
            pending.append(request)
            report.queued_closures += 1

        audit.record(db, db.get(User, system_id), SYNC_EVENT, **report.counts())
        if apply:
            db.commit()
            report.applied = True
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    return report


__all__ = ["CLOSURE_SUMMARY", "FINDING_SUMMARY", "SYNC_EVENT", "SyncRefused", "SyncReport", "sync"]
