"""The patient-information check on the short typed fields: names, a website, a booking delay, display names,
saved filters, display preferences, area and custom-column names, catalog names, a ticket's technical details,
and the office fields of a change request's payload.

Each field is read with its own rules (`phi_guard.OFFICE_FIELD_RULES`, `phi_guard.GUARDED_SHORT_COLUMNS`): a
name with the identifier rules, a website with the web-address rules, a booking delay with all five. A refusal is
the usual 422 `phi_refused`; ordinary names that only look like a marker still save. The ORM flush guard and the
daily sweep read the same columns.

Every value here is synthetic. Office names come from the invented names in sample-data/offices.json.
"""
import pytest
from sqlalchemy.orm import Session

from app import phi, phi_guard, phi_sweep
from app.models import (
    ChangeRequest,
    CustomColumn,
    Notification,
    Office,
    Region,
    SavedFilter,
    SupportTicket,
    UsageEvent,
    User,
)

from .conftest import _core_insert, auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")

SSN = "SYNTHETIC SSN 000-00-0000"
DOB = "SYNTHETIC DOB 01/01/1900"
MRN = "SYNTHETIC MRN TEST0000"
MEMBER = "SYNTHETIC member ID TEST0000"
NAMED = "SYNTHETIC patient Zzsynthetic waiting 3 weeks"

# Names and addresses that carry a marker word or a date shape and must still save in a name field.
ORDINARY_NAMES = [
    "Patient First Urgent Care",
    "Patient First Care Center of Bellwyn",
    "Bellwyn Patient Care Partners",
    "Pt. Sablemoor Family Medicine",
    "Client Services at Vesperfield Neurology Care Center",
    "Pebblemere Dermatology, Suite 01/02/1980",
    "Greywick Family Medicine Unit 12-31-1999",
]
ORDINARY_WEBSITES = [
    "https://example.org/123456789",
    "https://bellwyn-cardiology.example/insurance#plans",
    "https://example.org/locations/12-31-1999/suite-201",
    "https://example.org/member#join",
]


def _refused(resp, rule: str | None = None) -> None:
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"][0]
    assert detail["type"] == "phi_refused"
    if rule is not None:
        assert rule in detail["rules"]
    # Never the text.
    assert "SYNTHETIC" not in resp.text and "0000" not in resp.text and "1900" not in resp.text


def _office_id(seeded) -> int:
    return seeded["offices"]["cardio_pdvc"].id


# --- the rules each field reads with --------------------------------------------------------------


def test_name_and_web_address_rules_leave_out_what_misfires_on_names():
    assert phi_guard.NAME_RULES == ("ssn", "dob", "mrn", "member-id")
    assert phi_guard.WEB_ADDRESS_RULES == ("ssn", "dob", "mrn")
    assert phi_guard.PROSE_RULES == phi.RULE_NAMES
    assert phi_guard.OFFICE_FIELD_RULES["booking_delay"] == phi.RULE_NAMES
    assert phi_guard.OFFICE_FIELD_RULES["notes"] == phi.RULE_NAMES
    assert phi_guard.OFFICE_FIELD_RULES["provider_name"] == phi_guard.NAME_RULES
    assert phi_guard.OFFICE_FIELD_RULES["website"] == phi_guard.WEB_ADDRESS_RULES


@pytest.mark.parametrize("name", ORDINARY_NAMES)
def test_ordinary_names_pass_the_name_rules(name):
    assert phi.detect(name, phi_guard.NAME_RULES) == []


@pytest.mark.parametrize("url", ORDINARY_WEBSITES)
def test_ordinary_web_addresses_pass_the_web_address_rules(url):
    assert phi.detect(url, phi_guard.WEB_ADDRESS_RULES) == []


def test_detect_reads_only_the_named_rules():
    text = f"{SSN} {NAMED}"
    assert [f.rule for f in phi.detect(text)] == ["ssn", "patient-name"]
    assert [f.rule for f in phi.detect(text, phi_guard.NAME_RULES)] == ["ssn"]
    assert [f.rule for f in phi.detect("x" * (phi.MAX_INPUT_CODEPOINTS + 1), ("ssn",))] == ["too_long"]


# --- offices: direct edit and create ------------------------------------------------------------------


@pytest.mark.parametrize("field,value,rule", [
    ("provider_name", f"Bellwyn Cardiology {SSN}", "ssn"),
    ("provider_name", f"Bellwyn Cardiology {DOB}", "dob"),
    ("booking_delay", NAMED, "patient-name"),
    ("booking_delay", f"3 weeks, {MEMBER}", "member-id"),
    ("website", f"https://example.org/{MRN.replace(' ', '-')}", "mrn"),
    ("website", "https://example.org/a?ssn=000-00-0000", "ssn"),
    ("phone", "000-00-0000", "ssn"),
    ("location", f"Bellwyn {DOB}", "dob"),
    ("specialty", f"Cardiology {SSN}", "ssn"),
])
def test_patch_office_refuses_a_typed_field(client, db_session, seeded, field, value, rule):
    office_id = _office_id(seeded)
    before = db_session.get(Office, office_id)
    stored = getattr(before, field)
    resp = client.patch(f"/offices/{office_id}", json={field: value}, headers=STEWARD)
    _refused(resp, rule)
    db_session.expire_all()
    assert getattr(db_session.get(Office, office_id), field) == stored


def test_patch_office_refuses_specialties_list_names(client, seeded):
    resp = client.patch(f"/offices/{_office_id(seeded)}", json={"specialties": ["Cardiology", f"X {SSN}"]},
                        headers=STEWARD)
    _refused(resp, "ssn")


@pytest.mark.parametrize("name", ORDINARY_NAMES)
def test_patch_office_saves_an_ordinary_name(client, db_session, seeded, name):
    resp = client.patch(f"/offices/{_office_id(seeded)}", json={"provider_name": name}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, _office_id(seeded)).provider_name == name


@pytest.mark.parametrize("url", ORDINARY_WEBSITES)
def test_patch_office_saves_an_ordinary_website(client, seeded, url):
    resp = client.patch(f"/offices/{_office_id(seeded)}", json={"website": url}, headers=STEWARD)
    assert resp.status_code == 200, resp.text


def test_patch_office_saves_an_ordinary_booking_delay(client, seeded):
    for text in ("Patient Portal requests: 2-3 weeks", "New patients 4 weeks; Patient First Care Center referrals 1 week"):
        resp = client.patch(f"/offices/{_office_id(seeded)}", json={"booking_delay": text}, headers=STEWARD)
        assert resp.status_code == 200, resp.text


def test_patch_office_resending_a_stored_value_passes(client, db_session, seeded):
    """A value the office already holds is not refused when a client sends it back unchanged; the sweep, not
    the door, clears a stored value."""
    office_id = _office_id(seeded)
    db_session.query(Office).filter(Office.id == office_id).update(
        {"booking_delay": NAMED}, synchronize_session=False)
    db_session.commit()
    resp = client.patch(f"/offices/{office_id}", json={"booking_delay": NAMED, "phone": "262-555-0100"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("field,value", [
    ("provider_name", f"Bellwyn Cardiology {SSN}"),
    ("booking_delay", NAMED),
    ("website", "https://example.org/dob-01-01-1900?dob=01/01/1900"),
])
def test_create_office_refuses_a_typed_field(client, db_session, field, value):
    body = {"provider_name": "Bellwyn Cardiology", "specialty": "Cardiology", field: value}
    before = db_session.query(Office).count()
    _refused(client.post("/offices", json=body, headers=STEWARD))
    assert db_session.query(Office).count() == before


def test_create_office_saves_an_ordinary_name(client):
    resp = client.post("/offices", json={"provider_name": "Pt. Sablemoor Family Medicine", "specialty": "Family Medicine"},
                       headers=STEWARD)
    assert resp.status_code == 201, resp.text


# --- change requests ----------------------------------------------------------------------------------


@pytest.mark.parametrize("field,value,rule", [
    ("booking_delay", NAMED, "patient-name"),
    ("provider_name", f"Bellwyn Cardiology {SSN}", "ssn"),
    ("website", "https://example.org/?dob=01/01/1900&born=01/01/1900", "dob"),
    ("phone", "000-00-0000", "ssn"),
])
def test_change_request_payload_office_fields_are_read(client, db_session, seeded, field, value, rule):
    before = db_session.query(ChangeRequest).count()
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": _office_id(seeded), "payload": {field: value}}, headers=STAFF)
    _refused(resp, rule)
    assert db_session.query(ChangeRequest).count() == before


@pytest.mark.parametrize("payload", [
    {"provider_name": "Pt. Sablemoor Family Medicine"},
    {"website": "https://bellwyn-cardiology.example/insurance#plans"},
    {"booking_delay": "Patient Portal requests: 2-3 weeks"},
])
def test_change_request_payload_ordinary_office_fields_save(client, seeded, payload):
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": _office_id(seeded), "payload": payload}, headers=STAFF)
    assert resp.status_code == 201, resp.text


def test_change_request_remap_reads_office_fields(client, seeded):
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": _office_id(seeded), "payload": {"booking_delay": "2 weeks"}},
        headers=STAFF)
    assert resp.status_code == 201, resp.text
    resp = client.post(f"/change-requests/{resp.json()['id']}/approve",
                       json={"remap": {"booking_delay": NAMED}}, headers=STEWARD)
    _refused(resp, "patient-name")


# --- people, saved filters, catalog names ---------------------------------------------------------------


def test_me_display_name_and_ui_prefs_are_read(client, db_session, seeded):
    _refused(client.patch("/me", json={"display_name": f"Staff {SSN}"}, headers=STAFF), "ssn")
    _refused(client.patch("/me", json={"ui_prefs": {"search_columns": ["phone", DOB]}}, headers=STAFF), "dob")
    _refused(client.patch("/me", json={"ui_prefs": {MRN: True}}, headers=STAFF), "mrn")
    ok = client.patch("/me", json={"display_name": "Pat Client", "ui_prefs": {"search_columns": ["phone"]}},
                      headers=STAFF)
    assert ok.status_code == 200, ok.text


def test_users_display_name_and_username_are_read(client, db_session, seeded):
    _refused(client.post("/users", json={"username": "newperson", "display_name": f"New {DOB}"}, headers=OWNER),
             "dob")
    _refused(client.post("/users", json={"username": "000-00-0000", "display_name": "New"}, headers=OWNER), "ssn")
    staff_id = seeded["users"]["staff"].id
    _refused(client.patch(f"/users/{staff_id}", json={"display_name": f"Staff {MEMBER}"}, headers=OWNER),
             "member-id")
    ok = client.patch(f"/users/{staff_id}", json={"display_name": "Patient Access Lead"}, headers=OWNER)
    assert ok.status_code == 200, ok.text


def test_saved_filter_name_and_filters_are_read(client, db_session, seeded):
    _refused(client.post("/saved-filters", json={"name": f"List {SSN}", "filters": {}}, headers=STAFF), "ssn")
    _refused(client.post("/saved-filters", json={"name": "List", "filters": {"q": MRN}}, headers=STAFF), "mrn")
    saved = client.post("/saved-filters", json={"name": "Pt. Sablemoor sites", "filters": {"q": "Patient First"}},
                        headers=STAFF)
    assert saved.status_code == 201, saved.text
    sid = saved.json()["id"]
    _refused(client.patch(f"/saved-filters/{sid}", json={"name": f"List {DOB}"}, headers=STAFF), "dob")
    _refused(client.patch(f"/saved-filters/{sid}", json={"filters": {"q": [MEMBER]}}, headers=STAFF), "member-id")
    assert db_session.query(SavedFilter).count() == 1


def test_area_custom_column_and_insurance_plan_names_are_read(client, db_session, seeded):
    _refused(client.post("/catalog/areas", json={"name": f"Area {SSN}", "towns": []}, headers=STEWARD), "ssn")
    _refused(client.post("/catalog/custom-columns", json={"name": f"Col {DOB}"}, headers=STEWARD), "dob")
    _refused(client.post("/catalog/insurance-plans", json={"name": f"Plan {MRN}"}, headers=STEWARD), "mrn")
    assert db_session.query(Region).count() == 0
    assert db_session.query(CustomColumn).count() == 0
    ok = client.post("/catalog/custom-columns", json={"name": "Patient Portal link"}, headers=STEWARD)
    assert ok.status_code in (200, 201), ok.text


def test_area_rename_is_read(client, db_session, seeded):
    area = client.post("/catalog/areas", json={"name": "Bellwyn County", "towns": []}, headers=STEWARD)
    assert area.status_code in (200, 201), area.text
    resp = client.patch(f"/catalog/areas/{area.json()['id']}", json={"name": f"Bellwyn {SSN}"}, headers=STEWARD)
    _refused(resp, "ssn")


def test_specialty_names_are_read(client, seeded):
    _refused(client.post("/specialties", json={"value": f"Cardiology {SSN}"}, headers=STEWARD), "ssn")
    _refused(client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": f"Cardio {DOB}"},
                          headers=STEWARD), "dob")
    _refused(client.post("/specialties/merge", json={"source_values": ["Cardiology"], "target_value": f"C {MRN}"},
                         headers=STEWARD), "mrn")


def test_ticket_tech_details_are_read(client, db_session, seeded):
    before = db_session.query(SupportTicket).count()
    resp = client.post("/tickets", json={"category": "data_problem", "subject": "Fax wrong", "body": "Please fix",
                                         "tech_details": {"browser": "000-00-0000"}}, headers=STAFF)
    _refused(resp, "ssn")
    assert db_session.query(SupportTicket).count() == before
    ok = client.post("/tickets", json={"category": "data_problem", "subject": "Fax wrong", "body": "Please fix",
                                       "tech_details": {"browser": "Firefox 128.0", "page": "/offices/12"}},
                     headers=STAFF)
    assert ok.status_code == 201, ok.text


# --- the ORM flush guard on the short columns ---------------------------------------------------------


def test_flush_guard_refuses_a_short_column_on_insert_and_update(db_session, seeded):
    org_id = seeded["org"].id
    db_session.add(Office(org_id=org_id, provider_name=f"Bellwyn {SSN}", specialty="Cardiology"))
    with pytest.raises(phi_guard.PhiRefused) as exc:
        db_session.flush()
    assert exc.value.field == "offices.provider_name"
    db_session.rollback()

    user = db_session.get(User, seeded["users"]["staff"].id)
    user.ui_prefs = {"search_columns": [DOB]}
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()

    db_session.add(SavedFilter(user_id=seeded["users"]["staff"].id, name="List", filters={"q": MRN}))
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_flush_guard_reads_each_short_column_with_its_own_rules(db_session, seeded):
    org_id = seeded["org"].id
    db_session.add(Office(org_id=org_id, provider_name="Pt. Sablemoor Family Medicine", specialty="Cardiology",
                          booking_delay="Patient Portal requests 2 weeks"))
    db_session.flush()
    office = db_session.query(Office).filter_by(provider_name="Pt. Sablemoor Family Medicine").one()
    office.booking_delay = NAMED
    with pytest.raises(phi_guard.PhiRefused) as exc:
        db_session.flush()
    assert exc.value.rules == ("patient-name",)
    db_session.rollback()


def test_flush_guard_leaves_an_unchanged_short_column_alone(db_session, seeded):
    office_id = _office_id(seeded)
    db_session.query(Office).filter(Office.id == office_id).update(
        {"provider_name": f"Bellwyn {SSN}"}, synchronize_session=False)
    db_session.commit()
    office = db_session.get(Office, office_id)
    office.phone = "262-555-0100"
    db_session.commit()


# --- the daily sweep ----------------------------------------------------------------------------------


def _short_rows(db: Session, seeded):
    org_id = seeded["org"].id
    office_id = _office_id(seeded)
    staff = seeded["users"]["staff"]
    db.query(Office).filter(Office.id == office_id).update(
        {"provider_name": f"Bellwyn {SSN}", "website": "https://example.org/?dob=01/01/1900",
         "booking_delay": NAMED}, synchronize_session=False)
    db.query(User).filter(User.id == staff.id).update(
        {"display_name": f"Staff {DOB}", "ui_prefs": {"search_columns": ["phone", MRN]}},
        synchronize_session=False)
    saved = _core_insert(db, SavedFilter, user_id=staff.id, name=f"List {MEMBER}",
                         filters={"q": SSN, "pedi_only": True})
    area = _core_insert(db, Region, org_id=org_id, name=f"Area {SSN}", is_active=True)
    column = _core_insert(db, CustomColumn, org_id=org_id, name=f"Col {DOB}")
    clean_area = _core_insert(db, Region, org_id=org_id, name="Pt. Sablemoor County", is_active=True)
    db.commit()
    return {"office_id": office_id, "staff_id": staff.id, "saved": saved.id, "area": area.id,
            "column": column.id, "clean_area": clean_area.id}


def test_sweep_dry_run_counts_the_short_columns(db_session, seeded):
    _short_rows(db_session, seeded)
    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=True)
    for source in ("offices.provider_name", "offices.website", "offices.booking_delay", "users.display_name",
                   "users.ui_prefs", "saved_filters.name", "saved_filters.filters", "regions.name",
                   "custom_columns.name"):
        assert result.cleared[source] == 1, source
    db_session.expire_all()
    assert db_session.get(Office, _office_id(seeded)).booking_delay == NAMED


def test_sweep_clears_the_short_columns(db_session, seeded):
    ids = _short_rows(db_session, seeded)
    result = phi_sweep.run(db_session, org_id=seeded["org"].id)
    assert result.complete
    db_session.expire_all()
    office = db_session.get(Office, ids["office_id"])
    assert office.provider_name == phi_sweep.REMOVED_NAME
    assert office.website == "" and office.booking_delay == ""
    staff = db_session.get(User, ids["staff_id"])
    assert staff.display_name == ""
    assert staff.ui_prefs == {"search_columns": ["phone", ""]}
    saved = db_session.get(SavedFilter, ids["saved"])
    assert saved.name == f"Saved filter {ids['saved']} (name removed)"
    assert saved.filters == {"q": "", "pedi_only": True}
    assert db_session.get(Region, ids["area"]).name == f"Area {ids['area']} (name removed)"
    assert db_session.get(Region, ids["clean_area"]).name == "Pt. Sablemoor County"
    assert db_session.get(CustomColumn, ids["column"]).name == f"Column {ids['column']} (name removed)"

    events = db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
    sources = {e.details["source"] for e in events}
    assert {"offices.provider_name", "users.display_name", "saved_filters.filters", "regions.name"} <= sources
    # The person's own fields tell that person; the shared ones tell the Masters. Never the text.
    notices = db_session.query(Notification).filter(Notification.type == "phi_removed").all()
    assert {n.user_id for n in notices} == {ids["staff_id"], seeded["users"]["owner"].id}
    for n in notices:
        blob = repr(n.payload)
        assert "SYNTHETIC" not in blob and "0000" not in blob and "1900" not in blob

    again = phi_sweep.run(db_session, org_id=seeded["org"].id)
    assert again.total_cleared == 0


def test_sweep_reads_ticket_tech_details(db_session, seeded):
    ticket = _core_insert(db_session, SupportTicket, org_id=seeded["org"].id, user_id=seeded["users"]["staff"].id,
                          category="data_problem", subject="Fax wrong", status="open",
                          tech_details={"browser": "000-00-0000", "screen_w": 1200})
    db_session.commit()
    phi_sweep.run(db_session, org_id=seeded["org"].id)
    db_session.expire_all()
    assert db_session.get(SupportTicket, ticket.id).tech_details == {"browser": "", "screen_w": 1200}


def test_sweep_reads_change_request_office_fields(db_session, seeded):
    org_id = seeded["org"].id
    staff_id = seeded["users"]["staff"].id
    pending = _core_insert(db_session, ChangeRequest, org_id=org_id, office_id=_office_id(seeded),
                           change_type="update", status="Pending", submitted_by=staff_id,
                           payload={"booking_delay": NAMED, "phone": "262-555-0100"})
    adding = _core_insert(db_session, ChangeRequest, org_id=org_id, change_type="add_office", status="Pending",
                          submitted_by=staff_id,
                          payload={"provider_name": f"Bellwyn {SSN}", "specialty": "Cardiology"})
    decided = _core_insert(db_session, ChangeRequest, org_id=org_id, office_id=_office_id(seeded),
                           change_type="update", status="Applied", submitted_by=staff_id,
                           payload={"website": "https://example.org/?dob=01/01/1900"})
    db_session.commit()
    result = phi_sweep.run(db_session, org_id=org_id)
    assert result.cleared["change_requests.payload.booking_delay"] == 1
    assert result.cleared["change_requests.payload.provider_name"] == 1
    assert result.cleared["change_requests.payload.website"] == 1
    db_session.expire_all()
    # Pending: dropped, so approval leaves the office's own value alone.
    assert db_session.get(ChangeRequest, pending.id).payload == {"phone": "262-555-0100"}
    # A proposed office keeps a name to approve under, never the matching one.
    assert db_session.get(ChangeRequest, adding.id).payload["provider_name"] == phi_sweep.REMOVED_NAME
    assert db_session.get(ChangeRequest, decided.id).payload == {"website": ""}
    for n in db_session.query(Notification).filter(Notification.type == "phi_removed").all():
        assert "SYNTHETIC" not in repr(n.payload)


def test_review_screen_labels_the_short_column_removals(client, db_session, seeded):
    _short_rows(db_session, seeded)
    phi_sweep.run(db_session, org_id=seeded["org"].id)
    body = client.get("/phi-review", headers=OWNER).json()
    labels = {r["field_label"] for r in body["removals"]}
    assert {"Office name", "Booking delay", "Website", "Display name", "Display preferences", "Saved filter name",
            "Saved filter", "Area name", "Custom column name"} <= labels


@pytest.mark.parametrize("name", ["patient Jane Doe", "pt. Jane Doe", "client Alvarez"])
def test_prose_and_personal_settings_screen_marked_names(client, seeded, name):
    _refused(client.patch("/me", json={"display_name": name}, headers=STAFF), "patient-name")
    _refused(client.patch("/me", json={"ui_prefs": {"search": [name]}}, headers=STAFF), "patient-name")
    _refused(client.patch(f"/offices/{_office_id(seeded)}", json={"booking_delay": name}, headers=STEWARD),
             "patient-name")


def test_remap_checks_keys_before_storage(client, seeded):
    created = client.post("/change-requests", headers=STAFF, json={
        "change_type": "update", "office_id": _office_id(seeded), "payload": {"booking_delay": "2 weeks"}})
    assert created.status_code == 201
    _refused(client.post(f"/change-requests/{created.json()['id']}/approve", headers=STEWARD,
                         json={"remap": {SSN: "unknown"}}), "ssn")


@pytest.mark.parametrize("payload", [
    {"booking_delay": NAMED}, {"locations": [{"address_line": SSN}]}, {"group_name": DOB},
    {"specialties": [SSN]}, {MRN: "unknown"}, {"other": [{"nested": MEMBER}]},
])
def test_new_and_changed_requests_check_the_whole_tree(db_session, seeded, payload):
    def request(data):
        return ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                             change_type="update", status="Pending", payload=data)

    db_session.add(request(payload))
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()
    row = request({})
    db_session.add(row)
    db_session.flush()
    row.payload = payload
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_nested_payload_cleanup_uses_field_rules_and_fixed_audit_labels(db_session, seeded):
    org_id = seeded["org"].id
    clean_site = {"website": ORDINARY_WEBSITES[1], "location": "Pt. Sablemoor", "address_line": "Suite 01/02/1900"}
    cr = _core_insert(db_session, ChangeRequest, org_id=org_id, submitted_by=seeded["users"]["staff"].id,
                      change_type="add_offices", status="Pending", payload={
                          "locations": [clean_site, {"address_line": SSN, "website": "https://example.org/" + MRN}],
                          "provider_name": "Patient First Urgent Care", "group_name": SSN,
                          "specialties": [MRN], SSN: "unknown", "other": {MRN: True, "clean": [DOB, 1]}})
    db_session.commit()
    preview = phi_sweep.run(db_session, org_id=org_id, dry_run=True)
    assert SSN in cr.payload
    actual = phi_sweep.run(db_session, org_id=org_id)
    assert preview.cleared == actual.cleared
    assert actual.total_cleared == 5
    db_session.refresh(cr)
    assert cr.payload == {"locations": [clean_site, {"address_line": "", "website": ""}],
                          "provider_name": "Patient First Urgent Care", "other": {"clean": ["", 1]}}
    assert "SYNTHETIC" not in repr(actual)
    for event in db_session.query(UsageEvent).filter_by(event_type="phi.swept"):
        assert "SYNTHETIC" not in repr(event.details)
    for notice in db_session.query(Notification).filter_by(type="phi_removed"):
        assert "SYNTHETIC" not in repr(notice.payload)
    assert phi_sweep.run(db_session, org_id=org_id).total_cleared == 0


def test_daily_sweep_covers_all_registered_columns(db_session, seeded):
    result = phi_sweep.run(db_session, org_id=seeded["org"].id, dry_run=True)
    for registry in (phi_guard.GUARDED_COLUMNS, phi_guard.GUARDED_SHORT_COLUMNS):
        for table, columns in registry.items():
            for column in columns:
                assert f"{table}.{column}" in result.scanned
    for key in phi_guard.PAYLOAD_RULES:
        assert f"change_requests.payload.{key}" in result.scanned


def test_sweep_cleans_catalog_and_office_fields_only_in_requested_clinic(db_session, seeded):
    from app.models import InsurancePlan, Organization, Specialty, Subspecialty, Tag

    org_id = seeded["org"].id
    other = Organization(name="Bellwyn", slug="bellwyn")
    db_session.add(other)
    db_session.flush()
    untouched = _core_insert(db_session, Office, org_id=other.id, provider_name=SSN)
    office = db_session.get(Office, _office_id(seeded))
    fields = ("specialty", "subspecialty", "phone", "fax", "region", "location", "address_line")
    before = office.touched_fields
    db_session.execute(Office.__table__.update().where(Office.id == office.id).values(dict.fromkeys(fields, SSN)))
    rows = [_core_insert(db_session, model, org_id=org_id, name=MRN)
            for model in (InsurancePlan, Specialty, Subspecialty)]
    rows.append(_core_insert(db_session, Tag, org_id=org_id, tag_type="subspecialty", name=MRN))
    taken = f"Plan {rows[0].id} (name removed)"
    db_session.add(InsurancePlan(org_id=org_id, name=taken))
    db_session.commit()
    result = phi_sweep.run(db_session, org_id=org_id)
    assert result.total_cleared == len(fields) + len(rows)
    db_session.expire_all()
    assert all(getattr(office, field) == "" for field in fields)
    assert office.touched_fields == before
    assert untouched.provider_name == SSN
    assert rows[0].name != taken
    assert all(row.name and MRN not in row.name for row in rows)


def test_sweep_reports_sign_in_identifiers_without_renaming_accounts(db_session, seeded):
    user = seeded["users"]["staff"]
    address = "000-00-0000@example.org"
    db_session.execute(User.__table__.update().where(User.id == user.id).values(
        username="000-00-0000", email=address, auth_email=address))
    db_session.commit()
    result = phi_sweep.run(db_session, org_id=user.org_id)
    assert result.total_cleared == 0
    for key in ("username", "email", "auth_email"):
        assert result.flagged[f"users.{key}"] == 1
    assert user.email == user.auth_email == address
    assert user.username == "000-00-0000"
    assert "0000" not in repr(result)


@pytest.mark.parametrize("field", ["org", "username", "email", "org_name"])
def test_bootstrap_checks_inputs_before_account_setup(field):
    from app.admin import bootstrap
    from app.admin.common import Refused

    request = bootstrap.Request("bellwyn", "Bellwyn", "synthetic", "synthetic@example.org")
    setattr(request, field, "000-00-0000" + ("@example.org" if field == "email" else ""))
    with pytest.raises(Refused, match="patient details"):
        bootstrap._check(request)


def test_legacy_names_are_omitted_from_reports_and_notifications(client, db_session, seeded):
    from app.models import PersonalNote

    org_id = seeded["org"].id
    staff_id = seeded["users"]["staff"].id
    office_id = _office_id(seeded)
    db_session.execute(Office.__table__.update().where(Office.id == office_id).values(provider_name=SSN))
    db_session.execute(User.__table__.update().where(User.id == staff_id).values(display_name=MRN))
    _core_insert(db_session, PersonalNote, office_id=office_id, user_id=staff_id, text=DOB)
    cr = _core_insert(db_session, ChangeRequest, org_id=org_id, submitted_by=staff_id,
                      change_type="add_office", status="Pending", payload={"provider_name": SSN})
    db_session.commit()
    report = client.get("/phi-review", headers=OWNER)
    assert report.status_code == 200 and "SYNTHETIC" not in report.text
    decision = client.post(f"/change-requests/{cr.id}/reject", json={}, headers=STEWARD)
    assert decision.status_code == 200
    notice = db_session.query(Notification).filter_by(type="change_request_rejected").one()
    assert "SYNTHETIC" not in str(notice.payload)


@pytest.mark.parametrize("query,rule", [
    ("mrn=TEST0000", "mrn"), ("dob=01%2F01%2F1900", "dob"), ("id=000%2D00%2D0000", "ssn"),
])
def test_website_parameters_get_the_same_checks_on_write_and_cleanup(client, db_session, seeded, query, rule):
    office_id = _office_id(seeded)
    url = f"https://example.org/location?{query}"
    _refused(client.patch(f"/offices/{office_id}", json={"website": url}, headers=STEWARD), rule)
    _refused(client.post("/change-requests", json={"change_type": "update", "office_id": office_id,
                                                   "payload": {"website": url}}, headers=STAFF), rule)
    db_session.execute(Office.__table__.update().where(Office.id == office_id).values(website=url))
    db_session.commit()
    result = phi_sweep.run(db_session, org_id=seeded["org"].id)
    assert result.cleared["offices.website"] == 1
    assert db_session.get(Office, office_id).website == ""


# --- ordinary clinic wording after a marker, and names used as keys -----------------------------------------------

DEPARTMENT_PHRASES = [
    "New Patient Appointments 3 weeks",
    "Patient Hotline 262-555-0100, then 2 weeks",
    "Fax 262-555-0199, ask for the Pt Coordinator",
    "Patient Liaison Office, 2nd floor",
    "Patient Records requests by fax only",
]


@pytest.mark.parametrize("text", DEPARTMENT_PHRASES)
def test_department_phrases_after_a_marker_save_as_a_booking_delay(client, seeded, text):
    assert phi.detect(text) == []
    resp = client.patch(f"/offices/{_office_id(seeded)}", json={"booking_delay": text}, headers=STEWARD)
    assert resp.status_code == 200, resp.text


def test_a_surname_after_a_lowercase_marker_is_still_refused(client, seeded):
    _refused(client.patch(f"/offices/{_office_id(seeded)}",
                          json={"booking_delay": "SYNTHETIC note. patient Zzsynthetic called"}, headers=STEWARD),
             "patient-name")


# Ordinary directory text that starts with a patient marker. The name rule must leave every one alone, in a booking
# wait, in office notes and in the daily sweep.
DIRECTORY_TEXT = (
    "New patient: Next available in 3 weeks",
    "Established patient: Same week",
    "Pt. Alder Rd, Suite 2",
    "Pt. Alder Family Medicine",
    "Patient Must call first",
    "New Patient: Please call 262-555-0100 to schedule",
)


@pytest.mark.parametrize("text", DIRECTORY_TEXT)
def test_directory_text_after_a_marker_matches_no_rule(text):
    assert phi.detect(text) == []


@pytest.mark.parametrize("text", DIRECTORY_TEXT)
@pytest.mark.parametrize("field", ["booking_delay", "notes"])
def test_directory_text_after_a_marker_saves(client, seeded, field, text):
    resp = client.patch(f"/offices/{_office_id(seeded)}", json={field: text}, headers=STEWARD)
    assert resp.status_code == 200, resp.text


def test_the_sweep_leaves_directory_text_in_office_notes_alone(db_session, seeded):
    """The sweep clears office notes that match. Ordinary text after a patient marker never does: after a run every
    planted note and booking wait is unchanged, and no event or notice is written."""
    planted = []
    for i, text in enumerate(DIRECTORY_TEXT):
        office = Office(org_id=seeded["org"].id, provider_name=f"Directory Office {i}", specialty="Cardiology",
                        notes=text, booking_delay=text)
        db_session.add(office)
        planted.append(office)
    db_session.commit()
    ids = [office.id for office in planted]

    result = phi_sweep.run(db_session, org_id=seeded["org"].id)
    db_session.expire_all()
    for office_id, text in zip(ids, DIRECTORY_TEXT):
        office = db_session.get(Office, office_id)
        assert (office.notes, office.booking_delay) == (text, text)
    assert result.cleared.get("offices.notes", 0) == 0
    assert result.cleared.get("offices.booking_delay", 0) == 0
    assert result.events_written == 0
    assert result.notices_sent == 0


# A plan name the catalog accepts (the name rules) that the patient-name rule would read as a marker and a name.
MARKER_PLAN = "patient Zzchoice Plan"


def test_a_catalog_plan_name_is_never_refused_as_a_key(client, db_session, seeded):
    """The insurance map's keys, a change request's keys and the daily sweep read a plan name with the name rules,
    the same rules the catalog accepted it under; an SSN-shaped key is still refused."""
    assert phi.detect(MARKER_PLAN) and not phi.detect(MARKER_PLAN, phi_guard.NAME_RULES)
    from app.models import InsurancePlan

    db_session.add(InsurancePlan(org_id=seeded["org"].id, name=MARKER_PLAN))  # the flush guard accepts it
    db_session.commit()
    office_id = _office_id(seeded)
    resp = client.patch(f"/offices/{office_id}", json={"insurance": {MARKER_PLAN: "accepted"}}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    _refused(client.patch(f"/offices/{office_id}", json={"insurance": {SSN: "accepted"}}, headers=STEWARD), "ssn")
    cr = client.post("/change-requests", headers=STAFF, json={
        "change_type": "update", "office_id": office_id, "payload": {MARKER_PLAN: "declined"}})
    assert cr.status_code == 201, cr.text
    result = phi_sweep.run(db_session, org_id=seeded["org"].id)
    row = db_session.get(ChangeRequest, cr.json()["id"])
    db_session.refresh(row)
    assert row.payload == {MARKER_PLAN: "declined"}
    assert result.cleared.get("change_requests.payload", 0) == 0


def test_saved_filter_contents_are_directory_words(client, seeded):
    """A saved search holds office and plan names, so it is read with the name rules: an office name that starts
    with a marker saves, an identifier is still refused."""
    saved = client.post("/saved-filters", headers=STAFF, json={
        "name": "Liaison offices", "filters": {"name": "Patient Liaison Zzoffice", "q": ["pt. Jane Zzclinic"]}})
    assert saved.status_code == 201, saved.text
    _refused(client.post("/saved-filters", json={"name": "List", "filters": {"q": SSN}}, headers=STAFF), "ssn")
