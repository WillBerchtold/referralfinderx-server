"""A steward approves a closure dated after today (Eastern): the approval stores one `office_scheduled_closures` row
and leaves the office open; every office read carries `closing_on`; the hourly pass (`app/scheduled_closures.py`)
closes it on its day through the approval's own closing write, signed by the engine, exactly once; a day more than a
year ahead is refused in plain words; filter counts do not move until the day; a past or empty day behaves exactly
as before. Synthetic data only; SQLite (the suite's `db_session`, foreign keys on).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app import scheduled_closures as sc
from app.engine_user import engine_user_id
from app.main import app
from app.models import (
    ChangeRequest,
    Notification,
    Office,
    OfficeClosure,
    OfficeScheduledClosure,
    Organization,
    UsageEvent,
    User,
)
from app.system_name import SYSTEM_NAME

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
EASTERN = sc.EASTERN


def _today() -> date:
    return sc.today_eastern()


def _submit(client, office_id, closed_on=None, **extra):
    payload = {"reason": "Practice moving out of state", **extra}
    if closed_on is not None:
        payload["closed_on"] = closed_on if isinstance(closed_on, str) else closed_on.isoformat()
    return client.post("/change-requests", json={
        "change_type": "close_office", "office_id": office_id, "payload": payload,
        "changes_summary": "Close office"}, headers=STAFF)


def _approve(client, request_id):
    return client.post(f"/change-requests/{request_id}/approve", json={}, headers=STEWARD)


def _schedule(client, office_id, days=1, **extra):
    day = _today() + timedelta(days=days)
    created = _submit(client, office_id, day, **extra)
    assert created.status_code == 201, created.text
    approved = _approve(client, created.json()["id"])
    assert approved.status_code == 200, approved.text
    return day, created.json()["id"]


def _pass(db_session, day):
    db_session.expire_all()
    counts = sc.apply_due(db_session, day)
    db_session.expire_all()
    return counts


# --- one Eastern "today" ---------------------------------------------------------------------------

def test_today_is_the_eastern_day_at_the_midnight_edge():
    # 15 Nov 2026 is EST (UTC-5): 23:59 Eastern on the 14th is 04:59 UTC on the 15th.
    assert sc.today_eastern(datetime(2026, 11, 15, 4, 59, tzinfo=timezone.utc)) == date(2026, 11, 14)
    assert sc.today_eastern(datetime(2026, 11, 15, 5, 0, tzinfo=timezone.utc)) == date(2026, 11, 15)
    # Summer (EDT, UTC-4) too.
    assert sc.today_eastern(datetime(2026, 7, 2, 3, 59, tzinfo=timezone.utc)) == date(2026, 7, 1)
    assert sc.today_eastern(datetime(2026, 7, 2, 4, 0, tzinfo=timezone.utc)) == date(2026, 7, 2)


def test_the_validator_uses_the_eastern_day(client, seeded, monkeypatch):
    """23:59 Eastern on the 14th: the 15th is a future day (scheduled), the 14th is today (closes now)."""
    office = seeded["offices"]["cardio_pdvc"]
    monkeypatch.setattr(sc, "today_eastern", lambda now=None: date(2026, 11, 14))
    assert _submit(client, office.id, "2027-11-14").status_code == 201  # 365 days ahead
    other = seeded["offices"]["cardio_cranston"]
    refused = _submit(client, other.id, "2027-11-15")                  # 366 days ahead
    assert refused.status_code == 400 and refused.json()["detail"] == sc.TOO_FAR


# --- the window ------------------------------------------------------------------------------------

def test_a_day_366_days_ahead_is_refused_in_plain_words_and_365_is_accepted(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    refused = _submit(client, office.id, _today() + timedelta(days=366))
    assert refused.status_code == 400
    assert refused.json()["detail"] == "Pick a closing day within a year from today"
    assert db_session.query(ChangeRequest).count() == 0
    accepted = _submit(client, office.id, _today() + timedelta(days=365))
    assert accepted.status_code == 201, accepted.text


def test_a_past_or_empty_day_closes_at_once_exactly_as_before(client, seeded, db_session):
    past, empty = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    for office, day in ((past, _today() - timedelta(days=3)), (empty, None)):
        created = _submit(client, office.id, day)
        assert _approve(client, created.json()["id"]).status_code == 200
    db_session.expire_all()
    assert db_session.get(Office, past.id).is_closed and db_session.get(Office, empty.id).is_closed
    assert db_session.get(OfficeClosure, past.id).closed_on == _today() - timedelta(days=3)
    assert db_session.get(OfficeClosure, empty.id).closed_on == _today()
    assert db_session.query(OfficeScheduledClosure).count() == 0
    events = db_session.query(UsageEvent).filter_by(event_type="change_request.approved").all()
    assert len(events) == 2 and all("scheduled" not in e.details for e in events)


def test_a_closure_with_no_day_takes_the_eastern_day_late_evening_utc(client, seeded, db_session, monkeypatch):
    """02:30 UTC on 15 Nov 2026 is 21:30 on 14 Nov Eastern: an empty day closes on the 14th, not the server's
    15th, and a closure dated the 15th is a closing day ahead (scheduled), not a close now."""
    clock = datetime(2026, 11, 15, 2, 30, tzinfo=timezone.utc)
    real = sc.today_eastern
    monkeypatch.setattr(sc, "today_eastern", lambda now=None: real(now or clock))
    assert clock.date() == date(2026, 11, 15)
    empty, ahead = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    assert _approve(client, _submit(client, empty.id).json()["id"]).status_code == 200
    assert _approve(client, _submit(client, ahead.id, "2026-11-15").json()["id"]).status_code == 200
    db_session.expire_all()
    assert db_session.get(OfficeClosure, empty.id).closed_on == date(2026, 11, 14)
    assert db_session.get(Office, ahead.id).is_closed is False
    assert db_session.get(OfficeScheduledClosure, ahead.id).effective_on == date(2026, 11, 15)


def test_today_eastern_closes_at_once(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    created = _submit(client, office.id, _today())
    assert _approve(client, created.json()["id"]).status_code == 200
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True
    assert db_session.query(OfficeScheduledClosure).count() == 0


# --- approving a later day -------------------------------------------------------------------------

def test_approving_a_later_day_stores_a_row_and_leaves_the_office_open(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    touched_before = dict(office.touched_fields or {})
    day, request_id = _schedule(client, office.id, days=1)
    db_session.expire_all()
    fresh = db_session.get(Office, office.id)
    assert fresh.is_closed is False
    assert dict(fresh.touched_fields or {}) == touched_before, "nothing on the office changes today"
    assert db_session.query(OfficeClosure).count() == 0
    row = db_session.get(OfficeScheduledClosure, office.id)
    steward = seeded["users"]["steward"]
    assert (row.org_id, row.effective_on, row.change_request_id, row.approved_by_id) == (
        seeded["org"].id, day, request_id, steward.id)
    assert row.approved_at is not None
    assert db_session.get(ChangeRequest, request_id).status == "Approved"
    audit_row = db_session.query(UsageEvent).filter_by(event_type="change_request.approved").one()
    assert audit_row.details["scheduled"] is True and audit_row.details["closing_on"] == day.isoformat()
    assert audit_row.details["request_id"] == request_id and audit_row.user_id == steward.id
    staff = seeded["users"]["staff"]
    assert db_session.query(Notification).filter_by(user_id=staff.id).count() == 1, "the submitter is told"


def test_filter_counts_and_results_do_not_move_until_the_day(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    counts_before = client.get("/directory/filter-counts", headers=STAFF).json()
    listed_before = client.get("/offices", headers=STAFF)
    day, _ = _schedule(client, office.id, days=2)
    assert client.get("/directory/filter-counts", headers=STAFF).json() == counts_before
    listed = client.get("/offices", headers=STAFF)
    assert listed.headers["X-Total-Count"] == listed_before.headers["X-Total-Count"]
    assert office.id in {o["id"] for o in listed.json()}
    assert client.get("/offices/closed", headers=STEWARD).json() == []
    _pass(db_session, day - timedelta(days=1))
    assert client.get("/directory/filter-counts", headers=STAFF).json() == counts_before
    _pass(db_session, day)
    after = client.get("/offices", headers=STAFF)
    assert office.id not in {o["id"] for o in after.json()}
    assert int(after.headers["X-Total-Count"]) == int(listed_before.headers["X-Total-Count"]) - 1


# --- closing_on on every office read ---------------------------------------------------------------

def test_closing_on_on_the_list_the_record_and_the_groups(client, seeded):
    office, other = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    day, _ = _schedule(client, office.id, days=20)
    listed = {o["id"]: o for o in client.get("/offices", headers=STAFF).json()}
    assert listed[office.id]["closing_on"] == day.isoformat()
    assert listed[other.id]["closing_on"] is None
    record = client.get(f"/offices/{office.id}", headers=STAFF).json()
    assert record["closing_on"] == day.isoformat() and record["is_closed"] is False
    assert client.get(f"/offices/{other.id}", headers=STAFF).json()["closing_on"] is None
    groups = client.get("/offices/groups", headers=STAFF).json()
    sites = {s["id"]: s for g in groups for s in g["sites"]}
    assert sites[office.id]["closing_on"] == day.isoformat() and sites[other.id]["closing_on"] is None


def test_the_list_loads_closing_days_without_one_read_per_office(client, seeded, db_session):
    org = seeded["org"]
    extra = [Office(org_id=org.id, provider_name=f"Synthetic Clinic {i}", specialty="Cardiology",
                    location="Waukesha", region="Waukesha County") for i in range(4)]
    db_session.add_all(extra)
    db_session.commit()
    engine = db_session.get_bind()

    def statements():
        seen = []

        def count(conn, cursor, statement, *_a):
            if "office_scheduled_closures" in statement:
                seen.append(statement)
        event.listen(engine, "before_cursor_execute", count)
        try:
            body = client.get("/offices?limit=50", headers=STAFF).json()
        finally:
            event.remove(engine, "before_cursor_execute", count)
        return seen, body

    one, _ = statements()
    for o in extra[:3]:
        _schedule(client, o.id, days=5)
    many, body = statements()
    assert len(one) == len(many) == 1, "one read for the page, whatever the number of closing days"
    assert sum(1 for o in body if o["closing_on"]) == 3


# --- the pass --------------------------------------------------------------------------------------

def test_the_pass_closes_the_office_once_on_its_day(client, seeded, db_session):
    office, successor = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    day, request_id = _schedule(client, office.id, days=3, notes="Records go to Rivenmoor",
                                successor_office_id=successor.id)
    assert _pass(db_session, day - timedelta(days=1)) == {
        "due": 0, "closed": 0, "dropped": 0, "skipped": 0, "failed": 0}
    assert db_session.get(Office, office.id).is_closed is False

    assert _pass(db_session, day)["closed"] == 1
    fresh = db_session.get(Office, office.id)
    assert fresh.is_closed is True and "is_closed" in (fresh.touched_fields or {})
    closure = db_session.get(OfficeClosure, office.id)
    assert closure.closed_on == day
    assert closure.reason == "Practice moving out of state" and closure.notes == "Records go to Rivenmoor"
    assert closure.successor_office_id == successor.id
    assert closure.recorded_by_id == seeded["users"]["steward"].id, "the approver stays who made it official"
    assert db_session.query(OfficeScheduledClosure).count() == 0
    engine_id = engine_user_id(db_session, seeded["org"].id)
    applied = db_session.query(UsageEvent).filter_by(event_type=sc.APPLIED_EVENT).one()
    assert applied.user_id == engine_id
    assert applied.details == {"office_id": office.id, "request_id": request_id, "closed_on": day.isoformat()}

    # Idempotent: a second run, and a later one, change nothing.
    snapshot = (fresh.is_closed, dict(fresh.touched_fields), closure.closed_on, closure.recorded_at)
    assert _pass(db_session, day)["due"] == 0
    assert _pass(db_session, day + timedelta(days=7))["due"] == 0
    fresh = db_session.get(Office, office.id)
    assert (fresh.is_closed, dict(fresh.touched_fields), db_session.get(OfficeClosure, office.id).closed_on,
            db_session.get(OfficeClosure, office.id).recorded_at) == snapshot
    assert db_session.query(UsageEvent).filter_by(event_type=sc.APPLIED_EVENT).count() == 1


def test_the_pass_at_the_midnight_edge(client, seeded, db_session):
    """23:59 Eastern on the day before: nothing. 00:00 Eastern on the day: closed."""
    office = seeded["offices"]["cardio_pdvc"]
    day, _ = _schedule(client, office.id, days=2)
    eve = datetime(day.year, day.month, day.day, tzinfo=EASTERN) - timedelta(minutes=1)
    db_session.expire_all()
    assert sc.apply_due(db_session, now=eve.astimezone(timezone.utc))["due"] == 0
    midnight = datetime(day.year, day.month, day.day, tzinfo=EASTERN)
    db_session.expire_all()
    assert sc.apply_due(db_session, now=midnight.astimezone(timezone.utc))["closed"] == 1
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True


def test_a_successor_that_no_longer_resolves_becomes_null(client, seeded, db_session):
    office, successor = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    day, _ = _schedule(client, office.id, days=1, successor_office_id=successor.id)
    other = Organization(name="Synthetic Other Clinic", slug="synthetic-other-clinic")
    db_session.add(other)
    db_session.flush()
    db_session.get(Office, successor.id).org_id = other.id  # no longer an office of this clinic
    db_session.commit()
    assert _pass(db_session, day)["closed"] == 1
    assert db_session.get(OfficeClosure, office.id).successor_office_id is None


def test_an_office_closed_or_moved_since_is_dropped_not_rewritten(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    day, _ = _schedule(client, office.id, days=1)
    fresh = db_session.get(Office, office.id)
    fresh.is_closed = True
    db_session.add(OfficeClosure(office_id=office.id, closed_on=_today(), reason="Closed another way"))
    db_session.commit()
    assert _pass(db_session, day)["dropped"] == 1
    assert db_session.get(OfficeClosure, office.id).reason == "Closed another way"
    assert db_session.query(OfficeScheduledClosure).count() == 0
    assert db_session.query(UsageEvent).filter_by(event_type=sc.APPLIED_EVENT).count() == 0
    assert db_session.query(UsageEvent).filter_by(event_type=sc.DROPPED_EVENT).count() == 1


def test_a_failing_office_keeps_its_row_and_the_others_still_close(client, seeded, db_session, monkeypatch):
    first, second = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    day, _ = _schedule(client, first.id, days=1)
    _schedule(client, second.id, days=1)
    real = sc.apply_closure

    def boom(db, office, **kw):
        if office.id == first.id:
            raise RuntimeError("synthetic failure")
        return real(db, office, **kw)
    monkeypatch.setattr(sc, "apply_closure", boom)
    counts = _pass(db_session, day)
    assert (counts["closed"], counts["failed"]) == (1, 1)
    assert db_session.get(Office, first.id).is_closed is False
    assert db_session.get(OfficeScheduledClosure, first.id) is not None
    assert db_session.get(Office, second.id).is_closed is True


def test_nothing_reaches_the_master_and_a_held_clinic_keeps_its_hold(client, seeded, db_session):
    """No master row, no hint. The seeded clinic has specialty links off."""
    org = db_session.get(Organization, seeded["org"].id)
    held = (org.specialty_links, org.kind, org.typed_tags)
    assert held[0] is False
    core = Organization(name="Synthetic master", slug="synthetic-master", kind="core")
    db_session.add(core)
    db_session.flush()
    db_session.add(Office(org_id=core.id, provider_name="Synthetic Master Office", specialty="Cardiology"))
    db_session.commit()
    master_rows = db_session.execute(text("SELECT count(*) FROM offices WHERE org_id = :o"), {"o": core.id}).scalar()

    office = seeded["offices"]["cardio_pdvc"]
    day, _ = _schedule(client, office.id, days=1)
    assert _pass(db_session, day)["closed"] == 1
    org = db_session.get(Organization, seeded["org"].id)
    assert (org.specialty_links, org.kind, org.typed_tags) == held
    assert db_session.execute(text("SELECT count(*) FROM offices WHERE org_id = :o"),
                              {"o": core.id}).scalar() == master_rows
    assert db_session.query(User).filter_by(org_id=core.id).count() == 0, "no engine account in the master"


def test_a_master_row_is_never_closed_by_the_pass(db_session, seeded):
    core = Organization(name="Synthetic master", slug="synthetic-master-2", kind="core")
    db_session.add(core)
    db_session.flush()
    master_office = Office(org_id=core.id, provider_name="Synthetic Master Office", specialty="Cardiology")
    db_session.add(master_office)
    db_session.flush()
    db_session.add(OfficeScheduledClosure(office_id=master_office.id, org_id=core.id, effective_on=date(2026, 1, 1)))
    db_session.commit()
    assert _pass(db_session, _today())["dropped"] == 1
    assert db_session.get(Office, master_office.id).is_closed is False


# --- history ---------------------------------------------------------------------------------------

def test_history_shows_the_closing_day_then_the_system_on_the_day(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    day, request_id = _schedule(client, office.id, days=4)
    before = client.get(f"/offices/{office.id}/history", headers=STEWARD).json()
    assert before["scheduled_closure"]["closing_on"] == day.isoformat()
    assert before["scheduled_closure"]["approved_by"] == "steward"
    assert before["scheduled_closure"]["approved_at"]
    event_before = next(e for e in before["events"] if e["id"] == request_id)
    assert event_before["closure"]["takes_effect_on"] == day.isoformat()
    assert event_before["closure"]["applied_by"] is None
    assert before["is_closed"] is False and before["closure"] is None

    _pass(db_session, day)
    after = client.get(f"/offices/{office.id}/history", headers=STEWARD).json()
    assert after["scheduled_closure"] is None and after["is_closed"] is True
    event_after = next(e for e in after["events"] if e["id"] == request_id)
    assert event_after["closure"]["takes_effect_on"] == day.isoformat()
    assert event_after["closure"]["applied_by"] == SYSTEM_NAME == "ReferralFinderX (automatic)"
    assert event_after["decided_by"] == "steward", "the approver line is unchanged"
    assert after["closure"]["closed_on"] == day.isoformat() and after["closure"]["recorded_by"] == "steward"
    page = client.get("/history", headers=STEWARD).json()
    assert next(e for e in page["events"] if e["id"] == request_id)["closure"]["applied_by"] == SYSTEM_NAME


def test_a_close_for_today_carries_no_takes_effect_on(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    created = _submit(client, office.id, _today())
    _approve(client, created.json()["id"])
    history = client.get(f"/offices/{office.id}/history", headers=STEWARD).json()
    closure = history["events"][0]["closure"]
    assert closure["takes_effect_on"] is None and closure["applied_by"] is None
    assert history["scheduled_closure"] is None


# --- the lifespan task -----------------------------------------------------------------------------

@pytest.fixture()
def loop_recorder(monkeypatch):
    seen = {"started": 0, "cancelled": 0}

    async def fake_run_forever(interval_seconds: int = 3600, **_kw):
        seen["started"] += 1
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen["cancelled"] += 1
            raise
    monkeypatch.setattr(sc, "run_forever", fake_run_forever)
    return seen


@pytest.mark.parametrize("value", [None, "1", "", "yes"])
def test_the_pass_starts_with_the_app_unless_switched_off(monkeypatch, loop_recorder, value):
    if value is None:
        monkeypatch.delenv("SCHEDULED_CLOSURES", raising=False)
    else:
        monkeypatch.setenv("SCHEDULED_CLOSURES", value)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        assert loop_recorder["started"] == 1
    assert loop_recorder["cancelled"] == 1


def test_scheduled_closures_0_keeps_it_off(monkeypatch, loop_recorder):
    monkeypatch.setenv("SCHEDULED_CLOSURES", "0")
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
    assert loop_recorder == {"started": 0, "cancelled": 0}


def test_each_pass_logs_one_line_of_counts_only(caplog):
    caplog.set_level(logging.INFO, logger="app.scheduled_closures")
    sc.log_counts({"due": 2, "closed": 1, "dropped": 0, "skipped": 1, "failed": 0})
    assert [r.getMessage() for r in caplog.records if r.name == "app.scheduled_closures"] == [
        "scheduled closures: due=2 closed=1 dropped=0 skipped=1 failed=0"]


def test_run_forever_runs_a_pass_and_survives_a_failure(monkeypatch, caplog):
    calls = []

    def fake_run_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("synthetic")
        return {"due": 0, "closed": 0, "dropped": 0, "skipped": 0, "failed": 0}
    monkeypatch.setattr(sc, "run_once", fake_run_once)
    caplog.set_level(logging.INFO, logger="app.scheduled_closures")

    async def go():
        task = asyncio.create_task(sc.run_forever(1, initial_delay_seconds=0))
        while len(calls) < 2:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    messages = [r.getMessage() for r in caplog.records if r.name == "app.scheduled_closures"]
    assert "scheduled closures: a pass failed (RuntimeError)" in messages
    assert any(m.startswith("scheduled closures: due=0") for m in messages)


# --- the table ---------------------------------------------------------------------------------------------------


def test_the_table_is_text_free():
    from sqlalchemy import String, Text
    columns = OfficeScheduledClosure.__table__.columns
    assert set(columns.keys()) == {"office_id", "org_id", "effective_on", "change_request_id", "approved_by_id",
                                   "approved_at"}
    # The only string columns are ids.
    assert {c.name for c in columns if isinstance(c.type, (String, Text))} == {
        "org_id", "change_request_id", "approved_by_id"}
