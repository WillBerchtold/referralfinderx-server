"""The daily sweep (app/phi_sweep.py): clears stored values that look like
patient information, tells whoever is affected, and never once writes, prints
or logs the text it found.

Every value here is synthetic -- see test_phi_guard_routes.py's module
docstring for the corpus this suite shares.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest

from app import phi_sweep
from app.models import (
    ChangeRequest,
    CustomColumn,
    Notification,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    PersonalNote,
    Snapshot,
    SupportTicket,
    TicketMessage,
    UsageEvent,
)
from app.routers.phi_review import MAX_REMOVALS, _removals

from .conftest import _core_insert, auth_headers

SYNTHETIC_MRN = "SYNTHETIC MRN TEST0000"
SYNTHETIC_SSN = "SYNTHETIC SSN 000-00-0000"
CLEAN = "SYNTHETIC clean note: call the front desk, re-verify 03/2026, fax 262-555-0199"


def _office(seeded):
    return seeded["offices"]["cardio_pdvc"]


def _set_office_notes(db_session, office_id, text):
    """Write `office.notes` through Core, bypassing the ORM `before_flush`
    guard (app/phi_guard.py) -- these tests are seeding a value *as already
    stored*, exactly the state the sweep exists to find, not exercising the
    door check (that is test_phi_guard_routes.py's and test_phi_guard_orm.
    py's job)."""
    db_session.execute(Office.__table__.update().where(Office.__table__.c.id == office_id).values(notes=text))
    db_session.commit()


def _add_office_with_notes(db_session, org_id, provider_name, text):
    result = db_session.execute(
        Office.__table__.insert().values(org_id=org_id, provider_name=provider_name, notes=text)
    )
    db_session.commit()
    return result.inserted_primary_key[0]


def _sweep_events(db_session):
    return db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()


def _notices_for(db_session, user_id):
    return (
        db_session.query(Notification)
        .filter(Notification.user_id == user_id, Notification.type == "phi_removed")
        .all()
    )


# --- clearing, per source ------------------------------------------------------

def test_office_notes_are_cleared_and_masters_are_notified(db_session, seeded):
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(office)
    assert office.notes == ""
    assert result.cleared["offices.notes"] == 1
    events = _sweep_events(db_session)
    assert len(events) == 1
    assert events[0].details == {
        "source": "offices.notes", "field": "notes",
        "office_id": office.id, "ref_id": str(office.id), "rules": ["mrn"],
    }
    notices = _notices_for(db_session, seeded["users"]["owner"].id)
    assert len(notices) == 1
    assert notices[0].payload["office_name"] == office.provider_name
    assert notices[0].payload["labels"] == ["Looks like a medical record number"]


def test_a_clean_office_note_is_untouched(db_session, seeded):
    office = _office(seeded)
    office.notes = CLEAN
    db_session.commit()

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(office)
    assert office.notes == CLEAN
    assert _sweep_events(db_session) == []


def test_a_matching_personal_note_is_deleted_and_the_author_is_notified(db_session, seeded):
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    note = _core_insert(db_session, PersonalNote, user_id=staff.id, office_id=office.id, text=SYNTHETIC_MRN)
    note_id = note.id

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    assert db_session.get(PersonalNote, note_id) is None
    notices = _notices_for(db_session, staff.id)
    assert len(notices) == 1
    assert "text" not in notices[0].payload
    assert "sample" not in notices[0].payload


def test_a_matching_note_from_a_disabled_author_notifies_masters_instead(db_session, seeded):
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    staff.disabled_at = datetime.now(timezone.utc)
    db_session.commit()
    _core_insert(db_session, PersonalNote, user_id=staff.id, office_id=office.id, text=SYNTHETIC_MRN)

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    assert _notices_for(db_session, staff.id) == []
    assert len(_notices_for(db_session, seeded["users"]["owner"].id)) == 1


def test_closure_reason_and_notes_are_cleared_independently(db_session, seeded):
    office = _office(seeded)
    db_session.execute(
        OfficeClosure.__table__.insert().values(
            office_id=office.id, reason=SYNTHETIC_MRN, notes=SYNTHETIC_SSN,
            recorded_by_id=seeded["users"]["steward"].id,
        )
    )
    db_session.commit()

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    updated = db_session.get(OfficeClosure, office.id)
    assert updated.reason == ""
    assert updated.notes == ""
    assert result.cleared["office_closures.reason"] == 1
    assert result.cleared["office_closures.notes"] == 1


def test_custom_column_value_is_cleared(db_session, seeded):
    office = _office(seeded)
    col = CustomColumn(org_id=seeded["org"].id, name="Procedures")
    db_session.add(col)
    db_session.flush()
    db_session.execute(
        OfficeCustomValue.__table__.insert().values(office_id=office.id, column_id=col.id, value=SYNTHETIC_MRN)
    )
    db_session.commit()

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    row = db_session.get(OfficeCustomValue, (office.id, col.id))
    assert row.value == ""


def test_change_request_changes_summary_and_payload_are_cleared(db_session, seeded):
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"phone": "262-555-0100", "notes": SYNTHETIC_MRN}, changes_summary=SYNTHETIC_SSN,
        status="Approved",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.changes_summary == ""
    assert cr.payload["notes"] == ""
    assert cr.payload["phone"] == "262-555-0100"  # untouched
    notices = _notices_for(db_session, staff.id)
    assert len(notices) == 2  # one for changes_summary, one for payload.notes


def test_payload_notes_and_reason_are_walked_leaf_by_leaf_not_stringified(db_session, seeded):
    """A match hidden inside a list or dict value must be found and cleared
    by the sweep's own scan -- walking every
    string leaf with the same walker `_clear_matches` uses for packet/
    channels, never `phi.detect(str(value))`. `str()` on anything but a
    plain string reads its Python repr (`str(['a match'])` is
    `"['a match']"`, quotes and brackets included), which can dodge a rule a
    bare string would trip, and never actually clears the value underneath
    -- the ORM flush guard's own nested walker would then catch what this
    scan missed and roll the whole commit back, silently leaving even a
    plain-string sibling field (here, `reason`) uncleared too. The case: a
    non-empty NBSP-glued match nested inside a list."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    nbsp_ssn = "SYNTHETIC SSN 000 00 0000"
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": [nbsp_ssn], "reason": SYNTHETIC_SSN}, changes_summary="",
        status="Rejected",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload.get("reason") == ""
    notes = cr.payload.get("notes")
    assert notes in ("", [], [""])
    assert result.cleared["change_requests.payload.notes"] == 1
    assert result.cleared["change_requests.payload.reason"] == 1


def test_payload_notes_dict_leaf_is_walked_too(db_session, seeded):
    """Same fix, a dict this time -- not just a list -- proving the walk is
    genuinely leaf-by-leaf and not special-cased to one container shape."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": {"detail": SYNTHETIC_MRN, "label": "Cover letter"}, "reason": ""},
        changes_summary="", status="Rejected",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload["notes"]["detail"] == ""
    assert cr.payload["notes"]["label"] == "Cover letter"  # untouched


def test_pending_payload_notes_removes_the_key_rather_than_blanking_it(db_session, seeded):
    """A pending approval must not silently copy an empty string over real
    office notes, so the sweep removes the key instead of blanking it."""
    office = _office(seeded)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id, change_type="update",
        office_id=office.id, payload={"notes": SYNTHETIC_MRN}, changes_summary="", status="Pending",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert "notes" not in cr.payload


def test_pending_payload_notes_list_clears_only_the_matching_item(db_session, seeded):
    """A Pending request's `notes` can (for a legacy row -- submit refuses a
    non-string) be a list. When one item matches
    and another does not, the sweep clears only the matching item -- it must
    never delete the whole `notes` key the way it does for a plain-string
    match, because that would throw away the untouched sibling item too, not
    just the one that matched."""
    office = _office(seeded)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id, change_type="update",
        office_id=office.id, payload={"notes": [SYNTHETIC_MRN, "Cover letter"]},
        changes_summary="", status="Pending",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload["notes"] == ["", "Cover letter"]
    assert result.cleared["change_requests.payload.notes"] == 1


def test_rejection_reason_notifies_the_decider(db_session, seeded):
    steward = seeded["users"]["steward"]
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id, change_type="update",
        office_id=_office(seeded).id, payload={}, changes_summary="", status="Rejected",
        rejection_reason=SYNTHETIC_MRN, processed_by=steward.id,
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.rejection_reason == ""
    assert len(_notices_for(db_session, steward.id)) == 1


def test_ticket_subject_and_message_are_cleared(db_session, seeded):
    staff = seeded["users"]["staff"]
    ticket = _core_insert(
        db_session, SupportTicket, org_id=seeded["org"].id, user_id=staff.id,
        category="data_problem", subject=SYNTHETIC_MRN, status="open",
    )
    message = _core_insert(db_session, TicketMessage, ticket_id=ticket.id, author_id=staff.id, body=SYNTHETIC_SSN)

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(ticket)
    db_session.refresh(message)
    assert ticket.subject == ""
    assert message.body == ""
    assert len(_notices_for(db_session, staff.id)) == 2


# --- idempotence and the race -------------------------------------------------

def test_a_second_run_changes_nothing(db_session, seeded):
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    phi_sweep.run(db_session, org_id=seeded["org"].id)
    first_events = len(_sweep_events(db_session))
    first_notices = len(_notices_for(db_session, seeded["users"]["owner"].id))

    result_two = phi_sweep.run(db_session, org_id=seeded["org"].id)

    assert result_two.total_cleared == 0
    assert len(_sweep_events(db_session)) == first_events
    assert len(_notices_for(db_session, seeded["users"]["owner"].id)) == first_notices


def test_a_row_cleaned_up_before_the_sweep_reads_it_is_left_alone(db_session, seeded):
    """Simulates the race between an edit and the sweep: nothing to clear
    once the value is already clean by the time the sweep looks at the row."""
    office = _office(seeded)
    office.notes = CLEAN  # never was a match
    db_session.commit()

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    assert result.cleared["offices.notes"] == 0


# --- dry run --------------------------------------------------------------

def test_dry_run_writes_nothing_but_reports_the_same_counts(db_session, seeded):
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=True)

    db_session.refresh(office)
    assert office.notes == SYNTHETIC_MRN  # untouched
    assert result.cleared["offices.notes"] == 1
    assert _sweep_events(db_session) == []
    assert _notices_for(db_session, seeded["users"]["owner"].id) == []


# --- bounded ----------------------------------------------------------------

def test_hitting_max_rows_marks_the_source_incomplete(db_session, seeded):
    org = seeded["org"]
    for i in range(3):
        _add_office_with_notes(db_session, org.id, f"Bounded office {i}", SYNTHETIC_MRN)

    result = phi_sweep.run(db_session, org_id=org.id, max_rows=2)

    assert "offices.notes" in result.incomplete
    assert not result.complete


def test_the_cli_exits_nonzero_when_incomplete(db_session, seeded, monkeypatch):
    org = seeded["org"]
    for i in range(3):
        _add_office_with_notes(db_session, org.id, f"Bounded office {i}", SYNTHETIC_MRN)

    from app import phi_sweep as sweep_module

    # `main()` imports SessionLocal from app.db at call time, so patching it
    # here reaches that lookup without needing a real database URL.
    monkeypatch.setattr("app.db.SessionLocal", lambda: _NoCloseWrapper(db_session))

    code = sweep_module.main(["--org-id", org.id, "--max-rows", "2"])
    assert code == 1


class _NoCloseWrapper:
    """The CLI calls `session.close()` in a `finally`; the shared test
    `db_session` fixture owns that lifecycle instead, so this swallows the
    close and delegates everything else."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        pass


# --- notice cap ----------------------------------------------------------------

def test_more_than_the_cap_folds_into_one_summary_notice(db_session, seeded):
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    for i in range(25):
        _core_insert(db_session, PersonalNote, user_id=staff.id, office_id=office.id,
                     text=f"SYNTHETIC MRN TEST{i:04d}")

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    notices = _notices_for(db_session, staff.id)
    assert len(notices) == phi_sweep.NOTICE_CAP_PER_RECIPIENT + 1
    summary = [n for n in notices if n.payload.get("summary")]
    assert len(summary) == 1
    assert summary[0].payload["count"] == 25 - phi_sweep.NOTICE_CAP_PER_RECIPIENT


# --- never copies the sentence -------------------------------------------------

def test_the_sweep_never_prints_or_logs_the_matched_text(db_session, seeded, capsys, caplog):
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    with caplog.at_level(logging.DEBUG):
        result = phi_sweep.run(db_session, org_id=seeded["org"].id)
        phi_sweep.print_summary(result)

    out = capsys.readouterr().out
    assert SYNTHETIC_MRN not in out
    assert "TEST0000" not in out
    assert SYNTHETIC_MRN not in caplog.text

    # Every row, every table: the text must not have moved anywhere else either.
    for row in db_session.query(UsageEvent).all():
        assert SYNTHETIC_MRN not in str(row.details)
    for row in db_session.query(Notification).all():
        assert SYNTHETIC_MRN not in str(row.payload)


# --- copies of an already-cleared field --------------------------------------
#
# A rejection reason and a ticket subject are copied into notifications and
# the activity log; the sweep clears those copies too.

def test_copies_of_a_rejection_reason_and_a_ticket_subject_are_cleared(client, db_session, seeded):
    org = seeded["org"].id
    staff = seeded["users"]["staff"].id
    steward = seeded["users"]["steward"].id
    cr = _core_insert(
        db_session, ChangeRequest, org_id=org, submitted_by=staff, change_type="update",
        office_id=_office(seeded).id, payload={"phone": "262-555-0100"}, changes_summary="Synthetic",
        status="Rejected", rejection_reason=SYNTHETIC_SSN, processed_by=steward,
    )
    event = _core_insert(
        db_session, UsageEvent, org_id=org, user_id=steward, event_type="change_request.rejected",
        details={"request_id": "synthetic", "reason": SYNTHETIC_SSN},
    )
    reject_notice = _core_insert(
        db_session, Notification, user_id=staff, type="change_request_rejected",
        payload={"request_id": "synthetic", "reason": SYNTHETIC_SSN},
    )
    reply_notice = _core_insert(
        db_session, Notification, user_id=staff, type="ticket_reply",
        payload={"ticket_id": "synthetic", "subject": SYNTHETIC_SSN},
    )
    status_notice = _core_insert(
        db_session, Notification, user_id=staff, type="ticket_status_changed",
        payload={"ticket_id": "synthetic", "subject": SYNTHETIC_SSN},
    )

    result = phi_sweep.run(db_session, org_id=org)

    db_session.refresh(cr)
    assert cr.rejection_reason == ""
    db_session.refresh(event)
    assert "reason" not in event.details               # removed, not blanked
    db_session.refresh(reject_notice)
    assert reject_notice.payload["reason"] == ""
    assert reject_notice.payload["request_id"] == "synthetic"   # other keys stay
    db_session.refresh(reply_notice)
    assert reply_notice.payload["subject"] == ""
    db_session.refresh(status_notice)
    assert status_notice.payload["subject"] == ""

    assert result.cleared["copies.usage_events.change_request_rejected"] == 1
    assert result.cleared["copies.notifications.change_request_rejected"] == 1
    assert result.cleared["copies.notifications.ticket_reply"] == 1
    assert result.cleared["copies.notifications.ticket_status_changed"] == 1

    # /logs/export reads UsageEvent.details, which is the copy this test just
    # cleared (not Notification, which that route never serves): the export
    # body no longer carries the text either.
    owner = seeded["users"]["owner"].email
    logs = client.post("/logs/export", headers=auth_headers(owner))
    assert logs.status_code == 200
    assert SYNTHETIC_SSN not in logs.text


def test_copies_are_cleared_with_no_second_notice(db_session, seeded):
    """The field a copy was taken from already told someone (the decider, for
    a rejection reason -- see test_rejection_reason_notifies_the_decider);
    the copy's own clear queues nothing further, for anyone."""
    org = seeded["org"].id
    staff = seeded["users"]["staff"].id
    steward = seeded["users"]["steward"].id
    _core_insert(
        db_session, ChangeRequest, org_id=org, submitted_by=staff, change_type="update",
        office_id=_office(seeded).id, payload={}, changes_summary="", status="Rejected",
        rejection_reason=SYNTHETIC_MRN, processed_by=steward,
    )
    _core_insert(
        db_session, Notification, user_id=staff, type="change_request_rejected",
        payload={"request_id": "synthetic", "reason": SYNTHETIC_MRN},
    )

    phi_sweep.run(db_session, org_id=org)

    # One notice total, from the rejection_reason source itself (to the
    # decider); the copy pass (recipients=[]) adds none, to staff or anyone.
    all_phi_removed = db_session.query(Notification).filter(Notification.type == "phi_removed").all()
    assert len(all_phi_removed) == 1
    assert all_phi_removed[0].user_id == steward
    assert _notices_for(db_session, staff) == []


def test_copy_events_are_recorded_with_source_copy(db_session, seeded):
    org = seeded["org"].id
    staff = seeded["users"]["staff"].id
    _core_insert(
        db_session, Notification, user_id=staff, type="ticket_reply",
        payload={"ticket_id": "synthetic", "subject": SYNTHETIC_MRN},
    )

    phi_sweep.run(db_session, org_id=org)

    copy_events = [
        e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
        if e.details.get("source") == "copy"
    ]
    assert len(copy_events) == 1
    assert copy_events[0].details["field"] == "subject"


def test_security_alert_bounced_mail_subject_is_swept(db_session, seeded):
    """An earlier mail bounce/complaint webhook (since removed; its rows
    remain) copied the failed mail's subject into every Master's
    security_alert notification at payload.details.subject -- the same text
    the mail sender checks before a mail goes out, in a row written before
    that check existed."""
    org = seeded["org"].id
    owner = seeded["users"]["owner"].id
    note = _core_insert(
        db_session, Notification, user_id=owner, type="security_alert",
        payload={
            "event_type": "email_delivery_failed", "summary": "Email bounced.",
            "details": {
                "resend_event": "email.bounced", "to": "clinic@example.org",
                "subject": SYNTHETIC_SSN, "reason": "mailbox full", "email_id": "abc123",
            },
        },
    )

    result = phi_sweep.run(db_session, org_id=org)

    db_session.refresh(note)
    assert note.payload["details"]["subject"] == ""
    assert note.payload["details"]["reason"] == "mailbox full"   # other keys stay
    assert note.payload["summary"] == "Email bounced."           # untouched
    assert result.cleared["copies.notifications.security_alert"] == 1
    copy_events = [
        e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
        if e.details.get("source") == "copy" and e.details.get("field") == "details.subject"
    ]
    assert len(copy_events) == 1
    # A copy queues no notice of its own -- the mail's own refusal or the
    # source field's own clear already told whoever needed telling.
    assert _notices_for(db_session, owner) == []


def test_security_alert_clean_bounced_mail_subject_is_untouched(db_session, seeded):
    org = seeded["org"].id
    owner = seeded["users"]["owner"].id
    note = _core_insert(
        db_session, Notification, user_id=owner, type="security_alert",
        payload={
            "event_type": "email_delivery_failed", "summary": "Email bounced.",
            "details": {"resend_event": "email.bounced", "to": "clinic@example.org",
                        "subject": "New alpha application", "reason": "mailbox full",
                        "email_id": "abc123"},
        },
    )

    phi_sweep.run(db_session, org_id=org)

    db_session.refresh(note)
    assert note.payload["details"]["subject"] == "New alpha application"


# --- notices name the thing ----------------------------------------------------

def test_ticket_notice_carries_filed_date_and_category_not_the_subject(db_session, seeded):
    staff = seeded["users"]["staff"]
    ticket = _core_insert(
        db_session, SupportTicket, org_id=seeded["org"].id, user_id=staff.id,
        category="data_problem", subject=SYNTHETIC_MRN, status="open",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    notices = _notices_for(db_session, staff.id)
    assert len(notices) == 1
    payload = notices[0].payload
    assert payload["category"] == "data_problem"
    assert payload["ticket_filed"] == ticket.created_at.date().isoformat()
    assert SYNTHETIC_MRN not in str(payload)


def test_pending_add_office_notice_falls_back_to_the_proposed_provider_name(db_session, seeded):
    staff = seeded["users"]["staff"].id
    cr = _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff,
        change_type="add_office", office_id=None,
        payload={"provider_name": "Synthetic New Clinic", "notes": SYNTHETIC_MRN},
        changes_summary="", status="Pending",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    events = [
        e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
        if e.details.get("ref_id") == str(cr.id)
    ]
    assert len(events) == 1
    assert events[0].details["office_id"] is None
    notices = _notices_for(db_session, staff)
    assert len(notices) == 1
    assert notices[0].payload["office_name"] == "Synthetic New Clinic"


def test_pending_add_office_notice_provider_name_fallback_is_cut_to_120_chars(db_session, seeded):
    """The 120-character cut, with a long `provider_name`."""
    staff = seeded["users"]["staff"].id
    long_name = "Synthetic Clinic " + ("X" * 200)
    cr = _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff,
        change_type="add_office", office_id=None,
        payload={"provider_name": long_name, "notes": SYNTHETIC_MRN},
        changes_summary="", status="Pending",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    events = [
        e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
        if e.details.get("ref_id") == str(cr.id)
    ]
    assert len(events) == 1
    notices = _notices_for(db_session, staff)
    assert len(notices) == 1
    assert notices[0].payload["office_name"] == long_name[:120]
    assert len(notices[0].payload["office_name"]) == 120


def test_pending_add_offices_notice_falls_back_to_the_proposed_provider_name(db_session, seeded):
    """`add_offices` (plural, several sites in one request), beside
    `add_office`: `_office_name_for` reads the same top-level
    `provider_name`, since `add_offices` requires it too
    (`routers/change_requests.py`)."""
    staff = seeded["users"]["staff"].id
    cr = _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff,
        change_type="add_offices", office_id=None,
        payload={
            "provider_name": "Synthetic Multi-Site Clinic",
            "notes": SYNTHETIC_MRN,
            "locations": [{"location": "Synthetic Site A"}, {"location": "Synthetic Site B"}],
        },
        changes_summary="", status="Pending",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    events = [
        e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
        if e.details.get("ref_id") == str(cr.id)
    ]
    assert len(events) == 1
    assert events[0].details["office_id"] is None
    notices = _notices_for(db_session, staff)
    assert len(notices) == 1
    assert notices[0].payload["office_name"] == "Synthetic Multi-Site Clinic"


def test_pending_add_office_notice_never_builds_the_name_from_str_of_a_container(db_session, seeded):
    """A legacy or malformed pending `add_office`/`add_offices` row can
    carry a non-string
    `payload["provider_name"]` -- a list or dict -- past the door (the door
    only exists once a request is submitted through it; a row seeded by
    Core, a migration or a future script bypasses it entirely). Building the
    notice's `office_name` from `str(provider_name)` would land a list
    holding a synthetic SSN as the Python repr
    `\"['SYNTHETIC SSN 000-00-0000']\"` -- itself patient-shaped text --
    inside the `phi_removed` notice. A non-string `provider_name` proposes no
    name at all, judged string by string, never by its `str()` repr (the
    same rule as for `notes`/`reason`)."""
    staff = seeded["users"]["staff"].id
    list_cr = _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff,
        change_type="add_office", office_id=None,
        payload={"provider_name": [SYNTHETIC_SSN], "notes": SYNTHETIC_MRN},
        changes_summary="", status="Pending",
    )
    dict_cr = _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff,
        change_type="add_offices", office_id=None,
        payload={"provider_name": {"name": SYNTHETIC_SSN}, "notes": SYNTHETIC_MRN},
        changes_summary="", status="Pending",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    events = {
        e.details.get("ref_id"): e
        for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
    }
    assert str(list_cr.id) in events
    assert str(dict_cr.id) in events
    notices = _notices_for(db_session, staff)
    assert len(notices) == 4  # the nested name and the note on each request
    for cr in (list_cr, dict_cr):
        db_session.refresh(cr)
        assert SYNTHETIC_SSN not in str(cr.payload)
    for notice in notices:
        office_name = notice.payload["office_name"]
        assert office_name == ""
        assert SYNTHETIC_SSN not in office_name
        assert "[" not in office_name and "{" not in office_name
        assert SYNTHETIC_SSN not in str(notice.payload)


# --- snapshot expiry ------------------------------------------------------------

def _add_snapshot(db_session, org_id, *, age_days):
    snap = Snapshot(org_id=org_id, action="test", description="", payload={})
    db_session.add(snap)
    db_session.flush()
    db_session.execute(
        Snapshot.__table__.update().where(Snapshot.__table__.c.id == snap.id)
        .values(created_at=datetime.now(timezone.utc) - timedelta(days=age_days))
    )
    db_session.commit()
    return snap.id


def test_snapshot_expiry_dry_run_counts_without_deleting(db_session, seeded):
    org = seeded["org"].id
    old_id = _add_snapshot(db_session, org, age_days=phi_sweep.SNAPSHOT_RETENTION_DAYS + 1)
    _add_snapshot(db_session, org, age_days=1)  # recent, not due

    result = phi_sweep.run(db_session, org_id=org, dry_run=True)

    assert result.scanned["snapshots"] == 1     # one organization
    assert result.cleared["snapshots"] == 1      # one snapshot due
    assert db_session.get(Snapshot, old_id) is not None    # untouched


def test_snapshot_expiry_apply_deletes_only_the_expired_one(db_session, seeded):
    org = seeded["org"].id
    old_id = _add_snapshot(db_session, org, age_days=phi_sweep.SNAPSHOT_RETENTION_DAYS + 1)
    recent_id = _add_snapshot(db_session, org, age_days=1)

    result = phi_sweep.run(db_session, org_id=org)

    assert result.cleared["snapshots"] == 1
    assert db_session.get(Snapshot, old_id) is None
    assert db_session.get(Snapshot, recent_id) is not None


# --- robustness ----------------------------------------------------------------

def test_commit_per_source_survives_a_later_source_raising(db_session, seeded, monkeypatch):
    """A source's clears are committed as that source finishes, not held in
    one transaction for the whole run -- so a later source raising leaves an
    earlier source's clear durably in place."""
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    def _boom(db, org_id, max_rows, dry_run, notifier, results):
        raise RuntimeError("synthetic failure after an earlier source committed")

    monkeypatch.setattr(phi_sweep, "_SOURCES", (phi_sweep._sweep_offices_notes, _boom))

    with pytest.raises(RuntimeError):
        phi_sweep.run(db_session, org_id=seeded["org"].id)

    # A fresh read (not db_session.refresh, which would rely on the same
    # possibly-aborted transaction) proves the office row is durably cleared.
    reread = db_session.query(Office).filter(Office.id == office.id).one()
    assert reread.notes == ""


def test_notices_commit_with_their_source(db_session, seeded, monkeypatch):
    """A `phi_removed` notice commits in the same transaction as the source
    that found it. Queued for one final commit after every source finished,
    a later source raising would lose an earlier, already-committed source's
    notices, though its clears and phi.swept events survive (see
    test_commit_per_source_survives_a_later_source_raising)."""
    office = _office(seeded)
    _set_office_notes(db_session, office.id, SYNTHETIC_MRN)

    def _boom(db, org_id, max_rows, dry_run, notifier, results):
        raise RuntimeError("synthetic failure after an earlier source committed")

    monkeypatch.setattr(phi_sweep, "_SOURCES", (phi_sweep._sweep_offices_notes, _boom))

    with pytest.raises(RuntimeError):
        phi_sweep.run(db_session, org_id=seeded["org"].id)

    notices = (
        db_session.query(Notification)
        .filter(Notification.user_id == seeded["users"]["owner"].id, Notification.type == "phi_removed")
        .all()
    )
    assert len(notices) == 1


def test_notice_cap_summary_still_folds_correctly_across_sources(db_session, seeded):
    """The per-recipient cap stays a property of the whole run even though
    each notice writes with its own source's commit: a
    recipient who crosses the cap partway through one source, then gets more
    matches from a second source, still ends up with exactly one summary
    notice whose count covers every source's overflow."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    for i in range(phi_sweep.NOTICE_CAP_PER_RECIPIENT + 3):
        _core_insert(db_session, PersonalNote, user_id=staff.id, office_id=office.id,
                     text=f"SYNTHETIC MRN TEST{i:04d}")
    # A second source's match for the same recipient, after the cap is
    # already past on the first source.
    _core_insert(
        db_session, ChangeRequest, org_id=seeded["org"].id, submitted_by=staff.id,
        change_type="update", office_id=office.id, payload={}, changes_summary=SYNTHETIC_SSN,
        status="Approved",
    )

    phi_sweep.run(db_session, org_id=seeded["org"].id)

    notices = _notices_for(db_session, staff.id)
    summary = [n for n in notices if n.payload.get("summary")]
    assert len(summary) == 1
    assert len(notices) == phi_sweep.NOTICE_CAP_PER_RECIPIENT + 1
    assert summary[0].payload["count"] == 4  # 3 from personal_notes + 1 from change_requests


def test_removals_uses_limit_and_a_separate_count(db_session, seeded):
    org = seeded["org"].id
    total_rows = MAX_REMOVALS + 5
    for i in range(total_rows):
        _core_insert(
            db_session, UsageEvent, org_id=org, user_id=None, event_type="phi.swept",
            details={"source": "offices.notes", "field": "notes", "office_id": None,
                     "ref_id": str(i), "rules": ["mrn"]},
        )

    page, total = _removals(db_session, org)

    assert total == total_rows
    assert len(page) == MAX_REMOVALS


# --- the detector's ceiling binds the sweep too ---------------------------------
#
# `phi.MAX_INPUT_CODEPOINTS` (20,000 code points, `app/phi.py`) is the bound
# the door refuses at; on the sweep's side, a stored value already past it is
# never handed to `phi.detect` -- scanning it could stall on unbounded NFKC
# work. A too-long value is left exactly as it is (never cleared -- this
# module has no way to say whether it matches) and counted as `flagged`
# instead, for a person to open the record and read directly.

def _guard_detect_calls(monkeypatch):
    """Wraps `phi.detect` (the same module object `phi_sweep.py` imported,
    so patching it here reaches every call site) so the test can assert,
    after the run, that nothing over the ceiling was ever passed to it --
    stronger than checking the outcome alone, which could pass by
    coincidence if a bug called `detect` on the long text and it simply
    found nothing."""
    real_detect = phi_sweep.phi.detect
    calls: list[str] = []

    def _spy(text, rules=None):
        calls.append(text)
        return real_detect(text, rules)

    monkeypatch.setattr(phi_sweep.phi, "detect", _spy)
    return calls


def test_an_oversized_office_note_is_flagged_and_never_handed_to_detect(db_session, seeded, monkeypatch):
    office = _office(seeded)
    too_long = "x" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    _set_office_notes(db_session, office.id, too_long)
    calls = _guard_detect_calls(monkeypatch)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(office)
    assert office.notes == too_long  # left exactly as it was, not cleared
    assert result.cleared["offices.notes"] == 0
    assert result.flagged["offices.notes"] == 1
    assert result.total_flagged == 1
    assert _sweep_events(db_session) == []  # not recorded as a clear -- nothing was cleared
    assert not any(len(c) > phi_sweep.phi.MAX_INPUT_CODEPOINTS for c in calls), (
        "phi.detect was called with text over the ceiling"
    )


def test_an_office_note_exactly_at_the_ceiling_is_scanned_normally(db_session, seeded):
    """The boundary itself is not flagged -- only strictly longer than the
    ceiling is (`phi.detect`'s own `len(text) > MAX_INPUT_CODEPOINTS`, which
    `_bounded_findings` mirrors exactly)."""
    office = _office(seeded)
    at_ceiling = SYNTHETIC_MRN + "x" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS - len(SYNTHETIC_MRN))
    assert len(at_ceiling) == phi_sweep.phi.MAX_INPUT_CODEPOINTS
    _set_office_notes(db_session, office.id, at_ceiling)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(office)
    assert office.notes == ""  # scanned, matched, cleared -- not flagged
    assert result.cleared["offices.notes"] == 1
    assert result.flagged["offices.notes"] == 0


def test_a_clean_oversized_note_is_flagged_the_same_as_a_matching_one(db_session, seeded, monkeypatch):
    """The ceiling is a safety bound, not a detector -- an oversized value is
    flagged because its length alone makes it unsafe to scan, whether or not
    it would have matched anything. Nothing here can tell the two apart, so
    it never tries to."""
    office = _office(seeded)
    too_long_clean = ("call the front desk, re-verify soon. " * 600)
    assert len(too_long_clean) > phi_sweep.phi.MAX_INPUT_CODEPOINTS
    _set_office_notes(db_session, office.id, too_long_clean)
    calls = _guard_detect_calls(monkeypatch)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(office)
    assert office.notes == too_long_clean
    assert result.cleared["offices.notes"] == 0
    assert result.flagged["offices.notes"] == 1
    assert not any(len(c) > phi_sweep.phi.MAX_INPUT_CODEPOINTS for c in calls)


def test_dry_run_flags_the_same_as_apply_and_writes_nothing(db_session, seeded):
    office = _office(seeded)
    too_long = "x" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    _set_office_notes(db_session, office.id, too_long)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=True)

    db_session.refresh(office)
    assert office.notes == too_long
    assert result.flagged["offices.notes"] == 1
    assert _sweep_events(db_session) == []


def test_clear_matches_leaves_an_oversized_leaf_untouched_beside_a_real_match(monkeypatch):
    """Unit-level, on `_clear_matches` directly (no session, no ORM flush
    guard in the way -- see the module-level note above this section): a
    dict with one leaf over the ceiling and one leaf a genuine match. The
    oversized leaf is left exactly as it is and counted once in `flagged`;
    the matching leaf is still cleared; one long leaf never stops the rest
    of the structure being checked normally."""
    too_long = "y" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    calls = _guard_detect_calls(monkeypatch)

    new_value, findings, flagged = phi_sweep._clear_matches(
        {"oversized": too_long, "detail": SYNTHETIC_MRN}, frozenset(),
    )

    assert new_value["oversized"] == too_long  # untouched
    assert new_value["detail"] == ""            # genuine match, cleared
    assert [f.rule for f in findings] == ["mrn"]
    assert flagged == 1
    assert not any(len(c) > phi_sweep.phi.MAX_INPUT_CODEPOINTS for c in calls)


def test_clear_matches_leaves_an_oversized_dict_key_in_place_not_dropped(monkeypatch):
    """A dict *key* over the ceiling can't be judged either -- unlike an
    ordinary matching key (which the door and the sweep both drop
    wholesale), a too-long key is left in place, entry and all, since
    nothing here can say whether it is a match to drop."""
    too_long_key = "z" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    calls = _guard_detect_calls(monkeypatch)

    new_value, findings, flagged = phi_sweep._clear_matches(
        [{too_long_key: "value"}], frozenset(),
    )

    assert new_value == [{too_long_key: "value"}]  # entry kept whole, not dropped
    assert findings == []
    assert flagged == 1
    assert not any(len(c) > phi_sweep.phi.MAX_INPUT_CODEPOINTS for c in calls)


def test_an_oversized_payload_leaf_beside_a_real_match_in_the_same_key_is_flagged_not_cleared(
    db_session, seeded,
):
    """The same shape end to end, through `phi_sweep.run`: a change-request
    `payload.notes` dict with one leaf over the ceiling and one leaf a
    genuine match, both under the *same* top-level key.

    The ORM flush guard judges whole top-level PAYLOAD_TEXT_KEYS values,
    diffed against what was committed, never a leaf inside one -- so a
    *changed* key (this row's `notes`, since `detail` would clear) is judged
    in full, ceiling included, and the untouched `oversized` leaf sitting
    beside it inside that same key trips the same `TextTooLong` a plain
    write would raise. `app/phi_sweep.py` therefore leaves such a key out of
    this run's write entirely -- flagged, not cleared, exactly like a
    too-long *top-level* string field -- rather than reaching for a write
    that bypasses the guard. The match is left for a person to read
    directly, or for a future run once the oversized sibling itself is
    gone. `_clear_matches` itself is proven, above, to never call
    `phi.detect` on the oversized leaf; this test covers its caller's
    response to that."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long = "y" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": {"oversized": too_long, "detail": SYNTHETIC_MRN}, "reason": ""},
        changes_summary="", status="Rejected",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload["notes"]["oversized"] == too_long  # untouched, unscanned
    assert cr.payload["notes"]["detail"] == SYNTHETIC_MRN  # left alone this run -- the whole key was skipped
    assert result.cleared["change_requests.payload.notes"] == 0
    assert result.flagged["change_requests.payload.notes"] == 1
    assert _sweep_events(db_session) == []  # nothing was written, so nothing was recorded


def test_an_oversized_payload_leaf_beside_a_real_match_in_the_same_key_predicts_the_same_in_a_dry_run(
    db_session, seeded,
):
    """Dry run has to predict what `--apply` will actually do: a dry run
    over the same mixed row reports the key as flagged, not cleared -- the
    same outcome a real run now has (see the test above) -- and nothing is
    actually written either way."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long = "y" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": {"oversized": too_long, "detail": SYNTHETIC_MRN}, "reason": ""},
        changes_summary="", status="Rejected",
    )
    db_session.commit()  # survive the dry run's own rollback, so refresh() below can read it back

    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=True)

    db_session.refresh(cr)
    assert cr.payload["notes"]["oversized"] == too_long
    assert cr.payload["notes"]["detail"] == SYNTHETIC_MRN  # dry run writes nothing regardless
    assert result.cleared["change_requests.payload.notes"] == 0
    assert result.flagged["change_requests.payload.notes"] == 1
    assert _sweep_events(db_session) == []  # dry run queues no event either


def test_an_oversized_leaf_in_one_payload_key_still_clears_a_match_in_the_other(db_session, seeded):
    """The sweep writes the whole `payload` column (`flag_modified` marks the
    column, not the key), yet an over-ceiling leaf sitting only in `reason`
    must not stop a genuine match sitting only in `notes` from clearing, and
    `reason`'s over-ceiling leaf must survive the same write byte for byte."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long = "w" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": SYNTHETIC_MRN, "reason": {"oversized": too_long}},
        changes_summary="", status="Rejected",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload["notes"] == ""  # genuine match, cleared this run
    assert cr.payload["reason"]["oversized"] == too_long  # untouched, byte for byte
    assert result.cleared["change_requests.payload.notes"] == 1
    assert result.cleared["change_requests.payload.reason"] == 0
    assert result.flagged["change_requests.payload.reason"] == 1
    events = _sweep_events(db_session)
    assert len(events) == 1
    assert events[0].details["field"] == "payload.notes"


def test_a_short_notes_match_beside_an_over_ceiling_reason_is_cleared(
    db_session, seeded,
):
    """A short, plain-string match in `payload.notes`, and a plain-string
    `payload.reason` past the ceiling, on the same row. A rejected (not
    pending) request, so `notes` is
    blanked rather than dropped -- see
    `test_pending_payload_notes_removes_the_key_rather_than_blanking_it` for
    why a Pending row's plain-string `notes` match is *deleted*, not
    blanked, regardless of any oversized sibling: approval copies
    `payload.notes` onto the office's real notes, and `stored["notes"]`
    would have to name a value that never overwrites them with `""`, not
    match this test's `payload.notes == ""`."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long = "w" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": SYNTHETIC_MRN, "reason": too_long},
        changes_summary="", status="Rejected",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=False)

    db_session.refresh(cr)
    assert SYNTHETIC_MRN not in str(cr.payload["notes"])
    assert cr.payload["notes"] == ""
    assert len(cr.payload["reason"]) == phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1
    assert cr.payload["reason"] == too_long
    assert result.cleared["change_requests.payload.notes"] == 1
    assert result.flagged["change_requests.payload.reason"] == 1


def test_the_sweep_never_calls_bulk_update_mappings(db_session, seeded, monkeypatch):
    """The sweep writes through the ORM only: it clears the match with a
    normal ORM write, `notes` is cleared, and `reason` is unchanged and
    still flagged.

    The before-flush guard in `app/phi_guard.py` judges only the
    `PAYLOAD_TEXT_KEYS` values that actually changed on a dirty `payload`
    column, not the whole column -- so an unchanged over-ceiling sibling
    needs no write that routes around the guard at all. This proves the
    sweep never reaches for such a write on that shape:
    `bulk_update_mappings` is monkeypatched to fail the test outright if the
    sweep ever calls it."""
    def _forbidden(*args, **kwargs):
        raise AssertionError("the sweep must not use bulk_update_mappings: it writes through the ORM only")

    monkeypatch.setattr(type(db_session), "bulk_update_mappings", _forbidden)

    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long = "w" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": SYNTHETIC_MRN, "reason": too_long},
        changes_summary="", status="Rejected",
    )

    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=False)

    db_session.refresh(cr)
    assert cr.payload["notes"] == ""  # genuine match, cleared this run
    assert cr.payload["reason"] == too_long  # unchanged, byte for byte, still flagged
    assert result.cleared["change_requests.payload.notes"] == 1
    assert result.flagged["change_requests.payload.reason"] == 1


def test_write_payload_beside_an_oversized_key_helper_is_removed():
    """The guard-bypassing helper is gone, not merely unused -- a plain ORM
    write (`cr.payload = payload; flag_modified(cr, 'payload')`) covers the
    oversized-sibling case unaided, because the flush guard judges only the
    changed keys rather than the whole column."""
    assert not hasattr(phi_sweep, "_write_payload_beside_an_oversized_key")


def test_an_oversized_dict_key_inside_a_payload_leaf_is_flagged_not_dropped(db_session, seeded, monkeypatch):
    """A dict *key* over the ceiling, alone (no other match in the same
    payload this run, so nothing is written back and the ORM flush guard
    never re-validates the row -- unlike the mixed test above, the spy here
    is exact)."""
    office = _office(seeded)
    staff = seeded["users"]["staff"]
    too_long_key = "z" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"notes": [{too_long_key: "value"}], "reason": ""},
        changes_summary="", status="Rejected",
    )
    calls = _guard_detect_calls(monkeypatch)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)

    db_session.refresh(cr)
    assert cr.payload["notes"] == [{too_long_key: "value"}]  # entry kept whole, not dropped
    assert result.flagged["change_requests.payload.notes"] == 1
    assert not any(len(c) > phi_sweep.phi.MAX_INPUT_CODEPOINTS for c in calls)


def test_print_summary_reports_flagged_counts_and_no_text(db_session, seeded, capsys):
    office = _office(seeded)
    too_long = "x" * (phi_sweep.phi.MAX_INPUT_CODEPOINTS + 1)
    _set_office_notes(db_session, office.id, too_long)

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)
    phi_sweep.print_summary(result)

    out = capsys.readouterr().out
    assert re.search(r"offices\.notes scanned=\d+ cleared=0 flagged=1", out)
    assert "total cleared=0 flagged=1" in out
    assert too_long not in out
