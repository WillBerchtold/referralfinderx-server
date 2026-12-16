"""Directory search tests.

Mounts `directory.router` on a private FastAPI() app, never on
`app.main.app`, so the full suite's route-classification tests are not affected.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import require_verified_user
from app.db import get_db
from app.routers import directory as directory_router

from . import directory_fixture


def _client(db_session, user):
    app = FastAPI()
    app.include_router(directory_router.router)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[require_verified_user] = lambda: user
    return TestClient(app)


@pytest.fixture()
def fixture_data(db_session, tmp_path, monkeypatch):
    data = directory_fixture.build(db_session)
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    return data


def test_main_specialty_own_text(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Cardiology"})
    assert resp.status_code == 200, resp.text
    entries = resp.json()
    assert len(entries) >= 1
    group_entry = next(e for e in entries if e["kind"] == "group")
    assert group_entry["group"]["name"] == "Fixture Health System"
    all_offices = [o for place in group_entry["places"] for o in place["offices"]]
    stage1 = next(o for o in all_offices if o["name"] == "Fixture Cardiology Office")
    assert stage1["match"]["tier"] == 0
    assert stage1["match"]["reason"] == "main"


def test_main_specialty_from_practice_when_office_blank(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Cardiology"})
    entries = resp.json()
    group_entry = next(e for e in entries if e["kind"] == "group")
    all_offices = [o for place in group_entry["places"] for o in place["offices"]]
    annex = next(o for o in all_offices if o["name"] == "Fixture Cardiology Annex")
    assert annex["match"]["tier"] == 0
    assert annex["match"]["reason"] == "main"
    assert annex["match"]["label"] == "Cardiology"


def test_office_label_tier(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Allergy"})
    entries = resp.json()
    all_offices = [o for e in entries for place in e["places"] for o in place["offices"]] + [
        e["office"] for e in entries if e["office"]
    ]
    labelled = next(o for o in all_offices if o["name"] == "Fixture ENT and Allergy Office")
    assert labelled["match"]["tier"] == 1
    assert labelled["match"]["reason"] == "office_label"


def test_person_label_tier(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Allergy"})
    entries = resp.json()
    all_offices = [o for e in entries for place in e["places"] for o in place["offices"]] + [
        e["office"] for e in entries if e["office"]
    ]
    via_person = next(o for o in all_offices if o["name"] == "Fixture ENT Associates")
    assert via_person["match"]["tier"] == 2
    assert via_person["match"]["reason"] == "person_label"
    assert "Ana Lee, MD" in via_person["match"]["people"]


def test_reviewed_list_listed_tier(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_b"])
    resp = client.get("/directory/search", params={"specialty": "Physical Therapy"})
    entries = resp.json()
    standalone = [e["office"] for e in entries if e["kind"] == "office"]
    pt_office = next(o for o in standalone if o["name"] == "Fixture Clinic PT Office")
    assert pt_office["match"]["tier"] == 1
    assert pt_office["match"]["reason"] == "listed"
    assert pt_office["match"]["label"] == "PT"


def test_reviewed_list_joint_name_main_tier(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_b"])
    for specialty in ("Physical Therapy", "Occupational Therapy"):
        resp = client.get("/directory/search", params={"specialty": specialty})
        entries = resp.json()
        standalone = [e["office"] for e in entries if e["kind"] == "office"]
        joint = next(o for o in standalone if o["name"] == "Fixture Clinic PT/OT Office")
        assert joint["match"]["tier"] == 0
        assert joint["match"]["label"] == "PT/OT"


def test_token_match_within_longer_text(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_b"])
    resp = client.get("/directory/search", params={"specialty": "Allergy"})
    entries = resp.json()
    standalone = [e["office"] for e in entries if e["kind"] == "office"]
    names = {o["name"] for o in standalone}
    assert "Fixture Clinic Allergy Sinus Office" in names
    assert "Fixture Clinic Allergy Office" in names


def test_layer_match_place_label(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/layer-matches", params={"specialty": "Allergy"})
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    place_rows = [r for r in rows if r["layer"] == "place"]
    assert any(r["name"] == "Fixture Hospital Campus" for r in place_rows)
    hospital = next(r for r in place_rows if r["name"] == "Fixture Hospital Campus")
    assert hospital["match"]["reason"] == "place_label"
    office_names = {o["name"] for o in hospital["offices"]}
    assert "Fixture Hospital Office" in office_names
    assert all(o["match"] is None for o in hospital["offices"])


def test_layer_match_practice_label_no_specialty_query(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/layer-matches")
    assert resp.status_code == 200
    assert resp.json() == []


def test_layer_match_practice_label(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/layer-matches", params={"specialty": "Physical Therapy"})
    rows = resp.json()
    practice_rows = [r for r in rows if r["layer"] == "practice"]
    assert any(r["name"] == "Fixture Rehab Group" for r in practice_rows)
    rehab = next(r for r in practice_rows if r["name"] == "Fixture Rehab Group")
    office_names = {o["name"] for o in rehab["offices"]}
    assert {"Fixture Rehab Office North", "Fixture Rehab Office South"} <= office_names


def test_specialty_place_practice_labels_never_match_an_office(db_session, fixture_data):
    """A layer's own label never marks an office as a match."""
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Physical Therapy"})
    entries = resp.json()
    all_offices = [o for e in entries for place in e["places"] for o in place["offices"] if not o["context"]]
    rehab_names = {"Fixture Rehab Office North", "Fixture Rehab Office South"}
    assert not any(o["name"] in rehab_names for o in all_offices)


def test_total_site_count_header(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"specialty": "Cardiology"})
    assert "X-Total-Count" in resp.headers
    assert "X-Total-Site-Count" in resp.headers


def test_name_search_finds_group_alias_not_legal_name(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"name": "Sunrise Health", "search_field": "provider_name"})
    entries = resp.json()
    assert any(e["kind"] == "group" and e["group"]["name"] == "Fixture Health System" for e in entries)

    resp2 = client.get("/directory/search", params={"name": "Fixture Health System, Inc.", "search_field": "provider_name"})
    entries2 = resp2.json()
    assert entries2 == []


def test_person_search_by_name(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"name": "Ana Lee", "search_field": "person"})
    entries = resp.json()
    all_offices = [o for e in entries for place in e["places"] for o in place["offices"]] + [
        e["office"] for e in entries if e["office"]
    ]
    assert any(o["name"] == "Fixture ENT Associates" for o in all_offices)


def test_person_search_by_npi(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"name": "9234567893", "search_field": "person"})
    entries = resp.json()
    all_offices = [o for e in entries for place in e["places"] for o in place["offices"]] + [
        e["office"] for e in entries if e["office"]
    ]
    assert any(o["name"] == "Fixture ENT Associates" for o in all_offices)


def test_tenant_isolation_specialty(db_session, fixture_data):
    """A catalog operation, tag or office in organization A never matches a
    search run in organization B."""
    client = _client(db_session, fixture_data["user_b"])
    resp = client.get("/directory/search", params={"specialty": "Cardiology"})
    entries = resp.json()
    assert entries == []


def test_limit_bounds(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/search", params={"limit": 500})
    assert resp.status_code == 422
    resp = client.get("/directory/layer-matches", params={"limit": 500})
    assert resp.status_code == 422
