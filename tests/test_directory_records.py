"""The four detail shapes -- GroupRecord, PlaceRecord, PersonRecord,
OfficeDirectory."""
from __future__ import annotations

import json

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


def test_group_record(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    group_id = fixture_data["group_a"].id
    resp = client.get(f"/directory/groups/{group_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "Fixture Health System"
    alias_names = {a["alias"] for a in body["aliases"]}
    assert "Sunrise Health" in alias_names
    assert "Fixture Health System, Inc." not in alias_names  # the legal-name alias, excluded
    practice_names = {p["name"] for p in body["practices"]}
    assert "Fixture Cardiology Group" in practice_names
    assert body["places_total"] >= 2


def test_group_record_missing_id_404(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    resp = client.get("/directory/groups/999999")
    assert resp.status_code == 404


def test_group_record_other_org_id_also_404(db_session, fixture_data):
    """An id from another organization and a missing id both answer 404, and
    the two are indistinguishable."""
    client = _client(db_session, fixture_data["user_b"])
    group_id = fixture_data["group_a"].id
    resp = client.get(f"/directory/groups/{group_id}")
    assert resp.status_code == 404


def test_place_record(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    facility_id = fixture_data["facilities_a"]["building"].id
    resp = client.get(f"/directory/places/{facility_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "Fixture Medical Building"
    assert body["group"]["name"] == "Fixture Health System"
    office_names = {o["name"] for o in body["offices"]}
    assert "Fixture Cardiology Office" in office_names


def test_person_record_npi_citation(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    provider_id = fixture_data["providers_a"]["lee"].id
    resp = client.get(f"/directory/people/{provider_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["npi"] == "9234567893"
    assert body["npi_citation"]["registry"] is True
    # A clinic caller reads "matched in the
    # national NPI registry" and its date; the citation's host is left out.
    assert body["npi_citation"]["retrieved_at"] is not None
    assert "host" not in body["npi_citation"]
    office_names = {w["office_name"] for w in body["works_at"]}
    assert "Fixture ENT Associates" in office_names


def test_person_record_no_npi(db_session, fixture_data):
    """A person with no NPI reads blank; nothing is guessed."""
    from app.models import Provider
    provider = Provider(org_id=fixture_data["org_a"].id, full_name="No Npi Person",
                         first_name="No", last_name="Person")
    db_session.add(provider)
    db_session.commit()

    client = _client(db_session, fixture_data["user_a"])
    resp = client.get(f"/directory/people/{provider.id}")
    body = resp.json()
    assert body["npi"] == ""
    assert body["npi_citation"] is None


def test_office_directory(db_session, fixture_data):
    client = _client(db_session, fixture_data["user_a"])
    office_id = fixture_data["offices_a"]["stage1"].id
    resp = client.get(f"/directory/offices/{office_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["group"]["name"] == "Fixture Health System"
    assert body["practice"]["name"] == "Fixture Cardiology Group"
    assert body["place"]["name"] == "Fixture Medical Building"


def test_no_response_leaks_legal_name_or_free_text(db_session, fixture_data):
    """A marker scan of every response body finds no legal_name value, no
    alias equal to it, and no free-text key."""
    client = _client(db_session, fixture_data["user_a"])
    group_id = fixture_data["group_a"].id
    facility_id = fixture_data["facilities_a"]["building"].id
    provider_id = fixture_data["providers_a"]["lee"].id
    office_id = fixture_data["offices_a"]["stage1"].id

    bodies = [
        client.get(f"/directory/groups/{group_id}").text,
        client.get(f"/directory/places/{facility_id}").text,
        client.get(f"/directory/people/{provider_id}").text,
        client.get(f"/directory/offices/{office_id}").text,
        client.get("/directory/search", params={"specialty": "Cardiology"}).text,
    ]
    for body in bodies:
        assert "Fixture Health System, Inc." not in body
        # "reason" is not checked here: SpecialtyMatch legitimately has a
        # match-tier "reason" field (main/office_label/listed/person_label).
        # Free text is office notes, closure reason/notes and
        # custom-column values -- none of these response shapes carry any of
        # those keys at all.
        for key in ('"notes"', '"custom"'):
            assert key not in body


def test_inherited_tags_place_counts_toward_organization_not_practice(db_session, fixture_data):
    """A place tag counts for the organization, not the practice."""
    client = _client(db_session, fixture_data["user_a"])
    group_id = fixture_data["group_a"].id
    resp = client.get(f"/directory/groups/{group_id}")
    body = resp.json()
    group_tag_names = {t["tag"]["name"] for t in body["tags"]}
    assert "Allergy" in group_tag_names  # from the hospital campus's facility_tags row

    practice = next(p for p in body["practices"] if p["name"] == "Fixture Cardiology Group")
    practice_tag_names = {t["tag"]["name"] for t in practice["tags"]}
    assert "Allergy" not in practice_tag_names
