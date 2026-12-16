"""The name rule and match tiers wired into the live
routes. Runs against the small synthetic fixture
(`tests/directory_fixture.py`) through the real app -- `/offices`,
`/offices/groups`, `/specialties` and `/quality-report`.

A local `api` fixture is used rather than `conftest.py`'s `client` (which
forces its own one-organization `seeded` fixture), so this module never
edits `tests/conftest.py`; it only imports `auth_headers` from it.
"""
import json

import pytest
from fastapi.testclient import TestClient

from app.db import get_db
from app.main import app
from app.models import LocationMapping, Office, OfficeTag, ProviderTag, Role, Tag, User
from app.routers.specialties import _tokens as py_tokens

from tests import directory_fixture
from tests.conftest import auth_headers


@pytest.fixture()
def fixture_data(db_session):
    data = directory_fixture.build(db_session)
    # Stewards, for /specialties/rename, PATCH /offices/{id} and
    # /quality-report -- the shared fixture only builds one staff user per
    # organization, which is not enough role for those routes.
    steward_a = User(
        org_id=data["org_a"].id, username="fixture_health_steward",
        email="fixture_health_steward@example.org", auth_email="fixture_health_steward@example.org",
        role=Role.steward,
    )
    steward_b = User(
        org_id=data["org_b"].id, username="fixture_clinic_steward",
        email="fixture_clinic_steward@example.org", auth_email="fixture_clinic_steward@example.org",
        role=Role.steward,
    )
    db_session.add_all([steward_a, steward_b])
    db_session.commit()
    data["steward_a"] = steward_a
    data["steward_b"] = steward_b
    return data


@pytest.fixture()
def api(db_session, fixture_data):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def h(user) -> dict:
    return auth_headers(user.email)


# --------------------------------------------------------------------------
# Matches: main specialty, office label, person label, listed token
# --------------------------------------------------------------------------

def test_main_specialty_from_own_text(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Cardiology"}, headers=h(fixture_data["user_a"]))
    assert resp.status_code == 200
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture Cardiology Office")
    assert row["specialty_match"] == {
        "tier": 0, "reason": "main", "label": "Cardiology", "people": [], "people_count": 0,
    }


def test_main_specialty_from_practice_when_text_blank(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Cardiology"}, headers=h(fixture_data["user_a"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture Cardiology Annex")
    assert row["specialty_match"] == {
        "tier": 0, "reason": "main", "label": "Cardiology", "people": [], "people_count": 0,
    }


def test_office_label_match(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture ENT and Allergy Office")
    assert row["specialty_match"] == {
        "tier": 1, "reason": "office_label", "label": "Allergy", "people": [], "people_count": 0,
    }


def test_person_label_match(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture ENT Associates")
    assert row["specialty_match"] == {
        "tier": 2, "reason": "person_label", "label": "Allergy",
        "people": ["Ana Lee, MD"], "people_count": 1,
    }


def test_listed_token_match(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_b"]))
    rows = {o["provider_name"]: o for o in resp.json()}
    assert rows["Fixture Clinic Allergy Office"]["specialty_match"]["reason"] == "main"
    assert rows["Fixture Clinic Allergy Sinus Office"]["specialty_match"] == {
        "tier": 1, "reason": "listed", "label": "Allergy", "people": [], "people_count": 0,
    }


def test_token_sql_agrees_with_python_tokens(api, fixture_data, db_session):
    """The token test: the SQL probe must agree with
    `routers/specialties.py`'s `_tokens` on a fixture list carrying double
    spaces, a leading space, a tab and a trailing comma -- "Allergy" matches
    "Allergy, Sinus" and "Sinus ,  Allergy", never "Allergy Immunotherapy"."""
    org = fixture_data["org_a"]
    cases = [
        "Allergy,Sinus",
        "Allergy, Sinus",
        " Allergy , Sinus ",
        "Allergy,  Sinus",
        "Allergy\t,\tSinus",
        "Allergy,",
        "Allergy Immunotherapy",
        "Sinus ,  Allergy",
    ]
    for i, raw in enumerate(cases):
        db_session.add(Office(
            org_id=org.id, provider_name=f"Fixture Token Case {i}", specialty="", subspecialty=raw,
        ))
    db_session.commit()

    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    matched_names = {o["provider_name"] for o in resp.json()}

    for i, raw in enumerate(cases):
        expected = any(t.lower() == "allergy" for t in py_tokens(raw))
        got = f"Fixture Token Case {i}" in matched_names
        assert got == expected, (i, raw, expected, got)


# --------------------------------------------------------------------------
# The reviewed name list
# --------------------------------------------------------------------------

def test_reviewed_list_short_forms(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)

    resp = api.get("/offices", params={"specialty": "Speech Therapy"}, headers=h(fixture_data["user_b"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture Clinic Speech Office")
    assert row["specialty_match"] == {
        "tier": 1, "reason": "listed", "label": "Speech", "people": [], "people_count": 0,
    }

    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_b"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture Clinic PT Office")
    assert row["specialty_match"]["label"] == "PT"


def test_reviewed_list_joint_name_is_main_tier(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    for specialty in ("Physical Therapy", "Occupational Therapy"):
        resp = api.get("/offices", params={"specialty": specialty}, headers=h(fixture_data["user_b"]))
        row = next(o for o in resp.json() if o["provider_name"] == "Fixture Clinic PT/OT Office")
        assert row["specialty_match"] == {
            "tier": 0, "reason": "main", "label": "PT/OT", "people": [], "people_count": 0,
        }


def test_unlisted_name_does_not_match(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    resp = api.get("/offices", params={"specialty": "Physiotherapy Services"}, headers=h(fixture_data["user_b"]))
    assert resp.json() == []


def test_reviewed_names_are_not_specialty_options(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    resp = api.get("/specialties", headers=h(fixture_data["user_b"]))
    values = {row["value"] for row in resp.json()}
    assert "PT" not in values
    assert "Speech" not in values
    assert "Physiotherapy" not in values


def test_aliases_file_reload_without_restart(api, fixture_data, tmp_path, monkeypatch):
    path = directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_b"]))
    assert any(o["provider_name"] == "Fixture Clinic PT Office" for o in resp.json())

    # Replaced, not restarted, and nothing is written to any row -- only the
    # next search's read of the file changes.
    path.write_text(json.dumps({"entries": [], "not_same": []}), encoding="utf-8")

    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_b"]))
    assert not any(o["provider_name"] == "Fixture Clinic PT Office" for o in resp.json())


# --------------------------------------------------------------------------
# A seeded office whose practice has no specialty
# --------------------------------------------------------------------------

def test_practice_without_specialty_found_only_by_label(api, fixture_data, db_session):
    org = fixture_data["org_a"]
    office = fixture_data["offices_a"]["rehab_1"]  # practice_rehab: specialty_id is None
    tag = Tag(org_id=org.id, tag_type="service", name="Massage Therapy")
    db_session.add(tag)
    db_session.flush()
    db_session.add(OfficeTag(org_id=org.id, office_id=office.id, tag_id=tag.id,
                              source_url="https://fixture.example/rehab-1"))
    db_session.commit()

    resp = api.get("/offices", params={"specialty": "Massage Therapy"}, headers=h(fixture_data["user_a"]))
    assert any(o["provider_name"] == "Fixture Rehab Office North" for o in resp.json())

    resp = api.get("/offices", params={"specialty": "Cardiology"}, headers=h(fixture_data["user_a"]))
    assert not any(o["provider_name"] == "Fixture Rehab Office North" for o in resp.json())


# --------------------------------------------------------------------------
# Misses
# --------------------------------------------------------------------------

def test_inactive_tag_does_not_match(api, fixture_data, db_session):
    fixture_data["tags_a"]["allergy_service"].is_active = False
    db_session.commit()
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture ENT and Allergy Office" not in names
    assert "Fixture ENT Associates" not in names


def test_another_org_does_not_leak_a_label_match(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_b"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture ENT and Allergy Office" not in names
    assert "Fixture ENT Associates" not in names


def test_percent_and_underscore_do_not_widen_match(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "C%rdiology"}, headers=h(fixture_data["user_a"]))
    assert resp.json() == []
    resp = api.get("/offices", params={"specialty": "Cardio_ogy"}, headers=h(fixture_data["user_a"]))
    assert resp.json() == []


def test_layer_only_label_does_not_match_its_offices(api, fixture_data):
    """A practice's or a place's own label never makes one of
    its offices match (two blocks in the fixture)."""
    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture Rehab Office North" not in names
    assert "Fixture Rehab Office South" not in names

    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture Hospital Office" not in names


def test_dropped_token_stops_matching(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    office = fixture_data["offices_b"]["listed_pt"]
    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_b"]))
    assert any(o["id"] == office.id for o in resp.json())

    resp = api.patch(f"/offices/{office.id}", json={"subspecialty": ""}, headers=h(fixture_data["steward_b"]))
    assert resp.status_code == 200

    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_b"]))
    assert not any(o["id"] == office.id for o in resp.json())


def test_subspecialty_delete_stops_token_matching(api, fixture_data):
    office = fixture_data["offices_b"]["listed_allergy_sinus"]
    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_b"]))
    assert any(o["id"] == office.id for o in resp.json())

    resp = api.delete("/subspecialties/Allergy", headers=h(fixture_data["steward_b"]))
    assert resp.status_code == 200

    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_b"]))
    assert office.id not in {o["id"] for o in resp.json()}


# --------------------------------------------------------------------------
# A pure specialty rename carries its same-named label
# --------------------------------------------------------------------------

def test_pure_rename_carries_office_label(api, fixture_data, db_session):
    org = fixture_data["org_a"]
    office = fixture_data["offices_a"]["rehab_1"]
    tag = fixture_data["tags_a"]["pt_service"]  # named "Physical Therapy"
    db_session.add(OfficeTag(org_id=org.id, office_id=office.id, tag_id=tag.id,
                              source_url="https://fixture.example/rehab-1-pt"))
    db_session.commit()

    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_a"]))
    assert any(o["id"] == office.id for o in resp.json())

    resp = api.patch(
        "/specialties/rename", json={"old_value": "Physical Therapy", "new_value": "Occupational Therapy"},
        headers=h(fixture_data["steward_a"]),
    )
    assert resp.status_code == 200

    resp = api.get("/offices", params={"specialty": "Occupational Therapy"}, headers=h(fixture_data["user_a"]))
    assert any(o["id"] == office.id for o in resp.json())

    resp = api.get("/offices", params={"specialty": "Physical Therapy"}, headers=h(fixture_data["user_a"]))
    assert not any(o["id"] == office.id for o in resp.json())


# --------------------------------------------------------------------------
# specialty_match / derived, null cases
# --------------------------------------------------------------------------

def test_specialty_match_null_without_a_specialty_query(api, fixture_data):
    resp = api.get("/offices", headers=h(fixture_data["user_a"]))
    assert resp.json()
    for row in resp.json():
        assert row["specialty_match"] is None


def test_derived_values_seeded_vs_unlinked(api, fixture_data):
    resp = api.get("/offices", headers=h(fixture_data["user_a"]))
    by_name = {o["provider_name"]: o for o in resp.json()}
    linked = by_name["Fixture Cardiology Annex"]
    assert linked["derived"] == {"specialty": "Cardiology", "town": "Fixture Town", "region": ""}
    unlinked = by_name["Fixture Cardiology Satellite"]
    assert unlinked["derived"] is None


def test_flat_and_grouped_return_same_office_set(api, fixture_data):
    flat = api.get("/offices", params={"specialty": "Cardiology"}, headers=h(fixture_data["user_a"]))
    flat_ids = {o["id"] for o in flat.json()}
    grouped = api.get("/offices/groups", params={"specialty": "Cardiology"}, headers=h(fixture_data["user_a"]))
    grouped_ids = {s["id"] for g in grouped.json() for s in g["sites"]}
    assert flat_ids and flat_ids == grouped_ids
    for g in grouped.json():
        for s in g["sites"]:
            assert s["specialty_match"] is not None


def test_person_same_named_service_and_subspecialty_tag_counted_once(api, fixture_data, db_session):
    org = fixture_data["org_a"]
    tag2 = Tag(org_id=org.id, tag_type="subspecialty", name="Allergy")
    db_session.add(tag2)
    db_session.flush()
    db_session.add(ProviderTag(
        org_id=org.id, provider_id=fixture_data["providers_a"]["lee"].id, tag_id=tag2.id,
        source_url="https://fixture.example/dr-lee-2",
    ))
    db_session.commit()

    resp = api.get("/offices", params={"specialty": "Allergy"}, headers=h(fixture_data["user_a"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture ENT Associates")
    assert row["specialty_match"]["people_count"] == 1
    assert row["specialty_match"]["people"] == ["Ana Lee, MD"]


# --------------------------------------------------------------------------
# Town and region
# --------------------------------------------------------------------------

def test_town_found_by_own_text(api, fixture_data):
    resp = api.get("/offices", params={"locations": "Fixture Town"}, headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture Cardiology Office" in names
    assert "Fixture Cardiology Annex" in names


def test_region_via_clinic_mapping(api, fixture_data, db_session):
    db_session.add(LocationMapping(org_id=fixture_data["org_a"].id, town="Fixture Town", region="Orrisvale"))
    db_session.commit()

    resp = api.get("/offices", params={"locations": "Orrisvale"}, headers=h(fixture_data["user_a"]))
    row = next(o for o in resp.json() if o["provider_name"] == "Fixture Cardiology Annex")
    assert row["derived"]["region"] == "Orrisvale"


def test_own_region_text_wins_over_mapping(api, fixture_data, db_session):
    office = fixture_data["offices_a"]["roster_post_c12"]
    office.region = "Custom Region"
    db_session.commit()

    resp = api.get("/offices", params={"locations": "Custom Region"}, headers=h(fixture_data["user_a"]))
    assert any(o["id"] == office.id for o in resp.json())


def test_moved_office_drops_its_stale_town(api, fixture_data):
    office = fixture_data["offices_a"]["stage1"]
    resp = api.patch(f"/offices/{office.id}", json={"location": "New Unmapped Town"},
                      headers=h(fixture_data["steward_a"]))
    assert resp.status_code == 200

    resp = api.get("/offices", params={"locations": "Fixture Town"}, headers=h(fixture_data["user_a"]))
    assert not any(o["id"] == office.id for o in resp.json())

    resp = api.get("/offices", params={"locations": "New Unmapped Town"}, headers=h(fixture_data["user_a"]))
    assert any(o["id"] == office.id for o in resp.json())


def test_unlinked_office_behaves_exactly_as_today(api, fixture_data):
    resp = api.get("/offices", params={"locations": "Fixture Town"}, headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture Cardiology Satellite" not in names  # unlinked; own text is a building name


# --------------------------------------------------------------------------
# Names and people
# --------------------------------------------------------------------------

def test_alias_matches_but_never_the_legal_name(api, fixture_data):
    resp = api.get("/offices", params={"name": "Sunrise Health"}, headers=h(fixture_data["user_a"]))
    assert resp.json()
    resp = api.get("/offices", params={"name": "Fixture Health System, Inc."}, headers=h(fixture_data["user_a"]))
    assert resp.json() == []


def test_person_search_by_name(api, fixture_data):
    resp = api.get("/offices", params={"name": "Ana Lee", "search_field": "person"},
                    headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture ENT Associates" in names


def test_person_search_by_npi(api, fixture_data):
    resp = api.get("/offices", params={"name": "9234567893", "search_field": "person"},
                    headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture ENT Associates" in names


def test_person_search_npi_requires_exactly_ten_digits(api, fixture_data):
    resp = api.get("/offices", params={"name": "123456789", "search_field": "person"},
                    headers=h(fixture_data["user_a"]))
    names = {o["provider_name"] for o in resp.json()}
    assert "Fixture ENT Associates" not in names


# --------------------------------------------------------------------------
# OfficeQuery.specialty's cap
# --------------------------------------------------------------------------

def test_specialty_over_200_characters_is_refused(api, fixture_data):
    resp = api.get("/offices", params={"specialty": "x" * 201}, headers=h(fixture_data["user_a"]))
    assert resp.status_code == 422


# --------------------------------------------------------------------------
# /specialties counts
# --------------------------------------------------------------------------

def test_specialty_counts_equal_a_search_per_option(api, fixture_data, tmp_path, monkeypatch):
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    resp = api.get("/specialties", headers=h(fixture_data["user_b"]))
    options = resp.json()
    assert options  # a seeded clinic's options are not 0

    for opt in options:
        search = api.get(
            "/offices", params={"specialty": opt["value"], "include_closed": "true"},
            headers=h(fixture_data["user_b"]),
        )
        assert len(search.json()) == opt["count"], opt


# --------------------------------------------------------------------------
# quality-report's unmapped_locations reads an untouched linked office's
# town by town_id

def test_unmapped_locations_reads_town_id_not_stale_text(api, fixture_data, db_session):
    org = fixture_data["org_a"]
    db_session.add(LocationMapping(org_id=org.id, town="Fixture Town", region="Orrisvale"))
    # Linked and untouched, but its own `location` text is a building name,
    # not a town -- with a facility link so this path is
    # actually exercised.
    office = Office(
        org_id=org.id, provider_name="Fixture Synthetic Linked Office", specialty="",
        location="Fixture Medical Building",
        group_id=fixture_data["group_a"].id, practice_id=fixture_data["practices_a"]["cardiology"].id,
        facility_id=fixture_data["facilities_a"]["building"].id, town_id=fixture_data["town_a"].id,
    )
    db_session.add(office)
    db_session.commit()

    resp = api.get("/quality-report", headers=h(fixture_data["steward_a"]))
    unmapped_ids = {row["office_id"] for row in resp.json()["unmapped_locations"]}
    assert office.id not in unmapped_ids


def test_unmapped_locations_still_flags_a_real_gap(api, fixture_data, db_session):
    office = Office(org_id=fixture_data["org_a"].id, provider_name="Fixture No Mapping Office",
                     specialty="", location="Nowhere Town")
    db_session.add(office)
    db_session.commit()

    resp = api.get("/quality-report", headers=h(fixture_data["steward_a"]))
    unmapped_ids = {row["office_id"] for row in resp.json()["unmapped_locations"]}
    assert office.id in unmapped_ids
