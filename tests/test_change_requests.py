import pytest

from app.models import Office, OfficeInsuranceStatus, Organization

from .conftest import _core_insert, auth_headers


def test_staff_can_submit_but_office_is_unchanged_until_approved(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0102"}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "Pending"

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] != "262-555-0102"


def test_submit_rejects_an_invalid_insurance_status(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": "not_a_real_status"}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400


def test_submit_rejects_an_invalid_new_patients_value(client, seeded):
    """`new_patients`/`pedi`/`spanish` are Status enum
    columns on Office (models.py), and `_validate_payload_statuses` checks every STATIC_FIELDS key: a bad value
    must not sail through submission and 200, then crash the steward's approval later
    (`setattr(office, "new_patients", v)` for a non-Status `v` raises
    `LookupError` on SQLite / `DataError` on Postgres, a 500 on a covered
    route). It is refused at the point of entry.
    """
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"new_patients": "Synthetic"}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text


def test_remap_rejects_an_invalid_new_patients_value(client, seeded):
    """Remap only overwrites a key the submitter already proposed
    (`approve_change_request`: "field in payload"), so `new_patients` has
    to already be on the request for this remap to reach it."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id,
              "payload": {"phone": "262-555-0100", "new_patients": "accepted"}},
        headers=auth_headers("staff@example.org"),
    )
    request_id = resp.json()["id"]
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"new_patients": "Synthetic"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text


def test_submit_rejects_a_non_string_location(client, seeded):
    """An integer `location` must not
    reach storage and then crash `new_values_in` -- not on this call, but the
    very next time anything listed the queue (`.strip()` on an int). It is refused
    by shape, for every STATIC_FIELDS key, before it is ever
    written."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"location": 5}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "location must be text"
    # No bad row was ever written, so the queue this used to crash still lists.
    listed = client.get("/change-requests", headers=auth_headers("steward@example.org"))
    assert listed.status_code == 200, listed.text


def test_remap_rejects_a_non_string_static_field(client, seeded):
    """The remap half of the same rule: `RemapApproveIn.remap` accepts any JSON
    value, and the route itself gives the same 400, naming only the key,
    that submit does, rather than pydantic's own generic 422 before the route runs."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"location": "Columbus"}},
        headers=auth_headers("staff@example.org"),
    )
    request_id = resp.json()["id"]
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"location": 5}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "location must be text"


@pytest.mark.parametrize("field", ["provider_name", "website", "address_line"])
def test_submit_rejects_an_explicit_null_for_a_not_null_field(client, seeded, field):
    """`_reject_non_string_fields` refuses a null
    for a NOT NULL Office column (models.py: `provider_name`, `website`, `address_line`) at submit; otherwise it would
    pass submission and fail at approval when it reached storage
    -- an `IntegrityError` the database-error middleware can only turn into a generic
    500. It is refused at the point of entry."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {field: None}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


def test_submit_still_accepts_a_null_for_a_nullable_static_field(client, seeded):
    """Control: a null for a STATIC_FIELDS key whose Office column *is*
    nullable (`specialty`) keeps being accepted -- the null check is scoped to the three NOT NULL columns only."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"specialty": None}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("field", ["provider_name", "website", "address_line"])
def test_remap_rejects_an_explicit_null_for_a_not_null_field(client, seeded, field):
    """The remap half of the NOT NULL check."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    # A website is a web address at submit (one rule for every website a clinic sends).
    value = "something.example" if field == "website" else "Something"
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {field: value}},
        headers=auth_headers("staff@example.org"),
    )
    request_id = resp.json()["id"]
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {field: None}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


@pytest.mark.parametrize("field", ["provider_name", "website", "address_line"])
def test_approval_refuses_a_legacy_stored_null_instead_of_crashing(client, seeded, db_session, field):
    """A Pending row written before the checks existed (or by a
    script) can still hold a stored null for a NOT NULL static field --
    approval must still refuse it with a 400, never reach `setattr` and
    crash as an `IntegrityError`. It is
    tested for all three NOT NULL columns, the same set `phi_guard.normalize_office_nulls` shares
    with submit and remap."""
    from app.models import ChangeRequest

    office = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id, payload={field: None},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


# --- Nulls for nullable fields, through the same shared function at every
# change-request site. A null for a nullable
# TEXT static field (`specialty`, `notes`, ...) is cleared to "" rather than
# stored as a database NULL; a null for a nullable Status field
# (`new_patients`/`pedi`/`spanish`) is refused, the same split
# `test_offices.py`'s direct-edit tests cover for PATCH/POST /offices.

from app.phi_guard import NULLABLE_NON_TEXT_OFFICE_FIELDS, NULLABLE_TEXT_OFFICE_FIELDS  # noqa: E402


@pytest.mark.parametrize("field", sorted(NULLABLE_TEXT_OFFICE_FIELDS))
def test_submit_and_approve_clears_a_nullable_text_field(client, seeded, field):
    """Submit, approve, and read back -- the office's stored value is "",
    never a database NULL, and neither GET /offices nor GET /offices/{id}
    500s on the row it landed on (run for `notes` and, parametrized, for every other nullable TEXT field)."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {field: None}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 201, resp.text
    request_id = resp.json()["id"]

    resp = client.post(
        f"/change-requests/{request_id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text

    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200
    one = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200, one.text
    assert one.json()[field] == ""


@pytest.mark.parametrize("field", sorted(NULLABLE_NON_TEXT_OFFICE_FIELDS))
def test_submit_rejects_an_explicit_null_for_a_status_field(client, seeded, field):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {field: None}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


@pytest.mark.parametrize("field", sorted(NULLABLE_NON_TEXT_OFFICE_FIELDS))
def test_remap_rejects_an_explicit_null_for_a_status_field(client, seeded, field):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0100"}},
        headers=auth_headers("staff@example.org"),
    )
    request_id = resp.json()["id"]
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"phone": "262-555-0100", field: None}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


@pytest.mark.parametrize("field", sorted(NULLABLE_TEXT_OFFICE_FIELDS))
def test_remap_clears_a_nullable_text_field(client, seeded, field):
    """The remap site of the same fix: a steward correcting a field to
    null clears it to "", the same as submit and the direct-edit routes."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        # The specialty case sends a standard name.
        json={"change_type": "update", "office_id": office_id,
              "payload": {field: {"specialty": "Gastroenterology", "subspecialty": "Sleep"}.get(field, "Something")}},
        headers=auth_headers("staff@example.org"),
    )
    request_id = resp.json()["id"]
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {field: None}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text

    one = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200, one.text
    assert one.json()[field] == ""


def test_approval_clears_a_legacy_stored_null_for_a_nullable_text_field(client, seeded, db_session):
    """The nullable-field twin of
    `test_approval_refuses_a_legacy_stored_null_instead_of_crashing`: a
    Pending row written before the checks existed can hold a
    stored null for a nullable TEXT field too -- approval must clear it to
    "", never `setattr` a literal NULL onto the office."""
    from app.models import ChangeRequest

    office = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id, payload={"specialty": None},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text

    one = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200, one.text
    assert one.json()["specialty"] == ""


@pytest.mark.parametrize("remap_key,remap_value", [
    ("locations.0.location", ["SYNTHETIC SSN 000-00-0000"]),
    ("locations.0.region", {"SYNTHETIC SSN 000-00-0000": 1}),
])
def test_remap_refuses_a_container_where_a_site_value_belongs(client, seeded, remap_key, remap_value):
    """A
    list or dict for a site's town/region must not reach `check_fields` ->
    `check_text` (a silent no-op on anything that is not already a `str`)
    and be written into storage -- through `normalized_sites`' own `str()`
    on read, into a new office's location/region and a location_mappings
    row every user in the org is served. It is refused by shape, before the
    PHI walk even runs, whatever it contains."""
    r = client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": {
            "provider_name": "Synthetic Practice Alpha",
            "locations": [{"location": "Synthville", "region": "Synth County"}]}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve",
        json={"remap": {remap_key: remap_value}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text


def test_remap_replacing_the_whole_site_list_is_walked_for_phi(client, seeded, db_session):
    """A wholesale `remap={"locations": [...]}` is the one remap shape that
    is legitimately a list -- but every string inside it must still be
    judged exactly as the submit door would judge the same payload, not
    skipped because it arrived through remap instead."""
    r = client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": {
            "provider_name": "Synthetic Practice Beta",
            "locations": [{"location": "Synthville", "region": "Synth County"}]}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve",
        json={"remap": {"locations": [
            {"location": "SYNTHETIC SSN 000-00-0000", "region": "Synth County"}]}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 422, resp.text
    assert "SYNTHETIC SSN" not in resp.text
    from app.models import Office
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Practice Beta").count() == 0


def test_remap_replacing_the_whole_site_list_still_enforces_the_bulk_ceiling(client, seeded, db_session):
    """A wholesale `locations` replacement is validated by
    `_validate_sites`, so MAX_BULK_OFFICES (enforced at submit)
    also bounds what approval creates. It is re-validated on the rebuilt
    payload, the same as submit."""
    from app.schemas import MAX_BULK_OFFICES

    r = client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": {
            "provider_name": "Synthetic Practice Gamma",
            "locations": [{"location": "Synthville", "region": "Synth County"}]}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    too_many = [{"location": f"Synthtown {i:03d}", "region": "Synth County"}
                for i in range(MAX_BULK_OFFICES + 1)]
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve",
        json={"remap": {"locations": too_many}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    from app.models import Office
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Practice Gamma").count() == 0


# --- A site's town/region is text, or the request is refused with a 400.
# Neither leaf of {"dob": "01/01/1990"} or ["born", "02/03/1991"] matches the
# door's string-by-string walk, so a container would sail through, and
# `normalized_sites`' own `str()` on read would turn it into a stored repr a
# rule *does* match. The control case keeps failing: the door still catches
# the same content typed as one string.

_SITE_CONTAINERS = [
    ("dict_dob", {"dob": "01/01/1990"}),
    ("list_born", ["born", "02/03/1991"]),
]


@pytest.mark.parametrize("name,container", _SITE_CONTAINERS)
def test_submit_add_offices_rejects_a_container_town(client, seeded, db_session, name, container):
    from app.models import LocationMapping, Office

    payload = {
        "provider_name": "Synthetic Multi-Site Practice",
        "locations": [
            {"location": container, "region": "Synth County"},
            {"location": "Synthtown", "region": "Synth County"},
        ],
    }
    resp = client.post(
        "/change-requests", json={"change_type": "add_offices", "payload": payload},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "locations.0.location must be text"
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Multi-Site Practice").count() == 0
    assert db_session.query(LocationMapping).filter(
        LocationMapping.town.ilike("%dob%")).count() == 0


@pytest.mark.parametrize("name,container", _SITE_CONTAINERS)
def test_remap_whole_site_list_rejects_a_container_town(client, seeded, db_session, name, container):
    from app.models import Office

    r = client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": {
            "provider_name": "Synthetic Remap Practice",
            "locations": [{"location": "Synthtown", "region": "Synth County"}]}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    remap = {"locations": [{"location": container, "region": "Synth County"}]}
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve", json={"remap": remap},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    # The refusal happens before any office is created -- add_offices only
    # creates offices at approval, and this approval never got that far.
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Remap Practice").count() == 0


@pytest.mark.parametrize("name,container", _SITE_CONTAINERS)
def test_submit_add_offices_rejects_a_container_region(client, seeded, db_session, name, container):
    """Both `_SITE_CONTAINERS` shapes are planted in a site's region too,
    the same as the town test above."""
    from app.models import Office

    payload = {
        "provider_name": "Synthetic Region Practice",
        "locations": [{"location": "Synthville", "region": container}],
    }
    resp = client.post(
        "/change-requests", json={"change_type": "add_offices", "payload": payload},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "locations.0.region must be text"
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Region Practice").count() == 0


@pytest.mark.parametrize("name,container", _SITE_CONTAINERS)
def test_remap_whole_site_list_rejects_a_container_region(client, seeded, db_session, name, container):
    """Both `_SITE_CONTAINERS` shapes are planted in a site's region through a
    whole-list remap too (see `test_remap_whole_site_list_rejects_a_container_town`
    above)."""
    from app.models import Office

    r = client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": {
            "provider_name": "Synthetic Remap Region Practice",
            "locations": [{"location": "Synthtown", "region": "Synth County"}]}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    remap = {"locations": [{"location": "Synthtown", "region": container}]}
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve", json={"remap": remap},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Remap Region Practice").count() == 0


def test_submit_add_offices_control_the_same_text_as_one_string_is_still_refused(client, seeded):
    """Control: the same content typed as a plain string at a site's
    town is still judged and refused by the PHI door -- the container shape
    is what used to get past it, not the text itself."""
    payload = {
        "provider_name": "Synthetic Control Practice",
        "locations": [{"location": "dob 01/01/1990", "region": "Synth County"}],
    }
    resp = client.post(
        "/change-requests", json={"change_type": "add_offices", "payload": payload},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "phi_refused"


def test_normalized_sites_skips_a_non_string_location_never_str(seeded):
    """The read-side backstop for a row already on disk (written before the
    submit-time check existed, or by a script): a container is dropped, never rendered."""
    from app.routers.change_requests import normalized_sites

    payload = {"locations": [
        {"location": {"dob": "01/01/1990"}, "region": "Synth County"},
        {"location": "Synthtown", "region": ["born", "1991"]},
    ]}
    sites = normalized_sites(payload)
    assert sites == [{"location": "Synthtown", "region": ""}]


def test_approval_refuses_an_add_offices_row_that_would_create_fewer_sites(client, seeded, db_session):
    """A legacy `add_offices` Pending row
    (written before `_reject_non_string_site_fields` existed, or hand-
    edited) can hold a site `normalized_sites` silently drops. Approving
    the rest must not create fewer offices than the request named with
    nothing telling the steward one was skipped; approval refuses the whole
    request instead, and creates nothing."""
    from app.models import ChangeRequest

    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="add_offices",
        payload={
            "provider_name": "Synthetic Undercount Practice",
            "locations": [
                {"location": "Synthtown", "region": "Synth County"},
                {"location": {"dob": "01/01/1990"}, "region": "Synth County"},
            ],
        },
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert db_session.query(Office).filter(
        Office.provider_name == "Synthetic Undercount Practice").count() == 0


def test_reject_notice_never_renders_a_container_provider_name(client, seeded, db_session):
    """A legacy `add_office` Pending row can
    hold a container where `provider_name` belongs (written before the
    submit-time type check existed). `_office_names` must not build the
    rejection notice's office name with `str()` of it, which would store the list's Python repr in
    `notifications.payload.offices`, a field the daily sweep's copies pass
    never reads."""
    from app.models import ChangeRequest, Notification

    cr = _core_insert(db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="add_office",
        payload={"provider_name": ["SYNTHETIC SSN 000-00-0000"]},
        changes_summary="", status="Pending",
    )
    db_session.commit()
    resp = client.post(
        f"/change-requests/{cr.id}/reject", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text

    note = db_session.query(Notification).filter_by(user_id=seeded["users"]["staff"].id).first()
    assert note is not None
    assert note.payload["offices"] == []
    assert "SYNTHETIC SSN" not in str(note.payload)


def test_pending_queue_never_renders_a_container_static_field(client, seeded, db_session):
    """`_affected`'s per-field diff must not `str()` a legacy stored
    container the same way `normalized_sites` no longer does."""
    from app.models import ChangeRequest

    office = seeded["offices"]["cardio_pdvc"]
    cr = _core_insert(db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload={"location": ["SYNTHETIC SSN 000-00-0000"], "phone": "262-555-0100"},
        changes_summary="", status="Pending",
    )
    db_session.commit()
    resp = client.get("/change-requests", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["id"] == cr.id)
    fields = {c["field"] for c in row["affected"][0]["changes"]}
    # The container field is skipped entirely, never rendered as a str()
    # repr -- unlike `payload`, which is shown as submitted everywhere else
    # in the queue.
    assert "location" not in fields
    assert "phone" in fields


@pytest.mark.parametrize("shape", [[], {}, ["declined"]])
def test_submit_rejects_a_non_string_insurance_value_not_a_500(client, seeded, shape):
    """`_validate_payload_statuses`'s
    `value not in valid` (a set) would raise `TypeError: unhashable type` for a
    list or dict insurance-plan value -- an uncaught 500 on a covered
    route. It is refused with a clean 400."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": shape}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400, resp.text


def test_remap_rejects_a_non_string_insurance_value_not_a_500(client, seeded):
    """The remap half of the unhashable-value check."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    r = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": "accepted"}},
        headers=auth_headers("staff@example.org"),
    )
    assert r.status_code == 201, r.text
    resp = client.post(
        f"/change-requests/{r.json()['id']}/approve",
        json={"remap": {"Ashcombe Health": ["declined"]}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text


def test_staff_cannot_list_or_approve_the_review_queue(client, seeded):
    resp = client.get("/change-requests", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 403

    resp = client.post("/change-requests/some-id/approve", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 403


def test_direct_edit_never_appears_in_the_queue_or_mine(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    client.patch(
        f"/offices/{office_id}", json={"phone": "262-555-0101"},
        headers=auth_headers("steward@example.org"),
    )

    queue = client.get("/change-requests?status=all", headers=auth_headers("steward@example.org")).json()
    assert all(cr["change_type"] != "direct_edit" for cr in queue)

    mine = client.get("/change-requests/mine", headers=auth_headers("steward@example.org")).json()
    assert all(cr["change_type"] != "direct_edit" for cr in mine)


def test_steward_approve_applies_update_and_stamps_processed_by(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id,
              "payload": {"phone": "262-555-0102", "Ashcombe Health": "declined"}},
        headers=auth_headers("staff@example.org"),
    ).json()

    resp = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert resp.json()["status"] == "Approved"

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] == "262-555-0102"
    assert office["insurance"]["Ashcombe Health"] == "declined"


def test_steward_reject_leaves_office_untouched(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    original_phone = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()["phone"]
    cr = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0102"}},
        headers=auth_headers("staff@example.org"),
    ).json()

    resp = client.post(f"/change-requests/{cr['id']}/reject", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert resp.json()["status"] == "Rejected"

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] == original_phone


def test_reject_with_a_reason_stores_it(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0102"}},
        headers=auth_headers("staff@example.org"),
    ).json()

    resp = client.post(
        f"/change-requests/{cr['id']}/reject",
        json={"reason": "Number does not match the practice's own site"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["rejection_reason"] == "Number does not match the practice's own site"


def test_reject_without_a_reason_stores_empty_string(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0102"}},
        headers=auth_headers("staff@example.org"),
    ).json()

    resp = client.post(f"/change-requests/{cr['id']}/reject", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert resp.json()["rejection_reason"] == ""


def test_approve_is_idempotent(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0102"}},
        headers=auth_headers("staff@example.org"),
    ).json()
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))

    # approving again is a no-op, not an error and not a double-apply
    resp = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert resp.json()["status"] == "Approved"


def test_add_office_change_request_creates_new_office_on_approve(client, seeded):
    resp = client.post(
        "/change-requests",
        json={"change_type": "add_office",
              "payload": {"provider_name": "Brand New Office", "specialty": "Podiatry"}},
        headers=auth_headers("staff@example.org"),
    )
    cr = resp.json()
    approved = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    new_office_id = approved.json()["office_id"]
    assert new_office_id is not None

    office = client.get(f"/offices/{new_office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["provider_name"] == "Brand New Office"


def _add_office_payload(**over):
    payload = {
        "provider_name": "Wickford Family Cardiology",
        "specialty": "Cardiology",
        "subspecialty": "",
        "location": "Wickford",
        "region": "Washington County",
    }
    payload.update(over)
    return payload


def test_pending_request_reports_which_values_are_new(client, seeded):
    resp = client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(),
    }, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 201
    new = {(n["kind"], n["value"]) for n in resp.json()["new_values"]}
    # Cardiology already exists on seeded offices. A town or a
    # county the geography reference names is not new (Wickford is a village
    # of North Kingstown); a name neither it nor the clinic holds is.
    assert ("specialty", "Cardiology") not in new
    assert ("location", "Wickford") not in new
    assert ("region", "Washington County") not in new
    resp = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": _add_office_payload(location="Synthetic Hamlet", region="Synthetic Shire"),
    }, headers=auth_headers("staff@example.org"))
    new = {(n["kind"], n["value"]) for n in resp.json()["new_values"]}
    assert ("location", "Synthetic Hamlet") in new
    assert ("region", "Synthetic Shire") in new


def _pending_before_the_lists(seeded, payload, change_type="add_office"):
    """A typed specialty off the standard list is refused at submit, so a
    request carrying one can only be an older request -- written straight to the table,
    the way such a row already sits. Approval and remap of it work as before."""
    from sqlalchemy.orm import object_session

    from app.models import ChangeRequest

    db = object_session(seeded["org"])
    cr = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                       change_type=change_type, payload=payload, changes_summary="", status="Pending")
    db.add(cr)
    db.commit()
    return cr.id


def _listed(client, cr_id):
    rows = client.get("/change-requests", params={"status": "all"},
                      headers=auth_headers("steward@example.org")).json()
    return next(r for r in rows if r["id"] == cr_id)


def test_new_value_carries_near_miss_suggestions(client, seeded):
    cr_id = _pending_before_the_lists(seeded, _add_office_payload(specialty="Cardiolgy"))
    spec = next(n for n in _listed(client, cr_id)["new_values"] if n["kind"] == "specialty")
    assert spec["value"] == "Cardiolgy"
    assert "Cardiology" in [s["value"] for s in spec["suggestions"]]


def test_steward_remaps_a_typo_and_the_office_still_lands(client, seeded):
    """The whole point: one bad value must not cost the submitter the form."""
    cr = {"id": _pending_before_the_lists(seeded, _add_office_payload(specialty="Cardiolgy"))}

    resp = client.post(
        f"/change-requests/{cr['id']}/approve",
        json={"remap": {"specialty": "Cardiology"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "Approved"
    # The correction is persisted, so the record shows what was approved.
    assert resp.json()["payload"]["specialty"] == "Cardiology"

    names = {o["provider_name"]: o for o in client.get(
        "/offices", params={"specialty": "Cardiology"}, headers=auth_headers("staff@example.org")).json()}
    assert "Wickford Family Cardiology" in names
    assert names["Wickford Family Cardiology"]["specialty"] == "Cardiology"


def test_approving_a_text_town_writes_no_mapping_and_stays_findable(client, seeded):
    """Approval does not write a town-to-region row (an
    unknown text town is never added to towns or location_mappings); the
    new office stays findable by its own text until the engine files it."""
    cr = client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(),
    }, headers=auth_headers("staff@example.org")).json()
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))

    towns = {m["town"] for m in client.get("/catalog/locations", headers=auth_headers("steward@example.org")).json()}
    assert "Wickford" not in towns
    found = client.get("/offices", params={"locations": "Wickford"},
                       headers=auth_headers("staff@example.org")).json()
    assert "Wickford Family Cardiology" in {o["provider_name"] for o in found}

    found = client.get("/offices", params={"locations": "Washington County"},
                       headers=auth_headers("staff@example.org")).json()
    assert "Wickford Family Cardiology" in {o["provider_name"] for o in found}


def test_processed_requests_report_no_new_values(client, seeded):
    cr = client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(),
    }, headers=auth_headers("staff@example.org")).json()
    approved = client.post(f"/change-requests/{cr['id']}/approve",
                           headers=auth_headers("steward@example.org")).json()
    assert approved["new_values"] == []


def test_approving_one_request_clears_the_new_flag_on_another_proposing_the_same_value(client, seeded):
    """Two requests separately introduce the same value. Approving one means the
    value now exists, so the other must stop reporting it as new -- otherwise a
    steward is asked to confirm a value that is already in the directory."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")

    _ = staff
    payload = _add_office_payload(specialty="Neurodevelopmental Pediatrics")
    a = {"id": _pending_before_the_lists(seeded, payload)}
    b = {"id": _pending_before_the_lists(seeded, _add_office_payload(
        provider_name="Second Site Neuro", specialty="Neurodevelopmental Pediatrics", location="Synthetic Hamlet"))}

    def kinds_for(cr_id):
        rows = client.get("/change-requests", params={"status": "all"}, headers=steward).json()
        row = next(r for r in rows if r["id"] == cr_id)
        return {(n["kind"], n["value"]) for n in row["new_values"]}

    assert ("specialty", "Neurodevelopmental Pediatrics") in kinds_for(b["id"])

    client.post(f"/change-requests/{a['id']}/approve", headers=steward)

    # B is untouched, but the specialty now exists, so it is no longer new.
    after = kinds_for(b["id"])
    assert ("specialty", "Neurodevelopmental Pediatrics") not in after
    # Its own distinct town is still new (a name the geography reference
    # does not hold).
    assert ("location", "Synthetic Hamlet") in after


def test_remapping_one_request_does_not_mint_the_typo_for_another(client, seeded):
    """If a steward remaps A's typo, the typo never enters the directory, so B
    must still be warned about it rather than inheriting a silent approval."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")

    _ = staff
    a = {"id": _pending_before_the_lists(seeded, _add_office_payload(specialty="Cardiolgy"))}
    b = {"id": _pending_before_the_lists(
        seeded, _add_office_payload(provider_name="Another Cardio Site", specialty="Cardiolgy"))}

    client.post(f"/change-requests/{a['id']}/approve",
                json={"remap": {"specialty": "Cardiology"}}, headers=steward)

    rows = client.get("/change-requests", params={"status": "all"}, headers=steward).json()
    row_b = next(r for r in rows if r["id"] == b["id"])
    assert ("specialty", "Cardiolgy") in {(n["kind"], n["value"]) for n in row_b["new_values"]}


def test_new_value_reports_other_pending_requests_proposing_it(client, seeded):
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")

    client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(specialty="Sleep Medicine"),
    }, headers=staff)
    b = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": _add_office_payload(provider_name="Second Sleep Site", specialty="Sleep Medicine"),
    }, headers=staff).json()

    rows = client.get("/change-requests", params={"status": "all"}, headers=steward).json()
    row_b = next(r for r in rows if r["id"] == b["id"])
    spec = next(n for n in row_b["new_values"] if n["kind"] == "specialty")
    assert spec["also_pending"] == 1


def test_remap_cannot_smuggle_an_invalid_insurance_status(client, seeded):
    """Submit validates that non-field payload keys carry a real Status. Remap
    must apply the same rule -- otherwise it is a hole in a check the codebase
    already decided was necessary."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")

    cr = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": {**_add_office_payload(), "Ashcombe Health": "accepted"},
    }, headers=staff).json()

    resp = client.post(f"/change-requests/{cr['id']}/approve",
                       json={"remap": {"Ashcombe Health": "definitely-not-a-status"}}, headers=steward)
    assert resp.status_code == 400, f"expected rejection, got {resp.status_code}: {resp.text[:200]}"

    # And the request must be left untouched, not half-applied.
    rows = client.get("/change-requests", params={"status": "all"}, headers=steward).json()
    still = next(r for r in rows if r["id"] == cr["id"])
    assert still["status"] == "Pending"
    assert still["payload"]["Ashcombe Health"] == "accepted"


def test_remap_cannot_introduce_payload_keys_that_were_not_submitted(client, seeded):
    """Remap corrects values; it must not be a way to add fields the submitter
    never proposed."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    cr = client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(),
    }, headers=staff).json()

    client.post(f"/change-requests/{cr['id']}/approve",
                json={"remap": {"notes": "injected", "phone": "555"}}, headers=steward)

    rows = client.get("/change-requests", params={"status": "all"}, headers=steward).json()
    done = next(r for r in rows if r["id"] == cr["id"])
    assert "notes" not in done["payload"]
    assert "phone" not in done["payload"]


def _sibling_ids(seeded):
    return [seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id]


def test_bulk_update_applies_to_every_listed_office(client, seeded):
    staff, steward = auth_headers("staff@example.org"), auth_headers("steward@example.org")
    ids = _sibling_ids(seeded)

    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids,
        "payload": {"fax": "262-555-0199"}, "changes_summary": "Fax across all sites",
    }, headers=staff).json()
    assert cr["office_ids"] == ids

    assert client.post(f"/change-requests/{cr['id']}/approve", headers=steward).status_code == 200

    offices = client.get("/offices", params={"specialty": "cardiology"}, headers=staff).json()
    for o in offices:
        if o["id"] in ids:
            assert o["fax"] == "262-555-0199"


def test_bulk_update_reports_the_per_office_effect_including_no_ops(client, seeded):
    """A steward approving across many sites needs to see which ones it moves."""
    staff, steward = auth_headers("staff@example.org"), auth_headers("steward@example.org")
    ids = _sibling_ids(seeded)

    # Give one office the target value already, so it becomes a genuine no-op.
    first = client.post("/change-requests", json={
        "change_type": "update", "office_id": ids[0], "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()
    client.post(f"/change-requests/{first['id']}/approve", headers=steward)

    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids, "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()

    by_id = {a["id"]: a for a in cr["affected"]}
    assert len(by_id) == 2
    assert by_id[ids[0]]["changes"] == []          # already correct
    assert by_id[ids[1]]["changes"][0]["field"] == "fax"
    assert by_id[ids[1]]["changes"][0]["after"] == "262-555-0199"


def test_bulk_update_refuses_another_orgs_office(client, db_session, seeded):
    other = Organization(name="Other", slug="other-org-bulk")
    db_session.add(other)
    db_session.flush()
    theirs = Office(org_id=other.id, provider_name="Their Clinic", specialty="Cardiology")
    db_session.add(theirs)
    db_session.commit()

    resp = client.post("/change-requests", json={
        "change_type": "bulk_update",
        "office_ids": [_sibling_ids(seeded)[0], theirs.id],
        "payload": {"fax": "262-555-0199"},
    }, headers=auth_headers("staff@example.org"))
    # Refused outright, not silently narrowed to the offices the caller owns.
    assert resp.status_code == 404


def test_bulk_update_enforces_the_cap_server_side(client, seeded):
    resp = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": list(range(1, 200)),
        "payload": {"fax": "x"},
    }, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 400
    assert "at most" in resp.json()["detail"]


def test_bulk_update_requires_at_least_one_office(client, seeded):
    resp = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": [], "payload": {"fax": "x"},
    }, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 400


def test_bulk_update_is_all_or_nothing_if_an_office_vanishes(client, db_session, seeded):
    staff, steward = auth_headers("staff@example.org"), auth_headers("steward@example.org")
    ids = _sibling_ids(seeded)
    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids, "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()

    # FKs are enforced, so the office's status rows have to go before it can.
    # The bulk request itself keeps the stale id: office_ids is JSON, not a FK.
    db_session.query(OfficeInsuranceStatus).filter_by(office_id=ids[1]).delete()
    db_session.query(Office).filter(Office.id == ids[1]).delete()
    db_session.commit()

    resp = client.post(f"/change-requests/{cr['id']}/approve", headers=steward)
    assert resp.status_code == 404
    # The surviving office must not have been half-updated.
    survivor = client.get(f"/offices/{ids[0]}", headers=staff).json()
    assert survivor["fax"] != "262-555-0199"


# ---------------------------------------------------------- offices field ---
# Every change request -- pending or decided -- carries the offices
# it covers, named rather than left as bare ids. A bulk edit is one practice's
# sites, so this is what lets the review queue and the directory trail show the
# practice rather than a count.


def test_bulk_update_pending_request_carries_office_refs(client, seeded):
    """Each office in `offices` carries its own provider_name and location."""
    staff = auth_headers("staff@example.org")
    ids = _sibling_ids(seeded)

    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids,
        "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()

    by_id = {o["id"]: o for o in cr["offices"]}
    assert set(by_id) == set(ids)
    pdvc, new_berlin = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    assert by_id[pdvc.id]["provider_name"] == "Dunholt Cardiology"
    assert by_id[pdvc.id]["location"] == "Waukesha"
    assert by_id[new_berlin.id]["provider_name"] == "Rivenmoor Cardio"
    assert by_id[new_berlin.id]["location"] == "New Berlin"


def test_bulk_update_approved_request_still_carries_office_refs(client, seeded):
    """Decided is not a reason to stop naming what the request covers."""
    staff, steward = auth_headers("staff@example.org"), auth_headers("steward@example.org")
    ids = _sibling_ids(seeded)

    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids,
        "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()
    approved = client.post(f"/change-requests/{cr['id']}/approve", headers=steward).json()

    by_id = {o["id"]: o for o in approved["offices"]}
    assert set(by_id) == set(ids)
    pdvc, cranston = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    assert by_id[pdvc.id]["provider_name"] == "Dunholt Cardiology"
    assert by_id[cranston.id]["provider_name"] == "Rivenmoor Cardio"


def test_update_request_carries_exactly_one_office(client, seeded):
    staff = auth_headers("staff@example.org")
    office = seeded["offices"]["cardio_pdvc"]

    cr = client.post("/change-requests", json={
        "change_type": "update", "office_id": office.id, "payload": {"fax": "262-555-0199"},
    }, headers=staff).json()

    assert len(cr["offices"]) == 1
    assert cr["offices"][0]["id"] == office.id
    assert cr["offices"][0]["provider_name"] == "Dunholt Cardiology"


def test_pending_add_office_carries_no_offices_yet(client, seeded):
    """Nothing exists yet to name -- the office is only created on approval."""
    resp = client.post("/change-requests", json={
        "change_type": "add_office", "payload": _add_office_payload(),
    }, headers=auth_headers("staff@example.org"))
    assert resp.json()["offices"] == []


# ------------------------------------------------------------ add_offices ---
# One practice opening several sites at once. Everything but the town is shared,
# which is what made entering them one wizard-run at a time tedious.


def _bundle(**overrides):
    payload = {
        "provider_name": "Orrisvale Physical Therapy",
        "specialty": "Physical Therapy",
        "phone": "(262) 555-0150",
        "locations": [
            {"location": "Warwick", "region": "Kent County"},
            {"location": "Cranston", "region": "Providence County"},
            {"location": "Tiverton", "region": "Newport County"},
        ],
    }
    payload.update(overrides)
    return {"change_type": "add_offices", "payload": payload,
            "changes_summary": "New practice with 3 locations"}


def test_add_offices_creates_one_office_per_location_on_approval(client, seeded):
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")

    created = client.post("/change-requests", json=_bundle(), headers=staff)
    assert created.status_code == 201
    cr = created.json()
    assert cr["change_type"] == "add_offices"

    approved = client.post(f"/change-requests/{cr['id']}/approve", headers=steward)
    assert approved.status_code == 200
    assert approved.json()["status"] == "Approved"
    # The request records every office it made, not just the first.
    assert len(approved.json()["office_ids"]) == 3

    rows = client.get("/offices", params={"name": "Orrisvale"}, headers=staff).json()
    assert len(rows) == 3
    # The name is shared and the town is what differs -- which is how every
    # multi-site practice already in the directory is represented.
    assert {o["provider_name"] for o in rows} == {"Orrisvale Physical Therapy"}
    assert {o["location"] for o in rows} == {"Warwick", "Cranston", "Tiverton"}
    # Shared fields land on all of them.
    assert {o["specialty"] for o in rows} == {"Physical Therapy"}
    # Typed with brackets, stored canonical (app/phone.py).
    assert {o["phone"] for o in rows} == {"262-555-0150"}
    assert {o["region"] for o in rows} == {"Kent County", "Providence County", "Newport County"}


def test_add_offices_applies_shared_insurance_to_every_site(client, seeded):
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    cr = client.post("/change-requests", json=_bundle(**{"Ashcombe Health": "accepted"}), headers=staff).json()
    client.post(f"/change-requests/{cr['id']}/approve", headers=steward)

    rows = client.get("/offices", params={"name": "Orrisvale"}, headers=staff).json()
    assert len(rows) == 3
    assert all(o["insurance"].get("Ashcombe Health") == "accepted" for o in rows), \
        "answering a plan once should answer it for every site"


def test_add_offices_reports_each_new_town_separately(client, seeded):
    """Every new town has to reach review. Reading only payload["location"]
    would let a multi-site request introduce them all unchecked."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    # Names the geography reference does not hold, so each is new.
    client.post("/change-requests", json=_bundle(locations=[
        {"location": "Synthetic Hamlet", "region": "Kent County"},
        {"location": "Cranston", "region": "Providence County"},
        {"location": "Synthetic Vale", "region": "Newport County"},
    ]), headers=staff)

    pending = client.get("/change-requests", headers=steward).json()
    new_values = pending[0]["new_values"]
    towns = {v["value"] for v in new_values if v["kind"] == "location"}
    assert "Synthetic Hamlet" in towns and "Synthetic Vale" in towns
    assert "Cranston" not in towns, "an existing town is not a new value"
    # Addressable per site, so one can be corrected without the others.
    assert all("." in v["field"] for v in new_values if v["kind"] == "location")
    # The site list must never be mistaken for an insurance plan name.
    assert "locations" not in {v["value"] for v in new_values}


def test_steward_can_remap_one_town_without_rejecting_the_bundle(client, seeded):
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    cr = client.post("/change-requests", json=_bundle(locations=[
        {"location": "Warwick", "region": "Kent County"},
        {"location": "Cranstonn", "region": "Providence County"},  # typo
    ]), headers=staff).json()

    pending = client.get("/change-requests", headers=steward).json()[0]
    typo = next(v for v in pending["new_values"] if v["value"] == "Cranstonn")

    resp = client.post(f"/change-requests/{cr['id']}/approve",
                       json={"remap": {typo["field"]: "Cranston"}}, headers=steward)
    assert resp.status_code == 200

    rows = client.get("/offices", params={"name": "Orrisvale"}, headers=staff).json()
    assert {o["location"] for o in rows} == {"Warwick", "Cranston"}, \
        "the correction applies to that site only and the rest still go through"


def test_remap_of_a_site_town_refuses_a_synthetic_match(client, seeded):
    """A remap value is judged exactly
    as submit would have judged it. Approve's own door
    check must not judge only `remap["notes"]`/`remap["reason"]`: a correction
    to a site's town or region (`locations.<i>.location`) is judged too,
    the same as submit's own check."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    cr = client.post("/change-requests", json=_bundle(locations=[
        {"location": "Warwick", "region": "Kent County"},
        {"location": "Cranstonn", "region": "Providence County"},  # typo
    ]), headers=staff).json()

    pending = client.get("/change-requests", headers=steward).json()[0]
    typo = next(v for v in pending["new_values"] if v["value"] == "Cranstonn")

    resp = client.post(
        f"/change-requests/{cr['id']}/approve",
        json={"remap": {typo["field"]: "SYNTHETIC member ID TEST0000"}},
        headers=steward,
    )
    assert resp.status_code == 422, resp.text
    assert "SYNTHETIC" not in resp.text


def test_add_offices_rejects_malformed_site_lists(client, seeded):
    staff = auth_headers("staff@example.org")

    def status(**overrides):
        return client.post("/change-requests", json=_bundle(**overrides), headers=staff).status_code

    assert status(locations=[]) == 400
    assert status(locations=[{"region": "Kent County"}]) == 400, "a site needs a town"
    assert status(locations=[{"location": "Warwick"}, {"location": "warwick"}]) == 400, \
        "the same town twice would create two indistinguishable records"
    assert status(provider_name="  ") == 400
    assert status(locations=[{"location": f"Town {i}"} for i in range(51)]) == 400


def test_add_offices_writes_no_location_mappings_and_stays_findable(client, seeded, db_session):
    """Approving a text-only multi-site request writes no
    town-to-region rows; each site keeps its text and region and stays
    findable by them until the engine files it."""
    from app.models import LocationMapping
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    cr = client.post("/change-requests", json=_bundle(), headers=staff).json()
    client.post(f"/change-requests/{cr['id']}/approve", headers=steward)

    towns = {t for (t,) in db_session.query(LocationMapping.town)
             .filter(LocationMapping.org_id == seeded["org"].id)}
    assert not ({"Warwick", "Tiverton"} & towns)

    # And the offices are reachable through the filter those rows drive.
    found = client.get("/offices", params={"locations": "Kent County"}, headers=staff).json()
    assert "Orrisvale Physical Therapy" in {o["provider_name"] for o in found}


def test_add_offices_requires_staff_and_is_tenant_scoped(client, seeded):
    assert client.post("/change-requests", json=_bundle(),
                       headers=auth_headers("lite@example.org")).status_code == 403


# --------------------------------------------------- who submitted / reviewed ---


def test_queue_names_the_submitter_and_reviewer_rather_than_their_ids(client, seeded):
    """The "By" column showed a raw UUID, which names nobody -- the client has
    no user directory to resolve an id against."""
    staff = auth_headers("staff@example.org")
    steward = auth_headers("steward@example.org")
    office_id = seeded["offices"]["cardio_pdvc"].id

    created = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "(262) 555-0111"},
    }, headers=staff).json()
    assert created["submitted_by"] == "staff"

    listed = client.get("/change-requests", headers=steward).json()[0]
    assert listed["submitted_by"] == "staff"
    assert listed["submitted_by"] != seeded["users"]["staff"].id

    approved = client.post(f"/change-requests/{created['id']}/approve", headers=steward).json()
    assert approved["submitted_by"] == "staff"
    assert approved["processed_by"] == "steward"

    mine = client.get("/change-requests/mine", headers=staff).json()[0]
    assert mine["submitted_by"] == "staff"


def test_display_name_wins_over_username_when_one_is_set(client, seeded, db_session):
    """Same rule serialize_office already uses for verified_by."""
    seeded["users"]["staff"].display_name = "J. Rivera"
    db_session.commit()

    client.post("/change-requests", json={
        "change_type": "update", "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"phone": "(262) 555-0112"},
    }, headers=auth_headers("staff@example.org"))

    listed = client.get("/change-requests", headers=auth_headers("steward@example.org")).json()[0]
    assert listed["submitted_by"] == "J. Rivera"


def test_unprocessed_request_reports_no_reviewer(client, seeded):
    client.post("/change-requests", json={
        "change_type": "update", "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"phone": "(262) 555-0113"},
    }, headers=auth_headers("staff@example.org"))
    listed = client.get("/change-requests", headers=auth_headers("steward@example.org")).json()[0]
    assert listed["processed_by"] is None


# --- new_values._suggest's cost -----------------------
#
# `_suggest` runs `SequenceMatcher` against every name in the org's
# vocabulary, so its cost is (probe length) x (vocabulary size). A pending
# value near MAX_PAYLOAD_CHARS (about 90k characters) measured 14s against
# 300 synthetic towns, and every listing that reports
# the request pays it on every read. Capped by length before scoring.

def test_suggest_skips_scoring_past_the_length_cap():
    from app.new_values import MAX_SUGGEST_VALUE_LEN, _suggest

    pool = {"Columbus", "Milwaukee", "Minneapolis"}
    long_value = "Milwauke" + "e" * (MAX_SUGGEST_VALUE_LEN + 1)
    assert _suggest(long_value, pool) == []


def test_suggest_still_works_under_the_length_cap():
    from app.new_values import _suggest

    pool = {"Columbus", "Milwaukee", "Minneapolis"}
    assert _suggest("Milwakee", pool) and _suggest("Milwakee", pool)[0]["value"] == "Milwaukee"


def test_new_values_in_reports_no_suggestions_for_an_over_length_town(client, seeded):
    """Route-level pin: a pending value long enough to matter for
    `_suggest`'s cost still lists (no 500, no timeout-shaped hang), and
    carries no `suggestions` for that field."""
    from app.new_values import MAX_SUGGEST_VALUE_LEN

    long_town = "S" * (MAX_SUGGEST_VALUE_LEN + 1)
    resp = client.post(
        "/change-requests",
        json={
            "change_type": "update", "office_id": seeded["offices"]["cardio_pdvc"].id,
            "payload": {"location": long_town},
        },
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 201, resp.text
    entry = next(nv for nv in resp.json()["new_values"] if nv["field"] == "location")
    assert entry["suggestions"] == []


# --- A stored non-string reason/notes must refuse at approval, never crash it.
# Parametrized over both closure fields, both non-string shapes, and both the
# plain and the remap approval paths, since `_validate_closure_payload` is
# reached from submit and from a remap that actually runs.

@pytest.mark.parametrize("field", ["reason", "notes"])
@pytest.mark.parametrize("bad_value", [["office hours 8-5"], {"office hours": "8-5"}], ids=["list", "dict"])
def test_approval_refuses_a_stored_non_string_closure_field_instead_of_crashing(
    client, seeded, db_session, field, bad_value,
):
    from app.models import ChangeRequest, OfficeClosure

    office = seeded["offices"]["cardio_pdvc"]
    payload = {"reason": "Practice retired", "closed_on": "2020-01-01"}
    payload[field] = bad_value
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="close_office", office_id=office.id, payload=payload,
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()

    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert "office hours" not in resp.text
    assert field in resp.json()["detail"]
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).filter_by(office_id=office.id).count() == 0


@pytest.mark.parametrize("bad_value", [["office hours 8-5"], {"office hours": "8-5"}], ids=["list", "dict"])
def test_remap_approval_refuses_a_stored_non_string_closure_reason_left_untouched(
    client, seeded, db_session, bad_value,
):
    """The remap half: `_validate_closure_payload` is called on the merged
    payload whether or not the remap touched the bad field itself, so a
    correction to `closed_on` alone still catches a `reason` that was never
    remapped."""
    from app.models import ChangeRequest, OfficeClosure

    office = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="close_office", office_id=office.id,
        payload={"reason": bad_value, "closed_on": "2020-01-01"},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()

    resp = client.post(
        f"/change-requests/{cr.id}/approve",
        json={"remap": {"closed_on": "2020-02-02"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert "office hours" not in resp.text
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).filter_by(office_id=office.id).count() == 0


# --- The approval
# backstop enforces the field's own schema max on a value that was never
# touched by a remap at all -- the ordinary, no-correction approval.

def test_approval_refuses_a_stored_notes_value_past_the_field_max_with_no_remap(
    client, seeded, db_session,
):
    from app.models import ChangeRequest
    from app.schemas import MAX_OFFICE_NOTES

    office = seeded["offices"]["cardio_pdvc"]
    over_long = "S" * (MAX_OFFICE_NOTES + 1)
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id, payload={"notes": over_long},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()

    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "notes is too long"
    assert "S" * 100 not in resp.text
    db_session.expire_all()
    assert db_session.get(Office, office.id).notes != over_long


def test_approval_refuses_a_stored_closure_reason_past_the_field_max_with_no_remap(
    client, seeded, db_session,
):
    from app.models import ChangeRequest, OfficeClosure
    from app.schemas import MAX_CLOSURE_REASON

    office = seeded["offices"]["cardio_pdvc"]
    over_long = "S" * (MAX_CLOSURE_REASON + 1)
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="close_office", office_id=office.id,
        payload={"reason": over_long, "closed_on": "2020-01-01"},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()

    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "reason is too long"
    assert "S" * 100 not in resp.text
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is False
    assert db_session.query(OfficeClosure).filter_by(office_id=office.id).count() == 0


def test_approval_still_accepts_a_stored_notes_value_at_the_field_max(client, seeded, db_session):
    """Control: the ceiling itself still approves -- this is a max, not an
    off-by-one trap."""
    from app.models import ChangeRequest
    from app.schemas import MAX_OFFICE_NOTES

    office = seeded["offices"]["cardio_pdvc"]
    at_limit = "S" * MAX_OFFICE_NOTES
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id, payload={"notes": at_limit},
        changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()

    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, office.id).notes == at_limit
