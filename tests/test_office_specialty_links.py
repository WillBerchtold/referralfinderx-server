"""Office specialty links with their writers, search reading the
links with organization scoping, office aliases, the person page with two
specialties, and reserved names kept out.

Made-up names only. Two tenant organizations; where the test needs a row that
breaks the composite keys on purpose (a link or an alias pointing across
organizations -- what a predicate that forgot to bind `org_id` would find),
it is written with foreign keys switched off for that one statement.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect

from app import specialty_links
from app.db import get_db
from app.main import app
from app.models import (
    DirectorySource,
    Office,
    OfficeAlias,
    OfficeProvider,
    OfficeSpecialty,
    Organization,
    Provider,
    Role,
    Snapshot,
    Specialty,
    User,
)
from app.snapshots import create_snapshot, restore_snapshot

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

# ─── Fixture ────────────────────────────────────────────────────────────────

def _user(db, org, name, role):
    u = User(org_id=org.id, username=name, email=f"{name}@example.org", auth_email=f"{name}@example.org", role=role)
    db.add(u)
    return u


def _raw(db, sql: str, **params) -> None:
    """One statement with foreign keys off (SQLite), on its own connection,
    switched back on before the connection returns to the pool."""
    from sqlalchemy import text

    engine = db.get_bind()
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.execute(text(sql), params)
        conn.commit()
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _grant(org) -> None:
    """A clinic with specialty links on."""
    org.specialty_links = True


def build_data(db, strays: bool = True) -> dict:
    """Two tenant organizations with links (see the module docstring).
    `strays` adds the two cross-organization link rows the composite keys
    refuse (SQLite only: written with foreign keys off)."""
    org_a = Organization(name="Fixture Linked Health (org)", slug="fixture-linked-health")
    org_b = Organization(name="Fixture Other Clinic (org)", slug="fixture-other-clinic")
    # Org A has specialty links on (its save paths write links); org B
    # stays a held clinic.
    _grant(org_a)
    db.add_all([org_a, org_b])
    db.flush()
    users = {
        "a_staff": _user(db, org_a, "hl_a_staff", Role.staff),
        "a_steward": _user(db, org_a, "hl_a_steward", Role.steward),
        "a_owner": _user(db, org_a, "hl_a_owner", Role.owner),
        "b_staff": _user(db, org_b, "hl_b_staff", Role.staff),
        "b_steward": _user(db, org_b, "hl_b_steward", Role.steward),
    }
    spec_a = {}
    for name in ("Cardiology", "Pulmonology", "Sleep Medicine", "Behavioral Health", "Oncology", "Hematology",
                 "Dermatology"):
        spec_a[name] = Specialty(org_id=org_a.id, name=name)
        db.add(spec_a[name])
    spec_b = {name: Specialty(org_id=org_b.id, name=name) for name in ("Oncology", "Hematology")}
    db.add_all(spec_b.values())
    db.flush()

    def office(org, name, text=""):
        o = Office(org_id=org.id, provider_name=name, specialty=text, location="Fixture Town")
        db.add(o)
        db.flush()
        return o

    heart_lung = office(org_a, "Fixture Heart and Lung Office", "Cardiology")
    specialty_links.set_specialties(db, org_a.id, heart_lung, ["Cardiology", "Pulmonology"], main="Cardiology")
    link_only = office(org_a, "Fixture Link Only Office", "")
    specialty_links.set_specialties(db, org_a.id, link_only, ["Oncology"], main=None)
    sleep = office(org_a, "Fixture Sleep Office", "Sleep Medicine")
    specialty_links.set_specialties(db, org_a.id, sleep, ["Sleep Medicine", "Pulmonology"], main="Sleep Medicine")
    plain = office(org_a, "Fixture Plain Office", "Dermatology")
    other_b = office(org_b, "Fixture Org B Office", "")
    specialty_links.set_specialties(db, org_b.id, other_b, ["Oncology"], main=None)
    db.commit()

    if strays:
        _strays(db, org_a, org_b, plain, spec_b)
    db.expire_all()
    return {
        "org_a": org_a, "org_b": org_b, "users": users, "spec_a": spec_a, "spec_b": spec_b,
        "ids_a": {name: row.id for name, row in spec_a.items()},
        "offices": {"heart_lung": heart_lung, "link_only": link_only, "sleep": sleep, "plain": plain,
                    "other_b": other_b},
    }


def _strays(db, org_a, org_b, plain, spec_b) -> None:
    # Stray rows the composite keys refuse: a link in org B on org A's plain
    # office, and a link in org A naming org B's Hematology id.
    _raw(db, "INSERT INTO office_specialties (org_id, office_id, specialty_id, is_main, position, created_at) "
             "VALUES (:org, :office, :spec, 0, 5, CURRENT_TIMESTAMP)",
         org=org_b.id, office=plain.id, spec=spec_b["Oncology"].id)
    _raw(db, "INSERT INTO office_specialties (org_id, office_id, specialty_id, is_main, position, created_at) "
             "VALUES (:org, :office, :spec, 0, 6, CURRENT_TIMESTAMP)",
         org=org_a.id, office=plain.id, spec=spec_b["Hematology"].id)


@pytest.fixture()
def data(db_session):
    return build_data(db_session)


@pytest.fixture()
def api(db_session, data):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _h(data, who):
    return auth_headers(data["users"][who].email)


def _search_offices(api, data, who, **params):
    """{office name: node} for every office node of a /directory/search page."""
    resp = api.get("/directory/search", params={"limit": 200, **params}, headers=_h(data, who))
    assert resp.status_code == 200, resp.text
    out = {}
    for entry in resp.json():
        nodes = [entry["office"]] if entry["office"] else []
        nodes += entry["offices"]
        nodes += [o for place in entry["places"] for o in place["offices"]]
        for node in nodes:
            out[node["name"]] = node
    return out


def _links(db, org_id, office_id):
    return [
        (row.specialty_id, bool(row.is_main), row.position)
        for row in db.query(OfficeSpecialty).filter(
            OfficeSpecialty.org_id == org_id, OfficeSpecialty.office_id == office_id
        ).order_by(OfficeSpecialty.position).all()
    ]


def _link_names(db, org_id, office_id):
    rows = (
        db.query(Specialty.name, OfficeSpecialty.is_main)
        .join(OfficeSpecialty, (OfficeSpecialty.specialty_id == Specialty.id) & (OfficeSpecialty.org_id == Specialty.org_id))
        .filter(OfficeSpecialty.org_id == org_id, OfficeSpecialty.office_id == office_id)
        .order_by(OfficeSpecialty.position).all()
    )
    return [(name, bool(main)) for name, main in rows]


# ─── set_specialties ────────────────────────────────────────────────────────

def test_set_specialties_writes_links_and_the_main_columns(db_session, data):
    db = db_session
    o = data["offices"]["heart_lung"]
    db.refresh(o)
    assert _link_names(db, data["org_a"].id, o.id) == [("Cardiology", True), ("Pulmonology", False)]
    assert o.specialty == "Cardiology" and o.specialty_id == data["ids_a"]["Cardiology"]

    specialty_links.set_specialties(db, data["org_a"].id, o, ["Pulmonology", "Sleep Medicine"], main="Sleep Medicine")
    db.commit()
    db.refresh(o)
    assert _link_names(db, data["org_a"].id, o.id) == [("Sleep Medicine", True), ("Pulmonology", False)]
    assert o.specialty == "Sleep Medicine" and o.specialty_id == data["ids_a"]["Sleep Medicine"]


def test_an_unknown_name_makes_no_link_and_no_catalog_row(db_session, data):
    """A reserved specialty (Family Medicine) the copy tools kept out of an
    organization's catalog cannot come back through a save."""
    db = db_session
    o = data["offices"]["plain"]
    before = db.query(Specialty).filter(Specialty.org_id == data["org_a"].id).count()
    specialty_links.set_specialties(db, data["org_a"].id, o, ["Family Medicine", "Dermatology"], main="Family Medicine")
    db.commit()
    db.refresh(o)
    assert db.query(Specialty).filter(Specialty.org_id == data["org_a"].id).count() == before
    assert ("Family Medicine", True) not in _link_names(db, data["org_a"].id, o.id)
    assert _link_names(db, data["org_a"].id, o.id) == [("Dermatology", False)]
    assert o.specialty == "Family Medicine" and o.specialty_id is None


def test_set_specialties_refuses_another_organizations_office(db_session, data):
    with pytest.raises(ValueError):
        specialty_links.set_specialties(db_session, data["org_b"].id, data["offices"]["plain"], ["Oncology"],
                                        main="Oncology")


# ─── Search reads the links ───────────────────────────────────────────

def test_link_only_office_found_at_tier_0(api, data):
    found = _search_offices(api, data, "a_staff", specialty="Oncology")
    node = found["Fixture Link Only Office"]
    assert node["match"]["tier"] == 0
    assert node["match"]["reason"] == "main"
    assert node["match"]["label"] == "Oncology"

    resp = api.get("/offices", params={"specialty": "Oncology"}, headers=_h(data, "a_staff"))
    assert resp.status_code == 200, resp.text
    assert [o["provider_name"] for o in resp.json()] == ["Fixture Link Only Office"]


def test_second_specialty_link_found_at_tier_0_with_its_own_label(api, data):
    found = _search_offices(api, data, "a_staff", specialty="Pulmonology")
    assert set(found) == {"Fixture Heart and Lung Office", "Fixture Sleep Office"}
    assert {n["match"]["label"] for n in found.values()} == {"Pulmonology"}
    assert {n["match"]["tier"] for n in found.values()} == {0}
    own = _search_offices(api, data, "a_staff", specialty="Cardiology")["Fixture Heart and Lung Office"]
    assert own["match"] == {**own["match"], "tier": 0, "reason": "main", "label": "Cardiology"}


def test_links_are_scoped_to_the_organization_on_every_side(api, data):
    """Two organizations, one office id named by both (a stray org-B link on
    org A's office) and one specialty id named across (org A's link to org
    B's Hematology id): neither is ever a match."""
    a_onc = _search_offices(api, data, "a_staff", specialty="Oncology")
    assert set(a_onc) == {"Fixture Link Only Office"}
    a_hem = _search_offices(api, data, "a_staff", specialty="Hematology")
    assert a_hem == {}
    b_onc = _search_offices(api, data, "b_staff", specialty="Oncology")
    assert set(b_onc) == {"Fixture Org B Office"}
    for who, spec in (("a_staff", "Hematology"), ("b_staff", "Oncology")):
        resp = api.get("/offices", params={"specialty": spec}, headers=_h(data, who))
        assert "Fixture Plain Office" not in [o["provider_name"] for o in resp.json()]


def test_specialty_facets_count_an_office_under_each_link(api, data):
    resp = api.get("/specialties", headers=_h(data, "a_staff"))
    counts = {r["value"]: r["count"] for r in resp.json()}
    assert counts["Pulmonology"] == 2
    assert counts["Oncology"] == 1
    assert counts["Cardiology"] == 1
    assert counts["Hematology"] == 0  # the stray cross-org link is not counted
    b = {r["value"]: r["count"] for r in api.get("/specialties", headers=_h(data, "b_staff")).json()}
    assert b == {"Hematology": 0, "Oncology": 1}


def test_affected_preview_counts_link_only_offices(api, data):
    resp = api.get("/specialties/Oncology/affected", headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1
    assert [o["provider_name"] for o in resp.json()["offices"]] == ["Fixture Link Only Office"]


# ─── Catalog writers with links present, and Undo ────────────────

def _restore(api, data, change_id):
    resp = api.post(f"/snapshots/{change_id}/restore", headers=_h(data, "a_owner"))
    assert resp.status_code == 200, resp.text


def test_plain_delete_drops_links_and_moves_the_main_then_undo_restores(api, db_session, data):
    db = db_session
    o = data["offices"]["heart_lung"]
    resp = api.delete("/specialties/Cardiology", headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, data["org_a"].id, o.id) == [("Pulmonology", True)]
    office = db.get(Office, o.id)
    assert office.specialty == "Pulmonology" and office.specialty_id == data["ids_a"]["Pulmonology"]

    _restore(api, data, resp.json()["change_id"])
    db.expire_all()
    assert _link_names(db, data["org_a"].id, o.id) == [("Cardiology", True), ("Pulmonology", False)]
    office = db.get(Office, o.id)
    assert office.specialty == "Cardiology" and office.specialty_id == data["ids_a"]["Cardiology"]
    assert set(_search_offices(api, data, "a_staff", specialty="Cardiology")) == {"Fixture Heart and Lung Office"}


def test_delete_with_replacement_moves_links_then_undo_restores(api, db_session, data):
    db = db_session
    o = data["offices"]["link_only"]
    resp = api.delete("/specialties/Oncology", params={"replacement": "Hematology"}, headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    # The office is left with live links
    # and no main, so its first live link is promoted -- text, id and the
    # live main link's name agree.
    assert _link_names(db, data["org_a"].id, o.id) == [("Hematology", True)]
    office = db.get(Office, o.id)
    assert office.specialty == "Hematology" and office.specialty_id == data["ids_a"]["Hematology"]
    assert set(_search_offices(api, data, "a_staff", specialty="Hematology")) == {"Fixture Link Only Office"}

    _restore(api, data, resp.json()["change_id"])
    db.expire_all()
    assert _link_names(db, data["org_a"].id, o.id) == [("Oncology", False)]
    office = db.get(Office, o.id)
    assert office.specialty == "" and office.specialty_id is None
    assert set(_search_offices(api, data, "a_staff", specialty="Oncology")) == {"Fixture Link Only Office"}


def test_merge_with_links_present_dedupes_on_the_survivor_then_undo_restores(api, db_session, data):
    db = db_session
    hl, sleep = data["offices"]["heart_lung"], data["offices"]["sleep"]
    # Sleep Office: main Sleep Medicine + Pulmonology. Merging Sleep Medicine
    # into Pulmonology leaves one link, which becomes the main.
    resp = api.post("/specialties/merge", json={"source_values": ["Sleep Medicine"], "target_value": "Pulmonology"},
                    headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, data["org_a"].id, sleep.id) == [("Pulmonology", True)]
    office = db.get(Office, sleep.id)
    assert office.specialty == "Pulmonology" and office.specialty_id == data["ids_a"]["Pulmonology"]
    assert _link_names(db, data["org_a"].id, hl.id) == [("Cardiology", True), ("Pulmonology", False)]

    _restore(api, data, resp.json()["change_id"])
    db.expire_all()
    assert _link_names(db, data["org_a"].id, sleep.id) == [("Sleep Medicine", True), ("Pulmonology", False)]
    office = db.get(Office, sleep.id)
    assert office.specialty == "Sleep Medicine"
    assert set(_search_offices(api, data, "a_staff", specialty="Sleep Medicine")) == {"Fixture Sleep Office"}


def test_merge_of_a_second_specialty_into_the_main_keeps_one_main_link(api, db_session, data):
    db = db_session
    hl = data["offices"]["heart_lung"]
    resp = api.post("/specialties/merge", json={"source_values": ["Pulmonology"], "target_value": "Cardiology"},
                    headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, data["org_a"].id, hl.id) == [("Cardiology", True)]
    assert set(_search_offices(api, data, "a_staff", specialty="Cardiology")) == {
        "Fixture Heart and Lung Office", "Fixture Sleep Office"}


def test_pure_rename_carries_the_links_then_undo_restores(api, db_session, data):
    db = db_session
    resp = api.patch("/specialties/rename", json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    node = _search_offices(api, data, "a_staff", specialty="Radiation Oncology")["Fixture Link Only Office"]
    assert node["match"]["tier"] == 0 and node["match"]["label"] == "Radiation Oncology"
    assert _search_offices(api, data, "a_staff", specialty="Oncology") == {}

    _restore(api, data, resp.json()["change_id"])
    db.expire_all()
    assert set(_search_offices(api, data, "a_staff", specialty="Oncology")) == {"Fixture Link Only Office"}


def test_rename_onto_an_existing_name_moves_the_links(api, db_session, data):
    db = db_session
    resp = api.patch("/specialties/rename", json={"old_value": "Pulmonology", "new_value": "Sleep Medicine"},
                     headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, data["org_a"].id, data["offices"]["sleep"].id) == [("Sleep Medicine", True)]
    assert _link_names(db, data["org_a"].id, data["offices"]["heart_lung"].id) == [
        ("Cardiology", True), ("Sleep Medicine", False)]
    assert db.query(Specialty).filter(Specialty.org_id == data["org_a"].id, Specialty.name == "Pulmonology").count() == 0


def test_a_snapshot_written_before_the_links_is_refused(db_session, data):
    """A pre-link payload (no
    "office_specialties" key) restored on an org that now holds office
    links on a named office is refused with the exact 409 and writes
    nothing. The earlier "leaves them alone" rule now applies only when
    no link of that kind sits on a named row."""
    from fastapi import HTTPException

    db = db_session
    snap = create_snapshot(db, data["org_a"].id, "rename_specialty", "old payload")
    payload = dict(snap.payload)
    payload.pop("office_specialties")
    snap.payload = payload
    db.commit()
    before = _links(db, data["org_a"].id, data["offices"]["heart_lung"].id)
    assert before != []
    with pytest.raises(HTTPException) as exc:
        restore_snapshot(db, data["org_a"].id, db.get(Snapshot, snap.id))
    assert exc.value.status_code == 409
    assert exc.value.detail == (
        "This undo point was saved before this clinic's specialties were linked. "
        "Undoing it now would leave them out of step, so make the change again by hand."
    )
    db.expire_all()
    assert _links(db, data["org_a"].id, data["offices"]["heart_lung"].id) == before


def test_snapshot_payload_carries_links_not_aliases(db_session, data):
    snap = create_snapshot(db_session, data["org_a"].id, "probe", "")
    assert "office_specialties" in snap.payload
    assert "office_aliases" not in snap.payload
    assert {"office_id": data["offices"]["heart_lung"].id, "specialty_id": data["ids_a"]["Pulmonology"],
            "is_main": False, "position": 1, "ended_at": None} in snap.payload["office_specialties"]
    # Org-scoped: the stray org-B row on org A's office is not in A's payload.
    assert all(r["specialty_id"] != data["spec_b"]["Oncology"].id for r in snap.payload["office_specialties"])


# ─── Office save paths ────────────────────────────────────────────────

def test_update_office_replaces_the_main_link_and_keeps_the_others(api, db_session, data):
    db = db_session
    o = data["offices"]["heart_lung"]
    resp = api.patch(f"/offices/{o.id}", json={"specialty": "Behavioral Health"}, headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, data["org_a"].id, o.id) == [("Behavioral Health", True), ("Pulmonology", False)]
    assert db.get(Office, o.id).specialty_id == data["ids_a"]["Behavioral Health"]

    before = _links(db, data["org_a"].id, o.id)
    resp = api.patch(f"/offices/{o.id}", json={"specialty": "Behavioral Health", "phone": "262-555-0111"},
                     headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _links(db, data["org_a"].id, o.id) == before


def test_create_office_links_a_catalog_specialty_and_never_invents_one(api, db_session, data):
    db = db_session
    resp = api.post("/offices", json={"provider_name": "Fixture New Heart Office", "specialty": "Cardiology"},
                    headers=_h(data, "a_steward"))
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["id"]
    assert _link_names(db, data["org_a"].id, new_id) == [("Cardiology", True)]

    count = db.query(Specialty).filter(Specialty.org_id == data["org_a"].id).count()
    # A name off the standard list is refused (field only), still with no
    # row invented.
    resp = api.post("/offices", json={"provider_name": "Fixture New Odd Office", "specialty": "Made Up Specialty"},
                    headers=_h(data, "a_steward"))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == {"code": "unknown_specialty", "field": "specialty"}
    assert db.query(Specialty).filter(Specialty.org_id == data["org_a"].id).count() == count


def _approve(api, data, body):
    r = api.post("/change-requests", json=body, headers=_h(data, "a_staff"))
    assert r.status_code == 201, r.text
    resp = api.post(f"/change-requests/{r.json()['id']}/approve", json={}, headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_change_request_add_update_and_multi_site_write_links(api, db_session, data):
    db = db_session
    _approve(api, data, {"change_type": "add_office", "payload": {
        "provider_name": "Fixture Requested Office", "specialty": "Hematology", "location": "Fixture Town"}})
    added = db.query(Office).filter(Office.provider_name == "Fixture Requested Office").one()
    assert _link_names(db, data["org_a"].id, added.id) == [("Hematology", True)]

    _approve(api, data, {"change_type": "add_offices", "payload": {
        "provider_name": "Fixture Requested Chain", "specialty": "Oncology",
        "locations": [{"location": "Fixture Town", "region": "Fixture County"},
                      {"location": "Other Town", "region": "Fixture County"}]}})
    chain = db.query(Office).filter(Office.provider_name == "Fixture Requested Chain").all()
    assert len(chain) == 2
    assert all(_link_names(db, data["org_a"].id, o.id) == [("Oncology", True)] for o in chain)

    hl = data["offices"]["heart_lung"]
    _approve(api, data, {"change_type": "update", "office_id": hl.id, "payload": {"specialty": "Oncology"}})
    db.expire_all()
    assert _link_names(db, data["org_a"].id, hl.id) == [("Oncology", True), ("Pulmonology", False)]


# ─── a held clinic's save paths keep the earlier behavior ──────────

@pytest.fixture()
def held_office(db_session, data):
    db = db_session
    o = Office(org_id=data["org_b"].id, provider_name="Fixture Held Clinic Office", specialty="Oncology",
               specialty_id=data["spec_b"]["Oncology"].id, location="Fixture Town")
    db.add(o)
    db.commit()
    return o.id


def test_save_paths_write_links_follows_specialty_links(db_session, data):
    assert specialty_links.save_paths_write_links(db_session, data["org_a"].id) is True
    assert specialty_links.save_paths_write_links(db_session, data["org_b"].id) is False
    turn_on_specialty_links(data["org_b"])
    assert specialty_links.save_paths_write_links(db_session, data["org_b"].id) is True
    turn_on_specialty_links(data["org_b"])
    assert specialty_links.save_paths_write_links(db_session, data["org_b"].id) is True


def test_a_held_clinic_edit_leaves_specialty_id_and_links_as_today(api, db_session, data, held_office):
    db = db_session
    onc_b = data["spec_b"]["Oncology"].id
    resp = api.patch(f"/offices/{held_office}", json={"specialty": "Hematology"}, headers=_h(data, "b_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    office = db.get(Office, held_office)
    assert office.specialty == "Hematology" and office.specialty_id == onc_b
    assert _links(db, data["org_b"].id, held_office) == []

    resp = api.post("/offices", json={"provider_name": "Fixture Held New Office", "specialty": "Oncology"},
                    headers=_h(data, "b_steward"))
    assert resp.status_code == 201, resp.text
    created = db.get(Office, resp.json()["id"])
    assert created.specialty_id is None and _links(db, data["org_b"].id, created.id) == []


def test_a_demo_or_granted_edit_writes_specialty_id(api, db_session, data, held_office):
    db = db_session
    turn_on_specialty_links(data["org_b"])
    resp = api.patch(f"/offices/{held_office}", json={"specialty": "Hematology"}, headers=_h(data, "b_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert db.get(Office, held_office).specialty_id == data["spec_b"]["Hematology"].id
    assert _link_names(db, data["org_b"].id, held_office) == [("Hematology", True)]

    hl = data["offices"]["heart_lung"].id  # org A: granted
    resp = api.patch(f"/offices/{hl}", json={"specialty": "Dermatology"}, headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert db.get(Office, hl).specialty_id == data["ids_a"]["Dermatology"]


# ─── Office aliases ───────────────────────────────────────────────

@pytest.fixture()
def aliased(db_session, data):
    db = db_session
    o = data["offices"]["link_only"]
    db.add(OfficeAlias(org_id=data["org_a"].id, office_id=o.id, alias="Fixture Old Clinic Name",
                       kind="clinic_name", source="fixture"))
    db.commit()
    # A stray org-B alias on org A's plain office (refused by the key).
    _raw(db, "INSERT INTO office_aliases (org_id, office_id, alias, kind, noted_at, source) "
             "VALUES (:org, :office, 'Fixture Stray Alias', 'clinic_name', CURRENT_TIMESTAMP, '')",
         org=data["org_b"].id, office=data["offices"]["plain"].id)
    return o


def test_alias_found_and_reported(api, data, aliased):
    found = _search_offices(api, data, "a_staff", name="Old Clinic")
    assert set(found) == {"Fixture Link Only Office"}
    assert found["Fixture Link Only Office"]["matched_alias"] == "Fixture Old Clinic Name"

    own = _search_offices(api, data, "a_staff", name="Link Only")
    assert "matched_alias" not in own["Fixture Link Only Office"]

    resp = api.get("/offices", params={"name": "Old Clinic"}, headers=_h(data, "a_staff"))
    assert [o["provider_name"] for o in resp.json()] == ["Fixture Link Only Office"]


def test_aliases_never_cross_organizations(api, data, aliased):
    assert _search_offices(api, data, "b_staff", name="Old Clinic") == {}
    assert _search_offices(api, data, "b_staff", name="Stray Alias") == {}
    assert _search_offices(api, data, "a_staff", name="Stray Alias") == {}


def test_an_office_node_without_an_alias_has_no_matched_alias_key(api, data):
    for node in _search_offices(api, data, "a_staff").values():
        assert "matched_alias" not in node


# ─── Person page with two specialties ─────────────────────

def test_person_with_two_specialties_is_not_blank(api, db_session, data):
    db = db_session
    person = Provider(org_id=data["org_a"].id, full_name="Fixture Lee Two, MD", credentials="MD", specialty_id=None)
    db.add(person)
    db.flush()
    db.add(OfficeProvider(org_id=data["org_a"].id, office_id=data["offices"]["heart_lung"].id, provider_id=person.id))
    for value in ("Pulmonology", "Cardiology", "Family Medicine"):
        db.add(DirectorySource(org_id=data["org_a"].id, provider_id=person.id, field="specialty", value=value,
                               source_url="https://fixture.example/lee", source_class="health-system"))
    db.commit()
    resp = api.get(f"/directory/people/{person.id}", headers=_h(data, "a_staff"))
    assert resp.status_code == 200, resp.text
    # Family Medicine (reserved, not in this catalog) is left out.
    assert resp.json()["specialty"] == "Cardiology, Pulmonology"


def test_person_with_a_main_specialty_keeps_it(api, db_session, data):
    db = db_session
    person = Provider(org_id=data["org_a"].id, full_name="Fixture Main One, MD",
                      specialty_id=data["ids_a"]["Dermatology"])
    db.add(person)
    db.flush()
    db.add(DirectorySource(org_id=data["org_a"].id, provider_id=person.id, field="specialty", value="Cardiology",
                           source_url="https://fixture.example/one", source_class="health-system"))
    db.commit()
    assert api.get(f"/directory/people/{person.id}", headers=_h(data, "a_staff")).json()["specialty"] == "Dermatology"


# ─── Reserved names stay out of results and facets ──────────────────────────

def test_reserved_names_absent_from_the_catalog_stay_out_of_search_and_facets(api, db_session, data):
    db = db_session
    specialty_links.set_specialties(db, data["org_a"].id, data["offices"]["plain"], ["Dermatology", "Pediatrics"],
                                    main="Dermatology")
    db.commit()
    values = {r["value"] for r in api.get("/specialties", headers=_h(data, "a_staff")).json()}
    assert "Pediatrics" not in values and "Family Medicine" not in values
    assert _search_offices(api, data, "a_staff", specialty="Pediatrics") == {}


# ─── Maintenance ──────────────────────────────────────────────────────
