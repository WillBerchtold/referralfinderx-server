"""Change-request approval files the office by the typed town it carries.

A request may carry `town: 'town:<geoid>'` (+ optional `place`) at the top of its payload (update, add_office,
bulk_update) or in each site of an add_offices list. Approval finds or makes the clinic's town by geoid and sets
office.town_id, office.place_alias_id and the location text. A request with text only keeps the text, town_id
NULL, and never adds a towns row or a location_mappings row (ensure_location_mapping writes nothing now). A
steward's review-queue remap may add the typed town to a text request. "New value" flags for towns read the
reference and the clinic's towns, not location_mappings. Synthetic clinic; real Census rows from the reference.
"""
import pytest

from app import geo_write
from app.models import LocationMapping, Office, Town
from app.new_values import ensure_location_mapping, new_values_in

from .conftest import auth_headers
from .geo_rows import (
    BOSTON_MA,
    CRANSTON_RI,
    JAMAICA_PLAIN,
    NARRAGANSETT_RI,
    SOUTH_KINGSTOWN_RI,
    WAKEFIELD_SK,
    WARWICK_RI,
    load_geo,
)

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")


@pytest.fixture()
def geo(db_session, seeded):
    load_geo(db_session)
    db_session.commit()
    return seeded


def _submit(client, body):
    resp = client.post("/change-requests", json=body, headers=STAFF)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _approve(client, cr_id, **json):
    return client.post(f"/change-requests/{cr_id}/approve", json=json or None, headers=STEWARD)


def _org_towns(db_session, org_id):
    return sorted(g or "" for (g,) in db_session.query(Town.geoid).filter(Town.org_id == org_id))


def _mappings(db_session, org_id):
    return db_session.query(LocationMapping).filter(LocationMapping.org_id == org_id).count()


def test_add_office_with_a_typed_town_files_the_office(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_office", "payload": {
        "provider_name": "Synthetic Podiatry", "town": f"town:{WARWICK_RI}", "region": "Kent County"}})
    resp = _approve(client, cr["id"])
    assert resp.status_code == 200, resp.text
    office = db_session.get(Office, resp.json()["office_id"])
    assert office.location == "Warwick"
    assert db_session.get(Town, office.town_id).geoid == WARWICK_RI
    assert office.place_alias_id is None
    assert _mappings(db_session, geo["org"].id) == 2


def test_update_with_a_typed_place_files_the_office(client, db_session, geo):
    office = geo["offices"]["cardio_pdvc"]
    cr = _submit(client, {"change_type": "update", "office_id": office.id,
                          "payload": {"place": f"place:{JAMAICA_PLAIN}"}})
    assert _approve(client, cr["id"]).status_code == 200
    db_session.refresh(office)
    assert (office.location, office.place_alias_id) == ("Jamaica Plain (Boston)", JAMAICA_PLAIN)
    assert db_session.get(Town, office.town_id).geoid == BOSTON_MA
    assert "location" in office.touched_fields


def test_bulk_update_files_every_target(client, db_session, geo):
    offices = list(geo["offices"].values())
    cr = _submit(client, {"change_type": "bulk_update", "office_ids": [o.id for o in offices],
                          "payload": {"town": f"town:{CRANSTON_RI}"}})
    assert _approve(client, cr["id"]).status_code == 200
    for office in offices:
        db_session.refresh(office)
        assert db_session.get(Town, office.town_id).geoid == CRANSTON_RI
    assert _org_towns(db_session, geo["org"].id) == [CRANSTON_RI]


def test_add_offices_files_each_typed_site(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Therapy", "specialty": "Physical Therapy",
        "locations": [
            {"town": f"town:{WARWICK_RI}"},
            {"place": f"place:{WAKEFIELD_SK}", "region": "Washington County"},
            {"location": "Nowhereville", "region": "Nowhere County"},
        ]}})
    resp = _approve(client, cr["id"])
    assert resp.status_code == 200, resp.text
    made = {o.location: o for o in db_session.query(Office).filter(Office.id.in_(resp.json()["office_ids"]))}
    assert set(made) == {"Warwick", "Wakefield (South Kingstown)", "Nowhereville"}
    assert db_session.get(Town, made["Warwick"].town_id).geoid == WARWICK_RI
    assert made["Wakefield (South Kingstown)"].place_alias_id == WAKEFIELD_SK
    assert (made["Nowhereville"].town_id, made["Nowhereville"].place_alias_id) == (None, None)
    assert _org_towns(db_session, geo["org"].id) == sorted([WARWICK_RI, SOUTH_KINGSTOWN_RI])


def test_two_sites_in_two_towns_of_one_name_are_not_the_same_town(client, geo):
    # Typed ids, not text, decide "the same town twice".
    cr = _submit(client, {"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Twin", "locations": [
            {"town": f"town:{SOUTH_KINGSTOWN_RI}"}, {"town": f"town:{NARRAGANSETT_RI}"}]}})
    assert cr["status"] == "Pending"
    resp = client.post("/change-requests", json={"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Twice", "locations": [
            {"town": f"town:{WARWICK_RI}"}, {"town": f"town:{WARWICK_RI}"}]}}, headers=STAFF)
    assert resp.status_code == 400


def test_an_unknown_text_town_is_never_added_to_towns_or_mappings(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_office", "payload": {
        "provider_name": "Synthetic Unknown", "location": "Nowhereville", "region": "Nowhere County"}})
    resp = _approve(client, cr["id"])
    assert resp.status_code == 200, resp.text
    office = db_session.get(Office, resp.json()["office_id"])
    assert (office.location, office.region, office.town_id) == ("Nowhereville", "Nowhere County", None)
    assert _org_towns(db_session, geo["org"].id) == []
    assert _mappings(db_session, geo["org"].id) == 2


def test_a_text_update_unfiles_a_filed_office(client, db_session, geo):
    office = geo["offices"]["cardio_pdvc"]
    _approve(client, _submit(client, {"change_type": "update", "office_id": office.id,
                                      "payload": {"town": f"town:{WARWICK_RI}"}})["id"])
    db_session.refresh(office)
    assert office.town_id is not None
    _approve(client, _submit(client, {"change_type": "update", "office_id": office.id,
                                      "payload": {"location": "Somewhere Else"}})["id"])
    db_session.refresh(office)
    assert (office.location, office.town_id, office.place_alias_id) == ("Somewhere Else", None, None)


@pytest.mark.parametrize("payload", [
    {"town": "town:9999999999"},
    {"town": "Warwick"},
    {"town": f"town:{NARRAGANSETT_RI}", "place": f"place:{WAKEFIELD_SK}"},
    {"town": ["town:4400374300"]},
])
def test_submit_refuses_an_unknown_typed_value_in_plain_words(client, geo, payload):
    office = geo["offices"]["cardio_pdvc"]
    resp = client.post("/change-requests", json={"change_type": "update", "office_id": office.id,
                                                 "payload": payload}, headers=STAFF)
    assert resp.status_code == 400, resp.text
    assert "9999999999" not in resp.text and "Warwick" not in resp.json()["detail"]


def test_a_steward_remap_adds_the_typed_town_to_a_text_request(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_office", "payload": {
        "provider_name": "Synthetic Remap", "location": "Warwik"}})
    resp = _approve(client, cr["id"], remap={"town": f"town:{WARWICK_RI}"})
    assert resp.status_code == 200, resp.text
    office = db_session.get(Office, resp.json()["office_id"])
    assert office.location == "Warwick"
    assert db_session.get(Town, office.town_id).geoid == WARWICK_RI


def test_a_steward_remap_files_one_site(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Sites", "locations": [{"location": "Warwik"}, {"location": "Cranstn"}]}})
    resp = _approve(client, cr["id"], remap={"locations.1.town": f"town:{CRANSTON_RI}"})
    assert resp.status_code == 200, resp.text
    made = {o.location: o.town_id for o in db_session.query(Office).filter(Office.id.in_(resp.json()["office_ids"]))}
    assert made["Warwik"] is None
    assert db_session.get(Town, made["Cranston"]).geoid == CRANSTON_RI


def test_a_bad_remap_town_leaves_the_request_pending(client, db_session, geo):
    cr = _submit(client, {"change_type": "add_office", "payload": {"provider_name": "Synthetic Hold"}})
    resp = _approve(client, cr["id"], remap={"town": "town:9999999999"})
    assert resp.status_code == 400
    assert resp.json()["detail"] in geo_write.MESSAGES
    got = client.get("/change-requests", headers=STEWARD).json()
    assert any(r["id"] == cr["id"] and r["status"] == "Pending" for r in got)


def test_ensure_location_mapping_writes_nothing(db_session, geo):
    org_id = geo["org"].id
    assert ensure_location_mapping(db_session, org_id, {"location": "Newtown", "region": "New County"}) is None
    db_session.flush()
    assert _mappings(db_session, org_id) == 2


def test_new_value_flags_read_the_reference_and_the_clinics_towns(db_session, geo):
    org_id = geo["org"].id
    db_session.add(Town(org_id=org_id, name="Synthetic Hamlet", state="RI"))
    db_session.flush()
    flags = new_values_in(db_session, org_id, {"location": "Warwick"})
    assert [f for f in flags if f["kind"] == "location"] == []          # a reference town
    flags = new_values_in(db_session, org_id, {"location": "Jamaica Plain (Boston)"})
    assert [f for f in flags if f["kind"] == "location"] == []          # a reference place card
    flags = new_values_in(db_session, org_id, {"location": "synthetic hamlet"})
    assert [f for f in flags if f["kind"] == "location"] == []          # the clinic's own town
    flags = new_values_in(db_session, org_id, {"location": "Nowhereville"})
    assert [f["value"] for f in flags if f["kind"] == "location"] == ["Nowhereville"]
    # A typed town is never a new value, and neither is the town key read as an insurance plan.
    flags = new_values_in(db_session, org_id, {"town": f"town:{WARWICK_RI}", "place": f"place:{WAKEFIELD_SK}"})
    assert flags == []


# ─── a multi-location request's refusal names the location it is about ───────────────────────────────────────

def _site_errors(resp):
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert isinstance(detail, list) and detail
    return [(tuple(d["loc"]), d["msg"], d["type"]) for d in detail]


@pytest.mark.parametrize("sites,loc,msg", [
    ([{"town": f"town:{WARWICK_RI}"}, {"town": "town:9999999999"}], "locations.1.town", geo_write.NOT_ON_LIST),
    ([{"town": f"town:{WARWICK_RI}"}, {"location": "Elsewhere"}, {"place": "place:9999999999:nowhere"}],
     "locations.2.place", geo_write.NOT_ON_LIST),
    ([{"town": f"town:{NARRAGANSETT_RI}", "place": f"place:{WAKEFIELD_SK}"}], "locations.0.place",
     geo_write.PLACE_NOT_IN_TOWN),
    ([{"town": "Warwick"}, {"town": f"town:{WARWICK_RI}"}], "locations.0.town", geo_write.NOT_A_TOWN),
])
def test_a_site_refusal_names_its_location_index(client, geo, sites, loc, msg):
    resp = client.post("/change-requests", json={"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Sites", "locations": sites}}, headers=STAFF)
    assert _site_errors(resp) == [(("body", loc), msg, "location_refused")]
    assert "9999999999" not in resp.text


def test_the_same_town_twice_names_the_second_location(client, geo):
    resp = client.post("/change-requests", json={"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Twice", "locations": [
            {"town": f"town:{WARWICK_RI}"}, {"town": f"town:{CRANSTON_RI}"}, {"town": f"town:{WARWICK_RI}"}]}},
        headers=STAFF)
    assert _site_errors(resp) == [(("body", "locations.2.town"), "The same town is listed twice",
                                   "location_refused")]


def test_a_bad_remap_of_one_site_names_it_and_leaves_the_request_pending(client, geo):
    cr = _submit(client, {"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Sites", "locations": [{"location": "Warwik"}, {"location": "Cranstn"}]}})
    resp = _approve(client, cr["id"], remap={"locations.1.town": "town:9999999999"})
    assert _site_errors(resp) == [(("body", "locations.1.town"), geo_write.NOT_ON_LIST, "location_refused")]
    got = client.get("/change-requests", headers=STEWARD).json()
    assert any(r["id"] == cr["id"] and r["status"] == "Pending" for r in got)


def test_a_single_location_refusal_keeps_its_plain_sentence(client, geo):
    resp = client.post("/change-requests", json={"change_type": "add_office", "payload": {
        "provider_name": "Synthetic One", "town": "town:9999999999"}}, headers=STAFF)
    assert resp.status_code == 400 and resp.json()["detail"] == geo_write.NOT_ON_LIST


@pytest.fixture()
def own_town(db_session, geo):
    town = Town(org_id=geo["org"].id, name="Brindle Hollow", state="RI", county="", geoid=None)
    db_session.add(town)
    db_session.commit()
    return town


def test_a_request_may_name_a_town_the_clinic_keeps_as_typed(client, db_session, geo, own_town):
    office = geo["offices"]["cardio_pdvc"]
    cr = _submit(client, {"change_type": "update", "office_id": office.id,
                          "payload": {"town": f"own:{own_town.id}"}})
    assert _approve(client, cr["id"]).status_code == 200
    db_session.refresh(office)
    assert (office.town_id, office.location, office.place_alias_id) == (own_town.id, "Brindle Hollow", None)

    added = _submit(client, {"change_type": "add_office", "payload": {
        "provider_name": "Synthetic Hollow Podiatry", "town": f"own:{own_town.id}"}})
    resp = _approve(client, added["id"])
    assert resp.status_code == 200, resp.text
    made = db_session.get(Office, resp.json()["office_id"])
    assert (made.town_id, made.location) == (own_town.id, "Brindle Hollow")


def test_add_offices_files_a_site_in_a_town_the_clinic_keeps_as_typed(client, db_session, geo, own_town):
    cr = _submit(client, {"change_type": "add_offices", "payload": {
        "provider_name": "Synthetic Hollow Therapy", "locations": [
            {"town": f"own:{own_town.id}"}, {"town": f"town:{WARWICK_RI}"}]}})
    resp = _approve(client, cr["id"])
    assert resp.status_code == 200, resp.text
    made = {o.location: o for o in db_session.query(Office).filter(Office.id.in_(resp.json()["office_ids"]))}
    assert set(made) == {"Brindle Hollow", "Warwick"}
    assert made["Brindle Hollow"].town_id == own_town.id


def test_a_request_naming_another_clinics_own_town_is_refused(client, db_session, geo):
    from app.models import Organization

    other = Organization(name="Other Example Clinic", slug="other-example-cr")
    db_session.add(other)
    db_session.flush()
    theirs = Town(org_id=other.id, name="Their Hollow", state="RI", county="", geoid=None)
    db_session.add(theirs)
    db_session.commit()
    office = geo["offices"]["cardio_pdvc"]
    resp = client.post("/change-requests", json={"change_type": "update", "office_id": office.id,
                                                  "payload": {"town": f"own:{theirs.id}"}}, headers=STAFF)
    if resp.status_code == 201:
        resp = _approve(client, resp.json()["id"])
    assert resp.status_code == 400 and "Their Hollow" not in resp.text
    db_session.refresh(office)
    assert office.town_id != theirs.id
