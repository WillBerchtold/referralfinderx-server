"""Cancelling a scheduled closure, and its edges.

A steward cancels a closing day (DELETE /offices/{office_id}/scheduled-closure); a second closure on a scheduled
office is refused at submit and at approve, and a reopen of one is refused as before (it is not closed); the
office's delete and move paths carry the schedule (the row follows the office). Synthetic data only; SQLite.
"""
from __future__ import annotations

from datetime import date, timedelta

from app import scheduled_closures as sc
from app.models import (
    ChangeRequest,
    DirectoryGroup,
    Office,
    OfficeClosure,
    OfficeScheduledClosure,
    Organization,
    Role,
    UsageEvent,
    User,
)

from .conftest import auth_headers

LITE = auth_headers("lite@example.org")
STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")
ALREADY = "This office already has a closing day. Cancel it first to pick another."


def _submit(client, office_id, change_type="close_office", closed_on=None):
    payload = {"reason": "Practice moving out of state"}
    if closed_on is not None:
        payload["closed_on"] = closed_on.isoformat()
    return client.post("/change-requests", json={"change_type": change_type, "office_id": office_id,
                                                 "payload": payload}, headers=STAFF)


def _schedule(client, office_id, days=10):
    day = sc.today_eastern() + timedelta(days=days)
    created = _submit(client, office_id, closed_on=day)
    assert created.status_code == 201, created.text
    assert client.post(f"/change-requests/{created.json()['id']}/approve", json={},
                       headers=STEWARD).status_code == 200
    return day, created.json()["id"]


def _cancel(client, office_id, headers=STEWARD):
    return client.delete(f"/offices/{office_id}/scheduled-closure", headers=headers)


# --- the cancel route ------------------------------------------------------------------------------

def test_a_steward_cancels_a_closing_day(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    day, request_id = _schedule(client, office.id)
    touched_before = dict(db_session.get(Office, office.id).touched_fields or {})
    resp = _cancel(client, office.id)
    assert resp.status_code == 204 and resp.content == b""
    db_session.expire_all()
    assert db_session.get(OfficeScheduledClosure, office.id) is None
    fresh = db_session.get(Office, office.id)
    assert fresh.is_closed is False and dict(fresh.touched_fields or {}) == touched_before
    assert db_session.get(ChangeRequest, request_id).status == "Approved", "the decision stays on the record"
    event = db_session.query(UsageEvent).filter_by(event_type="scheduled_closure.cancelled").one()
    assert event.user_id == seeded["users"]["steward"].id
    assert event.details == {"office_id": office.id, "request_id": request_id, "closing_on": day.isoformat()}
    assert client.get(f"/offices/{office.id}", headers=STAFF).json()["closing_on"] is None
    assert client.get(f"/offices/{office.id}/history", headers=STEWARD).json()["scheduled_closure"] is None
    # The day comes and nothing happens.
    db_session.expire_all()
    assert sc.apply_due(db_session, day)["due"] == 0
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False


def test_a_master_may_cancel_too(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    _schedule(client, office.id)
    assert _cancel(client, office.id, OWNER).status_code == 204


def test_no_closing_day_is_404(client, seeded):
    resp = _cancel(client, seeded["offices"]["cardio_pdvc"].id)
    assert resp.status_code == 404 and resp.json()["detail"] == "This office has no closing day"


def test_a_non_steward_is_refused_with_403(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _schedule(client, office.id)
    for who in (LITE, STAFF):
        assert _cancel(client, office.id, who).status_code == 403
    db_session.expire_all()
    assert db_session.get(OfficeScheduledClosure, office.id) is not None


def test_another_clinics_office_is_404_and_its_row_stays(client, seeded, db_session):
    other = Organization(name="Synthetic Other Clinic", slug="synthetic-other-clinic-s2")
    db_session.add(other)
    db_session.flush()
    theirs = Office(org_id=other.id, provider_name="Synthetic Other Office", specialty="Cardiology")
    db_session.add(theirs)
    db_session.flush()
    db_session.add(OfficeScheduledClosure(office_id=theirs.id, org_id=other.id,
                                          effective_on=sc.today_eastern() + timedelta(days=5)))
    db_session.commit()
    resp = _cancel(client, theirs.id)
    assert resp.status_code == 404 and resp.json()["detail"] == "Office not found"
    db_session.expire_all()
    assert db_session.get(OfficeScheduledClosure, theirs.id) is not None


# --- refusals before anything is written ----------------------------------------------------------

def test_a_second_closure_is_refused_at_submit(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _schedule(client, office.id)
    before = db_session.query(ChangeRequest).count()
    for day in (None, sc.today_eastern(), sc.today_eastern() + timedelta(days=30)):
        resp = _submit(client, office.id, closed_on=day)
        assert resp.status_code == 409 and resp.json()["detail"] == ALREADY
    assert db_session.query(ChangeRequest).count() == before


def test_a_second_closure_is_refused_at_approve_and_left_pending(client, seeded, db_session):
    """A request filed before the closing day was set (here: the row is set behind its back)."""
    office = seeded["offices"]["cardio_pdvc"]
    created = _submit(client, office.id, closed_on=sc.today_eastern() - timedelta(days=1))
    assert created.status_code == 201
    db_session.add(OfficeScheduledClosure(office_id=office.id, org_id=seeded["org"].id,
                                          effective_on=sc.today_eastern() + timedelta(days=9)))
    db_session.commit()
    resp = client.post(f"/change-requests/{created.json()['id']}/approve", json={}, headers=STEWARD)
    assert resp.status_code == 409 and resp.json()["detail"] == ALREADY
    db_session.expire_all()
    assert db_session.get(ChangeRequest, created.json()["id"]).status == "Pending"
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).count() == 0
    assert db_session.query(UsageEvent).filter_by(event_type="change_request.approved").count() == 0


def test_after_a_cancel_a_new_closing_day_can_be_picked(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _schedule(client, office.id, days=10)
    assert _cancel(client, office.id).status_code == 204
    day, _ = _schedule(client, office.id, days=40)
    db_session.expire_all()
    assert db_session.get(OfficeScheduledClosure, office.id).effective_on == day


def test_a_reopen_of_a_scheduled_office_is_refused_as_it_is_not_closed(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _schedule(client, office.id)
    resp = _submit(client, office.id, change_type="reopen_office")
    assert resp.status_code == 409 and resp.json()["detail"] == "That office is not closed"
    db_session.expire_all()
    assert db_session.get(OfficeScheduledClosure, office.id) is not None


# --- delete and move paths ------------------------------------------------------------------------

def test_deleting_the_office_drops_its_closing_day(db_session, seeded):
    """No route deletes an office; the scripts that delete one remove children first and meet ON DELETE CASCADE. The suite's SQLite runs with foreign keys on."""
    from sqlalchemy import text

    office = Office(org_id=seeded["org"].id, provider_name="Synthetic Closing Office", specialty="Cardiology")
    db_session.add(office)
    db_session.flush()
    db_session.add(OfficeScheduledClosure(office_id=office.id, org_id=seeded["org"].id,
                                          effective_on=sc.today_eastern() + timedelta(days=5)))
    db_session.commit()
    db_session.execute(text("DELETE FROM offices WHERE id = :o"), {"o": office.id})
    db_session.commit()
    assert db_session.query(OfficeScheduledClosure).count() == 0


def test_a_move_within_the_clinic_keeps_the_closing_day_and_it_still_applies(client, seeded, db_session):
    """Linking a clinic office to its master office, and any group move keep the office's id
    and clinic: the row, keyed by the office, follows it, and the pass closes it on the day."""
    office = seeded["offices"]["cardio_pdvc"]
    day, _ = _schedule(client, office.id)
    group = DirectoryGroup(org_id=seeded["org"].id, name="Synthetic Health System")
    db_session.add(group)
    db_session.flush()
    db_session.get(Office, office.id).group_id = group.id
    db_session.commit()
    assert client.get(f"/offices/{office.id}", headers=STAFF).json()["closing_on"] == day.isoformat()
    db_session.expire_all()
    assert sc.apply_due(db_session, day)["closed"] == 1
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True


def test_an_approver_deleted_since_leaves_the_closing_day(client, seeded, db_session):
    """approved_by_id is ON DELETE SET NULL: the closing day stands, recorded by nobody."""
    office = seeded["offices"]["cardio_pdvc"]
    approver = User(org_id=seeded["org"].id, username="steward-two", email="steward2@example.org",
                    auth_email="steward2@example.org", role=Role.steward)
    db_session.add(approver)
    db_session.commit()
    created = _submit(client, office.id, closed_on=sc.today_eastern() + timedelta(days=3))
    assert client.post(f"/change-requests/{created.json()['id']}/approve", json={},
                       headers=auth_headers("steward2@example.org")).status_code == 200
    from sqlalchemy import text
    db_session.execute(text("UPDATE change_requests SET processed_by = NULL WHERE processed_by = :u"),
                       {"u": approver.id})
    db_session.execute(text("DELETE FROM usage_events WHERE user_id = :u"), {"u": approver.id})
    db_session.execute(text("DELETE FROM users WHERE id = :u"), {"u": approver.id})
    db_session.commit()
    db_session.expire_all()
    row = db_session.get(OfficeScheduledClosure, office.id)
    assert row is not None and row.approved_by_id is None
    assert db_session.get(Office, office.id).is_closed is False
    assert row.effective_on == date.fromisoformat(created.json()["payload"]["closed_on"])


# --- an ended closing day, the midnight timing, the error line ----------------------

def _close_event(client, office_id, request_id):
    history = client.get(f"/offices/{office_id}/history", headers=STEWARD).json()
    page = client.get("/history", headers=STEWARD).json()
    return (next(e for e in history["events"] if e["id"] == request_id)["closure"],
            next(e for e in page["events"] if e["id"] == request_id)["closure"])


def test_a_cancelled_closing_day_reads_cancelled_in_history(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    day, request_id = _schedule(client, office.id)
    for closure in _close_event(client, office.id, request_id):
        assert closure["schedule_ended"] is None and closure["takes_effect_on"] == day.isoformat()
    assert _cancel(client, office.id).status_code == 204
    event = db_session.query(UsageEvent).filter_by(event_type="scheduled_closure.cancelled").one()
    assert event.details["request_id"] == request_id
    for closure in _close_event(client, office.id, request_id):
        assert closure["schedule_ended"] == "cancelled"
        assert closure["takes_effect_on"] == day.isoformat() and closure["applied_by"] is None


def test_a_dropped_closing_day_reads_dropped_in_history(client, seeded, db_session):
    from app.engine_user import engine_user_id

    office = seeded["offices"]["cardio_pdvc"]
    day, request_id = _schedule(client, office.id)
    db_session.get(Office, office.id).is_closed = True  # closed another way before the day
    db_session.commit()
    db_session.expire_all()
    assert sc.apply_due(db_session, day)["dropped"] == 1
    db_session.expire_all()
    event = db_session.query(UsageEvent).filter_by(event_type="scheduled_closure.dropped").one()
    assert event.user_id == engine_user_id(db_session, seeded["org"].id)
    assert event.details == {"office_id": office.id, "request_id": request_id, "closing_on": day.isoformat()}
    for closure in _close_event(client, office.id, request_id):
        assert closure["schedule_ended"] == "dropped"
        assert closure["takes_effect_on"] == day.isoformat() and closure["applied_by"] is None


def test_the_history_reads_only_the_pages_own_end_rows(client, seeded, db_session):
    """Another request's end rows (here, many applied rows naming other ids) are never read for this page."""
    from sqlalchemy import event as sa_event

    office = seeded["offices"]["cardio_pdvc"]
    _day, request_id = _schedule(client, office.id)
    for i in range(30):
        db_session.add(UsageEvent(org_id=seeded["org"].id, user_id=None, event_type="scheduled_closure.applied",
                                  details={"office_id": 999, "request_id": f"other-{i}", "closed_on": "2026-01-01"}))
    db_session.commit()
    from app.routers.history import _schedule_ends
    page = [db_session.get(ChangeRequest, request_id)]
    engine = db_session.get_bind()
    seen = []

    def grab(conn, cursor, statement, params, *_a):
        if "usage_events" in statement:
            seen.append((statement, params))
    sa_event.listen(engine, "before_cursor_execute", grab)
    try:
        assert _schedule_ends(db_session, seeded["org"].id, page) == {}
    finally:
        sa_event.remove(engine, "before_cursor_execute", grab)
    assert len(seen) == 1 and request_id in str(seen[0][1]), "filtered by the page's request ids in SQL"


def test_the_loop_sleeps_to_the_next_eastern_midnight_or_an_hour():
    from datetime import datetime, timezone

    east = sc.EASTERN
    # 23:59:30 Eastern: 30 s to midnight, plus 5.
    assert sc.seconds_until_next_run(datetime(2026, 11, 14, 23, 59, 30, tzinfo=east)) == 35.0
    # Noon: the hour.
    assert sc.seconds_until_next_run(datetime(2026, 11, 14, 12, 0, tzinfo=east)) == 3600.0
    # Across the change back to standard time (Sun 1 Nov 2026, 02:00 EDT -> 01:00 EST): Saturday 23:30 EDT is
    # 03:30 UTC; Sunday midnight is still EDT, 04:00 UTC.
    assert sc.seconds_until_next_run(datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc)) == 1805.0
    # Sunday 23:30 EST is 04:30 UTC on the 2nd; Monday midnight EST is 05:00 UTC (a fixed UTC-4 would say 04:00).
    assert sc.seconds_until_next_run(datetime(2026, 11, 2, 4, 30, tzinfo=timezone.utc)) == 1805.0
    # 00:30 EDT on the change day itself: the next midnight is 24.5 wall hours but 25.5 real ones away; the hour.
    assert sc.seconds_until_next_run(datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)) == 3600.0
    # The spring change too (Sun 8 Mar 2026): 23:59:30 EST on the 7th.
    assert sc.seconds_until_next_run(datetime(2026, 3, 7, 23, 59, 30, tzinfo=east)) == 35.0


def test_the_loop_uses_the_midnight_sleep(monkeypatch):
    import asyncio

    slept = []
    monkeypatch.setattr(sc, "run_once", lambda: {"due": 0, "closed": 0, "dropped": 0, "skipped": 0, "failed": 0})
    monkeypatch.setattr(sc, "seconds_until_next_run", lambda now=None, interval_seconds=3600: 42.0)

    async def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 3:
            raise asyncio.CancelledError

    async def go():
        monkeypatch.setattr(sc.asyncio, "sleep", fake_sleep)
        try:
            await sc.run_forever(3600, initial_delay_seconds=7)
        except asyncio.CancelledError:
            pass
    asyncio.run(go())
    assert slept == [7, 42.0, 42.0]


def test_a_failing_office_is_logged_at_error_with_counts_and_type_only(client, seeded, db_session, monkeypatch,
                                                                        caplog):
    import logging

    office = seeded["offices"]["cardio_pdvc"]
    day, _ = _schedule(client, office.id)

    def boom(*_a, **_k):
        raise RuntimeError("Practice moving out of state at 262-555-0100")
    monkeypatch.setattr(sc, "apply_closure", boom)
    caplog.set_level(logging.INFO, logger="app.scheduled_closures")
    db_session.expire_all()
    assert sc.apply_due(db_session, day)["failed"] == 1
    errors = [r for r in caplog.records if r.name == "app.scheduled_closures" and r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == [
        "scheduled closures: an office was not closed (RuntimeError); due=1 failed=1"]
