"""`specialties: [{name, main}]` and `npi`
on every record that shows a specialty, plus `/me release1`.

Fictional fixture data only. SQLite throughout.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import specialty_links
from app.db import get_db
from app.main import app
from app.models import (
    DirectoryGroup,
    Facility,
    Office,
    OfficeProvider,
    Organization,
    Practice,
    Provider,
    Role,
    Specialty,
    Status,
    User,
)

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

AT = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def shaped(db_session):
    """An org with specialty links on exercising every specialties fallback. Fictional names."""
    db = db_session
    org = Organization(name="Fixture Shapes Demo", slug="fixture-shapes-demo")
    turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    users = {}
    for name, role in (("staff", Role.staff), ("steward", Role.steward)):
        users[name] = User(org_id=org.id, username=f"sh_{name}", email=f"sh_{name}@example.org",
                           auth_email=f"sh_{name}@example.org", role=role)
        db.add(users[name])
    specs = {}
    for name in ("Hematology", "Oncology", "Cardiology"):
        specs[name] = Specialty(org_id=org.id, name=name)
        db.add(specs[name])
    db.flush()
    ids = {name: row.id for name, row in specs.items()}

    group = DirectoryGroup(org_id=org.id, name="Fixture Shapes Group")
    db.add(group)
    db.flush()
    # Practice with links Hematology (main) + Oncology.
    practice = Practice(org_id=org.id, group_id=group.id, name="Fixture Shapes Practice")
    db.add(practice)
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    # Practice with a main column only (no links).
    main_only = Practice(org_id=org.id, group_id=group.id, name="Fixture Main Practice",
                         specialty_id=ids["Cardiology"])
    db.add(main_only)
    db.flush()
    facility = Facility(org_id=org.id, group_id=group.id, name="Fixture Shapes Place",
                        address_line="3 Example Way")
    db.add(facility)
    db.flush()

    # Office with links Oncology (main) + Hematology, in that link order.
    linked = Office(org_id=org.id, provider_name="Fixture Linked Practice", specialty="",
                    practice_id=practice.id, group_id=group.id, facility_id=facility.id)
    # Blank-text office under the linked practice (practice fallback).
    blank = Office(org_id=org.id, provider_name="Fixture Blank Practice", specialty="",
                   practice_id=practice.id, group_id=group.id, facility_id=facility.id)
    # Text-only office (text fallback).
    text = Office(org_id=org.id, provider_name="Fixture Text Practice", specialty="Cardiology",
                  practice_id=main_only.id, group_id=group.id, facility_id=facility.id)
    # Blank office under the main-column practice (main-column fallback).
    colfallback = Office(org_id=org.id, provider_name="Fixture Column Practice", specialty="",
                         practice_id=main_only.id, group_id=group.id, facility_id=facility.id)
    db.add_all([linked, blank, text, colfallback])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, linked, [ids["Oncology"], ids["Hematology"]],
                                      main_id=ids["Oncology"])

    # Provider with links and no main (every link main false).
    w2 = Provider(org_id=org.id, full_name="Fixture W2 MD", first_name="Fixture", last_name="W2",
                  credentials="MD", npi="", specialty_id=None)
    # Provider with a main column only.
    colprov = Provider(org_id=org.id, full_name="Fixture Column MD", first_name="Fixture",
                       last_name="Column", specialty_id=ids["Cardiology"])
    # Provider with links, a main, and an NPI.
    npi = Provider(org_id=org.id, full_name="Fixture Npi MD", first_name="Fixture", last_name="Npi",
                   credentials="MD", npi="1000000005", npi_matched_at=AT, npi_source="fixture")
    db.add_all([w2, colprov, npi])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, w2, [ids["Hematology"], ids["Oncology"]],
                                      main_id=None)
    specialty_links.set_specialty_ids(db, org.id, npi, [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    for provider in (w2, colprov, npi):
        db.add(OfficeProvider(org_id=org.id, office_id=linked.id, provider_id=provider.id))
    db.commit()
    return {"org": org, "users": users, "ids": ids, "group": group, "practice": practice,
            "facility": facility, "linked": linked, "blank": blank, "text": text,
            "colfallback": colfallback, "w2": w2, "colprov": colprov, "npi": npi}


@pytest.fixture()
def api(db_session):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _staff():
    return auth_headers("sh_staff@example.org")


def test_office_out_specialties_main_first(shaped, api):
    body = api.get(f"/offices/{shaped['linked'].id}", headers=_staff()).json()
    assert body["specialties"] == [
        {"name": "Oncology", "main": True, "specialist_referred": None}, {"name": "Hematology", "main": False, "specialist_referred": None}]
    assert body["specialty"] == "Oncology"


def test_office_out_specialties_fallbacks(shaped, api):
    blank = api.get(f"/offices/{shaped['blank'].id}", headers=_staff()).json()
    assert blank["specialties"] == [
        {"name": "Hematology", "main": True, "specialist_referred": None}, {"name": "Oncology", "main": False, "specialist_referred": None}]
    text = api.get(f"/offices/{shaped['text'].id}", headers=_staff()).json()
    assert text["specialties"] == [{"name": "Cardiology", "main": True, "specialist_referred": None}]
    col = api.get(f"/offices/{shaped['colfallback'].id}", headers=_staff()).json()
    assert col["specialties"] == [{"name": "Cardiology", "main": True, "specialist_referred": None}]


def test_offices_list_and_group_sites_carry_specialties(shaped, api):
    rows = api.get("/offices", headers=_staff()).json()
    by_name = {row["provider_name"]: row for row in rows}
    assert by_name["Fixture Linked Practice"]["specialties"] == [
        {"name": "Oncology", "main": True, "specialist_referred": None}, {"name": "Hematology", "main": False, "specialist_referred": None}]

    groups = api.get("/offices/groups", headers=_staff()).json()
    assert len(groups) == 4
    for group in groups:
        for site in group["sites"]:
            assert site["specialties"] is not None, site["provider_name"]


def test_group_row_lists_mains_then_others(shaped, api):
    groups = api.get("/offices/groups", headers=_staff()).json()
    linked = next(g for g in groups if g["provider_name"] == "Fixture Linked Practice")
    assert linked["specialties"] == ["Oncology", "Hematology"]
    text = next(g for g in groups if g["provider_name"] == "Fixture Text Practice")
    assert text["specialties"] == ["Cardiology"]


def test_directory_nodes_carry_specialties_and_npi(shaped, api):
    resp = api.get("/directory/search", params={"specialty": "Oncology"}, headers=_staff())
    assert resp.status_code == 200, resp.text
    nodes = [o for e in resp.json() for p in e["places"] for o in p["offices"]]
    node = next(o for o in nodes if o["name"] == "Fixture Linked Practice")
    assert node["specialties"] == [
        {"name": "Oncology", "main": True, "specialist_referred": None}, {"name": "Hematology", "main": False, "specialist_referred": None}]
    by_display = {p["display"]: p for p in node["people"]}
    assert by_display["Fixture Npi MD, MD"]["npi"] == "1000000005"
    assert by_display["Fixture Npi MD, MD"]["specialties"] == [
        {"name": "Hematology", "main": True, "specialist_referred": None}, {"name": "Oncology", "main": False, "specialist_referred": None}]
    assert by_display["Fixture W2 MD, MD"]["specialties"] == [
        {"name": "Hematology", "main": False, "specialist_referred": None}, {"name": "Oncology", "main": False, "specialist_referred": None}]
    assert by_display["Fixture Column MD"]["specialties"] == [
        {"name": "Cardiology", "main": True, "specialist_referred": None}]


def test_group_practice_place_and_person_records(shaped, api):
    group = api.get(f"/directory/groups/{shaped['group'].id}", headers=_staff()).json()
    practices = {p["name"]: p for p in group["practices"]}
    assert practices["Fixture Shapes Practice"]["specialties"] == [
        {"name": "Hematology", "main": True, "specialist_referred": None}, {"name": "Oncology", "main": False, "specialist_referred": None}]
    assert practices["Fixture Main Practice"]["specialties"] == [
        {"name": "Cardiology", "main": True, "specialist_referred": None}]

    place = api.get(f"/directory/places/{shaped['facility'].id}", headers=_staff()).json()
    offices = {o["name"]: o for o in place["offices"]}
    assert offices["Fixture Linked Practice"]["specialties"] == [
        {"name": "Oncology", "main": True, "specialist_referred": None}, {"name": "Hematology", "main": False, "specialist_referred": None}]

    person = api.get(f"/directory/people/{shaped['npi'].id}", headers=_staff()).json()
    assert person["specialties"] == [
        {"name": "Hematology", "main": True, "specialist_referred": None}, {"name": "Oncology", "main": False, "specialist_referred": None}]
    w2 = api.get(f"/directory/people/{shaped['w2'].id}", headers=_staff()).json()
    assert all(item["main"] is False for item in w2["specialties"])
    assert {item["name"] for item in w2["specialties"]} == {"Hematology", "Oncology"}


@pytest.mark.parametrize("kind,purpose,specialty_links", [
    ("core", "clinic", False),
    ("tenant", "clinic", True),
])
def test_me_release1_true_for_orgs_with_links_on(db_session, api, kind, purpose, specialty_links):
    links = "on" if specialty_links else "off"
    org = Organization(name=f"Fixture Shapes {kind} {purpose} {links}",
                       slug=f"fixture-shapes-{kind}-{purpose}-{links}")
    org.kind = kind
    org.specialty_links = specialty_links
    db_session.add(org)
    db_session.flush()
    db_session.add(User(org_id=org.id, username=f"sh_{kind}_{purpose}_{links}",
                        email=f"sh_{kind}_{purpose}_{links}@example.org",
                        auth_email=f"sh_{kind}_{purpose}_{links}@example.org",
                        role=Role.staff))
    db_session.commit()
    body = api.get("/me",
                   headers=auth_headers(f"sh_{kind}_{purpose}_{links}@example.org")).json()
    assert body["release1"] is True


def test_me_release1_absent_for_held_clinic(db_session, api):
    org = Organization(name="Fixture Held Shapes", slug="fixture-held-shapes")
    db_session.add(org)
    db_session.flush()
    db_session.add(User(org_id=org.id, username="held_shapes", email="held_shapes@example.org",
                        auth_email="held_shapes@example.org", role=Role.staff))
    db_session.commit()
    body = api.get("/me", headers=auth_headers("held_shapes@example.org")).json()
    assert "release1" not in body


def test_held_office_has_no_specialties_key(db_session, api):
    org = Organization(name="Fixture Held Office", slug="fixture-held-office")
    db_session.add(org)
    db_session.flush()
    db_session.add(User(org_id=org.id, username="held_off", email="held_off@example.org",
                        auth_email="held_off@example.org", role=Role.staff))
    office = Office(org_id=org.id, provider_name="Fixture Held Office", specialty="Cardiology")
    db_session.add(office)
    db_session.commit()
    body = api.get(f"/offices/{office.id}", headers=auth_headers("held_off@example.org")).json()
    assert "specialties" not in body
    assert body["specialty"] == "Cardiology"
