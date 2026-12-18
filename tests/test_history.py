"""Directory history: the permanent, read-only trail of what the data has been
through, readable by Advanced (steward) accounts for the life of the org.

Two things these tests exist to pin down, beyond the obvious CRUD-shaped ones:

- **The required role is `steward`, and it is enforced.** Basic and Lite accounts are
  refused, and an office in another organization is a 404 rather than a 403 --
  the same 404-over-403 rule every other object-level check in this API follows.
- **This is not the activity log.** `/logs` stays owner-only and carries staff
  email addresses and a record of who viewed which provider. Nothing here may
  widen that, so the serializers are asserted to carry display names only.
"""

import pytest

from app.models import ChangeRequest, Office, Organization, Role, Status, User
from app.scheduled_closures import today_eastern

from .conftest import auth_headers

LITE = "lite@example.org"
STAFF = "staff@example.org"
STEWARD = "steward@example.org"
OWNER = "owner@example.org"


# --- helpers ----------------------------------------------------------------

def _submit(client, body, who=STAFF):
    r = client.post("/change-requests", json=body, headers=auth_headers(who))
    assert r.status_code == 201, r.text
    return r.json()


def _approve(client, request_id, remap=None):
    r = client.post(f"/change-requests/{request_id}/approve",
                    json={"remap": remap or {}}, headers=auth_headers(STEWARD))
    assert r.status_code == 200, r.text
    return r.json()


def _reject(client, request_id):
    r = client.post(f"/change-requests/{request_id}/reject", headers=auth_headers(STEWARD))
    assert r.status_code == 200, r.text
    return r.json()


def _update(client, office_id, payload, summary="Phone"):
    return _submit(client, {
        "change_type": "update", "office_id": office_id,
        "payload": payload, "changes_summary": summary,
    })


def _office_history(client, office_id, who=STEWARD, **params):
    return client.get(f"/offices/{office_id}/history", params=params, headers=auth_headers(who))


def _changelog(client, who=STEWARD, **params):
    return client.get("/history", params=params, headers=auth_headers(who))


def _change_for(event, field):
    return next(c for c in event["changes"] if c["field"] == field)


# --- who may read it --------------------------------------------------------

@pytest.mark.parametrize("who", [LITE, STAFF])
def test_below_steward_is_refused(client, seeded, who):
    office = seeded["offices"]["cardio_pdvc"]
    assert _office_history(client, office.id, who=who).status_code == 403
    assert _changelog(client, who=who).status_code == 403


@pytest.mark.parametrize("who", [STEWARD, OWNER])
def test_steward_and_above_may_read(client, seeded, who):
    office = seeded["offices"]["cardio_pdvc"]
    assert _office_history(client, office.id, who=who).status_code == 200
    assert _changelog(client, who=who).status_code == 200


def test_another_orgs_office_is_not_found(client, seeded, db_session):
    """404, not 403. A 403 would confirm the id names a real record somewhere."""
    other = Organization(name="Other Org", slug="other-org-history")
    db_session.add(other)
    db_session.flush()
    theirs = Office(org_id=other.id, provider_name="Their Clinic", specialty="Cardiology")
    db_session.add(theirs)
    db_session.commit()

    assert _office_history(client, theirs.id).status_code == 404
    # The same id used as a changelog filter must not become a way around it.
    assert _changelog(client, office_id=theirs.id).status_code == 404


def test_an_office_that_never_existed_is_not_found(client, seeded):
    assert _office_history(client, 999_999).status_code == 404


# --- what it records --------------------------------------------------------

def test_an_approved_update_appears_with_who_did_what(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _update(client, office.id, {"phone": "262-555-0100"})
    _approve(client, cr["id"])

    body = _office_history(client, office.id).json()
    assert body["total"] == 1
    event = body["events"][0]
    assert event["change_type"] == "update"
    assert event["outcome"] == "approved"
    assert event["submitted_by"] == "staff"
    assert event["decided_by"] == "steward"
    assert event["decided_at"] is not None
    assert event["summary"] == "Phone"
    assert _change_for(event, "phone")["after"] == "262-555-0100"


def test_a_rejected_request_is_recorded_as_rejected(client, seeded):
    """History is what the directory has been through, which includes the
    changes it declined to make."""
    office = seeded["offices"]["cardio_pdvc"]
    cr = _update(client, office.id, {"phone": "262-555-0199"})
    _reject(client, cr["id"])

    event = _office_history(client, office.id).json()["events"][0]
    assert event["outcome"] == "rejected"
    assert event["decided_by"] == "steward"
    # Proposed, never applied -- so it does not match what the record says now.
    change = _change_for(event, "phone")
    assert change["after"] == "262-555-0199"
    assert change["still_applies"] is False


def test_a_pending_request_is_not_history_yet(client, seeded):
    """Undecided requests belong to the review queue. Including them would make
    the record of what happened depend on what has not happened."""
    office = seeded["offices"]["cardio_pdvc"]
    _update(client, office.id, {"phone": "262-555-0108"})

    assert _office_history(client, office.id).json()["total"] == 0
    assert _changelog(client).json()["total"] == 0


def test_after_is_compared_against_the_current_value(client, seeded):
    """No reconstructed `before` -- nothing records one. What is offered is
    honest at both ends: what the request carried, against what the record
    holds today."""
    office = seeded["offices"]["cardio_pdvc"]
    first = _update(client, office.id, {"phone": "262-555-0109"})
    _approve(client, first["id"])
    second = _update(client, office.id, {"phone": "262-555-0114"})
    _approve(client, second["id"])

    events = _office_history(client, office.id).json()["events"]
    # Newest first.
    assert _change_for(events[0], "phone")["after"] == "262-555-0114"
    assert _change_for(events[0], "phone")["current"] == "262-555-0114"
    assert _change_for(events[0], "phone")["still_applies"] is True
    # Superseded: what it set is no longer what the record says.
    assert _change_for(events[1], "phone")["after"] == "262-555-0109"
    assert _change_for(events[1], "phone")["current"] == "262-555-0114"
    assert _change_for(events[1], "phone")["still_applies"] is False


def test_an_insurance_status_reads_as_a_status_not_an_enum_repr(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _update(client, office.id, {"NFP Medicaid": "accepted"})
    _approve(client, cr["id"])

    change = _change_for(_office_history(client, office.id).json()["events"][0], "NFP Medicaid")
    assert change["kind"] == "insurance"
    assert change["after"] == "accepted"
    assert change["current"] == "accepted"


def test_a_plan_the_office_has_no_row_for_reads_as_unknown(client, seeded):
    """An office with no row for a plan has never been asked about it, which is
    exactly what `unknown` means everywhere else in this application."""
    office = seeded["offices"]["cardio_cranston"]  # no Ashcombe Health row seeded
    cr = _update(client, office.id, {"phone": "262-555-0123"})
    _reject(client, cr["id"])
    cr2 = _update(client, office.id, {"Ashcombe Health": "declined"})
    _reject(client, cr2["id"])

    event = next(e for e in _office_history(client, office.id).json()["events"]
                 if any(c["field"] == "Ashcombe Health" for c in e["changes"]))
    assert _change_for(event, "Ashcombe Health")["current"] == "unknown"


def test_a_status_field_reads_as_its_value(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    # `spanish`, not `pedi`: a new request may not change the Pedi mark.
    cr = _update(client, office.id, {"spanish": "accepted"})
    _approve(client, cr["id"])
    change = _change_for(_office_history(client, office.id).json()["events"][0], "spanish")
    assert change["after"] == "accepted"
    assert change["current"] == "accepted"


# --- one request, one event -------------------------------------------------

def test_a_bulk_update_is_one_event_carrying_its_office_list(client, seeded):
    """A chain changing its fax across every site is one decision a steward
    made, not one per office. Splitting it would misreport how the directory is
    actually maintained."""
    o1 = seeded["offices"]["cardio_pdvc"]
    o2 = seeded["offices"]["cardio_cranston"]
    cr = _submit(client, {
        "change_type": "bulk_update", "office_ids": [o1.id, o2.id],
        "payload": {"fax": "262-555-0161"}, "changes_summary": "fax across 2 locations",
    })
    _approve(client, cr["id"])

    changelog = _changelog(client).json()
    assert changelog["total"] == 1, "one request, one row"
    event = changelog["events"][0]
    assert event["change_type"] == "bulk_update"
    assert event["office_count"] == 2
    assert sorted(o["id"] for o in event["offices"]) == sorted([o1.id, o2.id])
    assert {o["provider_name"] for o in event["offices"]} == {
        o1.provider_name, o2.provider_name}

    # And it shows on each office it touched, once.
    for office in (o1, o2):
        body = _office_history(client, office.id).json()
        assert [e["id"] for e in body["events"]] == [event["id"]]


def test_the_changelog_leaves_current_out_of_a_multi_office_row(client, seeded):
    """One 'current value' for a request spanning fifty offices would be
    arbitrary, so the org-wide view does not claim one."""
    o1 = seeded["offices"]["cardio_pdvc"]
    o2 = seeded["offices"]["cardio_cranston"]
    cr = _submit(client, {
        "change_type": "bulk_update", "office_ids": [o1.id, o2.id],
        "payload": {"fax": "262-555-0161"},
    })
    _approve(client, cr["id"])

    change = _change_for(_changelog(client).json()["events"][0], "fax")
    assert change["after"] == "262-555-0161"
    assert change["current"] is None
    assert change["still_applies"] is None
    # The single-office view is where the comparison is meaningful.
    assert _change_for(_office_history(client, o1.id).json()["events"][0], "fax")["current"] == "262-555-0161"


def test_a_multi_site_add_reports_the_sites_it_created(client, seeded):
    cr = _submit(client, {
        "change_type": "add_offices",
        "payload": {
            "provider_name": "Bay State Dermatology", "specialty": "Dermatology",
            "locations": [{"location": "Waukesha", "region": "Waukesha County"},
                          {"location": "New Berlin", "region": "Waukesha County"}],
        },
        "changes_summary": "New practice: 2 locations",
    })
    _approve(client, cr["id"])

    event = _changelog(client, change_type="add_offices").json()["events"][0]
    assert event["office_count"] == 2
    assert [s["location"] for s in event["sites"]] == ["Waukesha", "New Berlin"]
    # The site list is not reported as two insurance plans called "locations".
    assert all(c["field"] != "locations" for c in event["changes"])
    assert _change_for(event, "provider_name")["after"] == "Bay State Dermatology"


def test_a_rejected_add_belongs_to_no_office(client, seeded):
    """Nothing was created, so there is no record for it to hang off -- but the
    decision is still in the org-wide changelog."""
    cr = _submit(client, {
        "change_type": "add_office",
        "payload": {"provider_name": "Never Opened Clinic", "specialty": "Cardiology"},
    })
    _reject(client, cr["id"])

    event = _changelog(client).json()["events"][0]
    assert event["outcome"] == "rejected"
    assert event["office_count"] == 0
    assert event["offices"] == []
    for office in seeded["offices"].values():
        assert _office_history(client, office.id).json()["total"] == 0


# --- corrections a steward made on the way through --------------------------

def test_a_remapped_value_shows_what_was_approved(client, seeded):
    """A steward correcting one bad value should not cost the submitter the
    whole form -- and the record has to show the corrected value, not the typo,
    because the corrected one is what the directory actually took."""
    office = seeded["offices"]["cardio_pdvc"]
    # A typo off the standard list is refused at submit, so the typo comes
    # from an older request -- written straight to the table, as such a row sits.
    from sqlalchemy.orm import object_session

    db = object_session(seeded["org"])
    row = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id, change_type="update",
                        office_id=office.id, payload={"specialty": "Cardiolgy"}, changes_summary="Specialty",
                        status="Pending")
    db.add(row)
    db.commit()
    cr = {"id": row.id}
    _approve(client, cr["id"], remap={"specialty": "Cardiology"})

    change = _change_for(_office_history(client, office.id).json()["events"][0], "specialty")
    assert change["after"] == "Cardiology"
    assert change["still_applies"] is True


def test_a_remapped_site_town_shows_the_corrected_town(client, seeded):
    cr = _submit(client, {
        "change_type": "add_offices",
        "payload": {
            "provider_name": "Coastal ENT",
            "locations": [{"location": "Providnce", "region": "Waukesha County"}],
        },
    })
    _approve(client, cr["id"], remap={"locations.0.location": "Waukesha"})

    event = _changelog(client, change_type="add_offices").json()["events"][0]
    assert [s["location"] for s in event["sites"]] == ["Waukesha"]


# --- closure and verification ----------------------------------------------

def test_a_closure_records_why_and_when_without_being_read_as_fields(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _submit(client, {
        "change_type": "close_office", "office_id": office.id,
        # Closures count days in Eastern time (app.scheduled_closures.today_eastern); the machine's
        # date.today() runs a day ahead of it each evening on a UTC runner, making this a scheduled closure.
        "payload": {"reason": "Practice retired", "closed_on": today_eastern().isoformat(),
                    "notes": "Records transferred"},
        "changes_summary": "Close office",
    })
    _approve(client, cr["id"])

    body = _office_history(client, office.id).json()
    event = body["events"][0]
    assert event["change_type"] == "close_office"
    # A closure payload is metadata, not a map of office fields -- reading it as
    # one reports `reason` as an insurance plan.
    assert event["changes"] == []
    assert event["closure"]["reason"] == "Practice retired"
    assert event["closure"]["notes"] == "Records transferred"

    # And the state that trail produced.
    assert body["is_closed"] is True
    assert body["closure"]["reason"] == "Practice retired"
    assert body["closure"]["recorded_by"] == "steward"


def test_current_verification_state_travels_with_the_trail(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    assert _office_history(client, office.id).json()["verification"]["verified_at"] is None

    client.post(f"/offices/{office.id}/verify", headers=auth_headers(STAFF))
    verification = _office_history(client, office.id).json()["verification"]
    assert verification["verified_at"] is not None
    assert verification["verified_by"] == "staff"


def test_an_open_office_reports_no_closure(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    body = _office_history(client, office.id).json()
    assert body["is_closed"] is False
    assert body["closure"] is None


# --- filters ----------------------------------------------------------------

@pytest.fixture()
def three_decisions(client, seeded):
    """One approved update, one rejected update, one approved closure."""
    o1 = seeded["offices"]["cardio_pdvc"]
    o2 = seeded["offices"]["cardio_cranston"]
    approved = _update(client, o1.id, {"phone": "262-555-0109"})
    _approve(client, approved["id"])
    rejected = _update(client, o2.id, {"phone": "262-555-0114"})
    _reject(client, rejected["id"])
    closure = _submit(client, {
        "change_type": "close_office", "office_id": o2.id,
        "payload": {"reason": "Lease ended"},
    })
    _approve(client, closure["id"])
    return {"approved": approved, "rejected": rejected, "closure": closure,
            "o1": o1, "o2": o2}


def test_filter_by_outcome(client, three_decisions):
    approved = _changelog(client, status="approved").json()
    assert approved["total"] == 2
    assert {e["outcome"] for e in approved["events"]} == {"approved"}

    rejected = _changelog(client, status="rejected").json()
    assert rejected["total"] == 1
    assert rejected["events"][0]["id"] == three_decisions["rejected"]["id"]


def test_filter_by_change_type(client, three_decisions):
    closures = _changelog(client, change_type="close_office").json()
    assert closures["total"] == 1
    assert closures["events"][0]["id"] == three_decisions["closure"]["id"]


def test_filter_by_office(client, three_decisions):
    body = _changelog(client, office_id=three_decisions["o2"].id).json()
    assert body["total"] == 2
    assert {e["id"] for e in body["events"]} == {
        three_decisions["rejected"]["id"], three_decisions["closure"]["id"]}


def test_filters_combine(client, three_decisions):
    body = _changelog(client, office_id=three_decisions["o2"].id, status="approved").json()
    assert [e["id"] for e in body["events"]] == [three_decisions["closure"]["id"]]


def test_an_unknown_filter_value_is_refused_not_answered_empty(client, three_decisions):
    """'Nothing matched' and 'that is not a thing' look identical in a table,
    and only one of them is the caller's to fix."""
    assert _changelog(client, change_type="demolish_office").status_code == 400
    assert _changelog(client, status="Maybe").status_code == 400


def test_the_outcome_filter_is_case_insensitive(client, three_decisions):
    assert _changelog(client, status="Approved").json()["total"] == 2


def test_newest_decision_first(client, three_decisions):
    ids = [e["id"] for e in _changelog(client).json()["events"]]
    assert ids[0] == three_decisions["closure"]["id"]
    assert ids[-1] == three_decisions["approved"]["id"]


# --- paging and its ceiling -------------------------------------------------

def test_the_page_reports_the_unpaginated_total(client, three_decisions):
    body = _changelog(client, limit=1).json()
    assert body["total"] == 3
    assert len(body["events"]) == 1


def test_offset_walks_the_changelog(client, three_decisions):
    everything = [e["id"] for e in _changelog(client).json()["events"]]
    walked = []
    for offset in range(0, 3):
        page = _changelog(client, limit=1, offset=offset).json()
        walked += [e["id"] for e in page["events"]]
    assert walked == everything


def test_an_office_timeline_pages_too(client, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    for i in range(3):
        cr = _update(client, office.id, {"phone": f"262-555-000{i}"})
        _approve(client, cr["id"])

    body = _office_history(client, office.id, limit=2).json()
    assert body["total"] == 3
    assert len(body["events"]) == 2
    assert len(_office_history(client, office.id, limit=2, offset=2).json()["events"]) == 1


@pytest.mark.parametrize("path", ["/history", "/offices/{id}/history"])
def test_the_page_limit_is_capped(client, seeded, path):
    """A ceiling, not a page size: past 200 a request stops being a page and
    starts being an export."""
    url = path.format(id=seeded["offices"]["cardio_pdvc"].id)
    assert client.get(url, params={"limit": 201}, headers=auth_headers(STEWARD)).status_code == 422
    assert client.get(url, params={"limit": 200}, headers=auth_headers(STEWARD)).status_code == 200
    assert client.get(url, params={"limit": 0}, headers=auth_headers(STEWARD)).status_code == 422
    assert client.get(url, params={"offset": -1}, headers=auth_headers(STEWARD)).status_code == 422


# --- what it deliberately does not carry ------------------------------------

def test_no_email_address_reaches_a_steward(client, seeded):
    """The raw activity log carries staff email addresses and a record of who
    viewed which provider, and it stays owner-only. This is the change trail,
    and it must not become a way around that."""
    office = seeded["offices"]["cardio_pdvc"]
    cr = _update(client, office.id, {"phone": "262-555-0109"})
    _approve(client, cr["id"])

    for body in (_office_history(client, office.id), _changelog(client)):
        assert "@" not in body.text
        assert "example.org" not in body.text


def test_history_carries_no_view_trail(client, seeded):
    """provider_view events are analytics. A steward reading the change trail
    must not learn who opened which record."""
    office = seeded["offices"]["cardio_pdvc"]
    client.post("/events", json={"event_type": "provider_view", "details": {"office_id": office.id}},
                headers=auth_headers(STAFF))
    cr = _update(client, office.id, {"phone": "262-555-0109"})
    _approve(client, cr["id"])

    text = _office_history(client, office.id).text
    assert "provider_view" not in text
    assert "usage" not in text.lower()


def test_the_raw_log_is_still_owner_only(client, seeded):
    """Regression guard on the product decision: stewards gained a change trail,
    not the activity log."""
    assert client.get("/logs", headers=auth_headers(STEWARD)).status_code == 403
    assert client.post("/logs/export", headers=auth_headers(STEWARD)).status_code == 403


def test_reading_history_writes_nothing(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    cr = _update(client, office.id, {"phone": "262-555-0109"})
    _approve(client, cr["id"])

    before = {
        "requests": db_session.query(ChangeRequest).count(),
        "offices": db_session.query(Office).count(),
        "phone": db_session.get(Office, office.id).phone,
    }
    _office_history(client, office.id)
    _changelog(client)
    db_session.expire_all()

    assert db_session.query(ChangeRequest).count() == before["requests"]
    assert db_session.query(Office).count() == before["offices"]
    assert db_session.get(Office, office.id).phone == before["phone"]


def test_a_departed_submitter_does_not_erase_the_trail(client, seeded, db_session):
    """The record of what changed has to outlive the account that proposed it.
    Deleting the user nulls submitted_by (see models.py), so the event survives
    with an empty submitter label; who-did-what durably lives in the audit
    trail, not here."""
    office = seeded["offices"]["cardio_pdvc"]
    author = User(org_id=seeded["org"].id, username="temp", email="temp@example.org",
                  auth_email="temp@example.org", role=Role.staff)
    db_session.add(author)
    db_session.commit()

    cr = _update(client, office.id, {"phone": "262-555-0115"}, summary="Phone")
    # Re-point the request at the departing account, then remove it -- the same
    # end state as deleting a user who had submitted work.
    db_session.query(ChangeRequest).filter_by(id=cr["id"]).update({"submitted_by": author.id})
    db_session.commit()
    _approve(client, cr["id"])
    db_session.query(User).filter_by(id=author.id).delete()
    db_session.commit()

    event = _office_history(client, office.id).json()["events"][0]
    assert event["submitted_by"] == ""
    assert event["decided_by"] == "steward"


def test_another_orgs_decisions_never_appear(client, seeded, db_session):
    other = Organization(name="Other Org", slug="other-org-changelog")
    db_session.add(other)
    db_session.flush()
    their_user = User(org_id=other.id, username="theirs", email="theirs@example.org",
                      auth_email="theirs@example.org", role=Role.steward)
    their_office = Office(org_id=other.id, provider_name="Their Clinic", specialty="Cardiology")
    db_session.add_all([their_user, their_office])
    db_session.flush()
    db_session.add(ChangeRequest(
        org_id=other.id, submitted_by=their_user.id, change_type="update",
        office_id=their_office.id, payload={"phone": "262-555-0159"},
        status="Approved", processed_by=their_user.id))
    db_session.commit()

    body = _changelog(client).json()
    assert body["total"] == 0
    assert "262-555-0159" not in _changelog(client).text


def test_a_bulk_edit_naming_only_other_offices_is_not_this_offices_history(client, seeded):
    """The JSON office list is refined in Python, so this is the case that
    proves the refinement actually filters."""
    o1 = seeded["offices"]["cardio_pdvc"]
    o2 = seeded["offices"]["cardio_cranston"]
    cr = _submit(client, {
        "change_type": "bulk_update", "office_ids": [o2.id],
        "payload": {"fax": "262-555-0158"},
    })
    _approve(client, cr["id"])

    assert _office_history(client, o1.id).json()["total"] == 0
    assert _office_history(client, o2.id).json()["total"] == 1


def test_direct_edit_shows_up_in_history_labeled_as_such(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"phone": "262-555-0105"}, headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 200

    body = _office_history(client, office_id).json()
    assert body["total"] == 1
    event = body["events"][0]
    assert event["change_type"] == "direct_edit"
    assert event["outcome"] == "applied"
    # The summary is the plain "Edited directly"; the byline takes the person
    # from `submitted_by`.
    assert event["summary"] == "Edited directly"
    assert event["submitted_by"] == "steward"
    assert {"field": "phone", "kind": "field", "after": "262-555-0105"}.items() <= event["changes"][0].items()


def test_a_byline_names_the_person_and_carries_no_badge(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = _submit(client, {
        "change_type": "update", "office_id": office_id,
        "payload": {"phone": "262-555-0106"}, "changes_summary": "Phone",
    }, who=OWNER)
    _approve(client, cr["id"])
    for body in (_changelog(client).json(), _office_history(client, office_id).json()):
        event = next(e for e in body["events"] if e["id"] == cr["id"])
        assert event["submitted_by"] == "owner" and event["decided_by"] == "steward"
        assert not any(k.endswith("_badge") for k in event)


def test_rejection_reason_carries_into_the_history_event(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = _submit(client, {
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0162"},
    })
    r = client.post(
        f"/change-requests/{cr['id']}/reject",
        json={"reason": "Wrong number"}, headers=auth_headers(STEWARD),
    )
    assert r.status_code == 200

    body = _changelog(client).json()
    event = next(e for e in body["events"] if e["id"] == cr["id"])
    assert event["rejection_reason"] == "Wrong number"
