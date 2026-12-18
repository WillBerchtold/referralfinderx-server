"""The closure workflow: staff propose, a steward approves, and only then is an
office officially closed.

Closure used to be expressed by editing the provider name -- every closed record
carried a `zz` prefix or a `CLOSED` suffix so it sorted to the bottom. That
corrupted the name, broke search for the real practice, and left no record of
when or why. This replaces it with a reviewed change of state plus a satellite
row holding the detail.
"""
from datetime import date, timedelta

import pytest

from app.models import ChangeRequest, Office, OfficeClosure, Organization, Status
from app.scheduled_closures import today_eastern

from .conftest import auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"
LITE = "lite@example.org"


def _submit_close(client, office_id, who=STAFF, **payload):
    body = {"change_type": "close_office", "office_id": office_id,
            "payload": {"reason": "Practice retired", **payload},
            "changes_summary": "Close office"}
    return client.post("/change-requests", json=body, headers=auth_headers(who))


# --- who may do what --------------------------------------------------------

def test_staff_may_propose_a_closure(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    r = _submit_close(client, office.id)
    assert r.status_code == 201
    assert r.json()["status"] == "Pending"
    assert r.json()["change_type"] == "close_office"


def test_lite_may_not_propose_a_closure(client, seeded):
    r = _submit_close(client, seeded["offices"]["cardio_pdvc"].id, who=LITE)
    assert r.status_code == 403


def test_proposing_does_not_close_the_office(client, seeded, db_session):
    """The whole point: nothing changes until a steward approves."""
    office = seeded["offices"]["cardio_pdvc"]
    _submit_close(client, office.id)
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).count() == 0


def test_staff_may_not_approve_their_own_closure(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id).json()
    r = client.post(f"/change-requests/{cr['id']}/approve", json={},
                    headers=auth_headers(STAFF))
    assert r.status_code == 403


# --- approval ---------------------------------------------------------------

def test_steward_approval_closes_the_office_and_records_why(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    when = (date.today() - timedelta(days=3)).isoformat()
    cr = _submit_close(client, office.id, closed_on=when,
                       reason="Merged into Rivenmoor", notes="Records transferred").json()

    r = client.post(f"/change-requests/{cr['id']}/approve", json={},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 200
    assert r.json()["status"] == "Approved"

    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True

    closure = db_session.query(OfficeClosure).filter_by(office_id=office.id).one()
    assert closure.reason == "Merged into Rivenmoor"
    assert closure.notes == "Records transferred"
    assert closure.closed_on == date.fromisoformat(when)
    # The steward who made it official, not the person who proposed it.
    assert closure.recorded_by_id == seeded["users"]["steward"].id


def test_rejection_leaves_the_office_open(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id).json()
    assert client.post(f"/change-requests/{cr['id']}/reject", headers=auth_headers(STEWARD)).status_code == 200
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).count() == 0


def test_closed_on_defaults_to_today_when_not_given(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id).json()
    client.post(f"/change-requests/{cr['id']}/approve", json={}, headers=auth_headers(STEWARD))
    closure = db_session.query(OfficeClosure).filter_by(office_id=office.id).one()
    # "Today" for closures is the Eastern day, not the server's clock.
    from app.scheduled_closures import today_eastern
    assert closure.closed_on == today_eastern()


# --- guards -----------------------------------------------------------------

def test_a_reason_is_required(client, seeded):
    r = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"reason": "   "}}, headers=auth_headers(STAFF))
    assert r.status_code == 400
    assert "reason" in r.json()["detail"].lower()


# A later day is a scheduled closure (approved now, in effect on that day), up
# to one year ahead; only a day further than that is refused. tests/test_scheduled_closure.py covers the rest.
def test_a_closure_cannot_be_dated_more_than_a_year_ahead(client, seeded):
    future = (date.today() + timedelta(days=400)).isoformat()
    r = _submit_close(client, seeded["offices"]["cardio_pdvc"].id, closed_on=future)
    assert r.status_code == 400
    assert r.json()["detail"] == "Pick a closing day within a year from today"


@pytest.mark.parametrize("bad_closed_on", [5, ["2026-01-01"], {"a": 1}])
def test_a_non_string_closed_on_is_a_clean_400_not_a_500(client, seeded, bad_closed_on):
    """`_validate_closure_payload` must not call `.strip()` on `closed_on`
    unconditionally: a list or a dict there would raise an uncaught
    `AttributeError`, a 500, reachable with a bare JSON
    `POST /change-requests`."""
    r = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"reason": "Practice retired", "closed_on": bad_closed_on}},
        headers=auth_headers(STAFF))
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("bad_closed_on", [5, ["2026-01-01"], {"a": 1}])
def test_a_remap_with_a_non_string_closed_on_is_a_clean_400_not_a_500(client, seeded, bad_closed_on):
    """A remap on a close_office request must not run
    `_validate_payload_statuses` (which reads `closed_on`/`reason` as
    insurance-plan keys): a non-string correction would crash it with
    `TypeError: unhashable type` instead of the clean 400 submit gives the
    same shape. Approve validates a closure remap with
    `_validate_closure_payload`, the same as submit."""
    created = _submit_close(client, seeded["offices"]["cardio_pdvc"].id, closed_on="2026-01-02")
    assert created.status_code == 201, created.text
    resp = client.post(
        f"/change-requests/{created.json()['id']}/approve",
        json={"remap": {"closed_on": bad_closed_on}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 400, resp.text


def test_a_remap_with_an_unparseable_closed_on_is_a_400_not_a_500(client, seeded):
    """A remap of `{"closed_on": "unknown", "reason": "unknown"}` must not
    pass `_validate_payload_statuses` (both values are valid Status words)
    only to crash `_date.fromisoformat("unknown")` uncaught, at the point
    the closure is written -- a 500. `_validate_closure_payload`'s own
    `fromisoformat` guard runs on the remapped payload before anything is
    written."""
    created = _submit_close(client, seeded["offices"]["cardio_pdvc"].id, closed_on="2026-01-02")
    assert created.status_code == 201, created.text
    resp = client.post(
        f"/change-requests/{created.json()['id']}/approve",
        json={"remap": {"closed_on": "unknown", "reason": "unknown"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 400, resp.text


def test_a_plain_corrected_reason_remap_still_approves(client, seeded, db_session):
    """Control for the two tests above: an ordinary string remap on a
    closure request must keep working -- `_validate_closure_payload` is not
    only reachable from the bad-input tests, it also has to accept a good
    one."""
    created = _submit_close(client, seeded["offices"]["cardio_pdvc"].id, closed_on="2026-01-02")
    assert created.status_code == 201, created.text
    resp = client.post(
        f"/change-requests/{created.json()['id']}/approve",
        json={"remap": {"reason": "Synthetic corrected reason"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 200, resp.text
    closure = db_session.query(OfficeClosure).filter_by(
        office_id=seeded["offices"]["cardio_pdvc"].id).first()
    assert closure.reason == "Synthetic corrected reason"


def test_office_field_names_are_refused_in_a_closure_payload(client, seeded):
    """A closure request is not a back door to editing the record."""
    r = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"reason": "x", "phone": "555-0100"}}, headers=auth_headers(STAFF))
    assert r.status_code == 400


def test_only_one_pending_closure_per_office(client, seeded):
    """Two people noticing the same practice has shut must not queue two
    closures a steward could approve twice."""
    office = seeded["offices"]["cardio_pdvc"]
    assert _submit_close(client, office.id).status_code == 201
    assert _submit_close(client, office.id).status_code == 409


def test_cannot_propose_closing_an_already_closed_office(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    office.is_closed = True
    db_session.commit()
    assert _submit_close(client, office.id).status_code == 409


def test_closure_payload_is_not_read_as_insurance_plans(client, seeded):
    """`reason` and `closed_on` are not plan names.

    Every other change type treats a payload key that is not a static office
    field as an insurance plan, which would report a closure's metadata as new
    plans awaiting creation.
    """
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id, closed_on=today_eastern().isoformat()).json()  # the app's (Eastern) day
    assert cr["new_values"] == []
    queue = client.get("/change-requests?status=all", headers=auth_headers(STEWARD)).json()
    assert all(r["new_values"] == [] for r in queue if r["change_type"] == "close_office")


# --- reopening --------------------------------------------------------------

def test_reopening_also_goes_through_review(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id).json()
    client.post(f"/change-requests/{cr['id']}/approve", json={}, headers=auth_headers(STEWARD))

    reopen = client.post("/change-requests", json={
        "change_type": "reopen_office", "office_id": office.id,
        "payload": {"reason": "Reopened under new ownership"}},
        headers=auth_headers(STAFF))
    assert reopen.status_code == 201
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True, "still closed until approved"

    client.post(f"/change-requests/{reopen.json()['id']}/approve", json={},
                headers=auth_headers(STEWARD))
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    # The closure detail goes with the closure -- an open office reporting a
    # closed-on date is worse than no record at all.
    assert db_session.query(OfficeClosure).filter_by(office_id=office.id).count() == 0


# --- the steward's register -------------------------------------------------

def test_steward_can_review_every_closed_office(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id, reason="Lease ended").json()
    client.post(f"/change-requests/{cr['id']}/approve", json={}, headers=auth_headers(STEWARD))

    r = client.get("/offices/closed", headers=auth_headers(STEWARD))
    assert r.status_code == 200
    rows = r.json()
    assert [o["id"] for o in rows] == [office.id]
    assert rows[0]["closure"]["reason"] == "Lease ended"
    assert rows[0]["closure"]["recorded_by"] is not None


def test_the_closed_register_is_steward_only(client, seeded):
    for who in (LITE, STAFF):
        assert client.get("/offices/closed", headers=auth_headers(who)).status_code == 403


def test_an_open_office_reports_no_closure(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    r = client.get(f"/offices/{office.id}", headers=auth_headers(STAFF))
    assert r.json()["closure"] is None


# --- the successor reference ------------------------------------------------
#
# successor_office_id went from the payload straight onto the row without being
# checked against anything, unlike every other office reference in the module.
# A bad value became a foreign-key violation at the moment of approval -- an
# HTTP 500 with the request left in an ambiguous state.

def _approve(client, cr_id):
    return client.post(f"/change-requests/{cr_id}/approve", json={}, headers=auth_headers(STEWARD))


def test_a_real_successor_is_recorded(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    successor = seeded["offices"]["cardio_cranston"]
    cr = _submit_close(client, office.id, successor_office_id=successor.id).json()

    assert _approve(client, cr["id"]).status_code == 200
    db_session.expire_all()
    closure = db_session.query(OfficeClosure).filter_by(office_id=office.id).first()
    assert closure.successor_office_id == successor.id


def test_no_successor_is_recorded_when_none_is_named(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit_close(client, office.id).json()

    assert _approve(client, cr["id"]).status_code == 200
    db_session.expire_all()
    closure = db_session.query(OfficeClosure).filter_by(office_id=office.id).first()
    assert closure.successor_office_id is None


# The successor is checked at submission too, so each bad successor below
# is refused at the door (400) and never stored. The approval guard stays for a Pending row written before that
# check existed; `_legacy_close` writes such a row directly, and its approval must still refuse with a 400.

def _legacy_close(db_session, seeded, office, **payload):
    row = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                        change_type="close_office", office_id=office.id, status="Pending",
                        payload={"reason": "Practice retired", **payload}, changes_summary="Close office")
    db_session.add(row)
    db_session.commit()
    return row.id


def _refused_at_submit_and_at_approval(client, seeded, db_session, office, successor):
    submitted = _submit_close(client, office.id, successor_office_id=successor)
    assert submitted.status_code == 400, submitted.text
    assert _approve(client, _legacy_close(db_session, seeded, office, successor_office_id=successor)).status_code \
        == 400


def test_an_unknown_successor_is_refused_not_a_server_error(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _refused_at_submit_and_at_approval(client, seeded, db_session, office, 999_999)


def test_a_non_numeric_successor_is_refused(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _refused_at_submit_and_at_approval(client, seeded, db_session, office, "not-an-id")


def test_an_office_cannot_succeed_itself(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _refused_at_submit_and_at_approval(client, seeded, db_session, office, office.id)


def test_another_orgs_office_cannot_be_named_as_successor(client, seeded, db_session):
    other_org = Organization(name="Other Org", slug="other-org-successor")
    db_session.add(other_org)
    db_session.flush()
    other_office = Office(org_id=other_org.id, provider_name="Other Org Clinic",
                          specialty="Cardiology")
    db_session.add(other_office)
    db_session.commit()

    office = seeded["offices"]["cardio_pdvc"]
    _refused_at_submit_and_at_approval(client, seeded, db_session, office, other_office.id)


def test_a_refused_successor_leaves_the_office_open(client, seeded, db_session):
    """The reason this matters: a 500 mid-approval left the reviewer unsure
    whether the closure had taken effect."""
    office = seeded["offices"]["cardio_pdvc"]
    cr_id = _legacy_close(db_session, seeded, office, successor_office_id=999_999)
    _approve(client, cr_id)

    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.get(ChangeRequest, cr_id).status == "Pending"
