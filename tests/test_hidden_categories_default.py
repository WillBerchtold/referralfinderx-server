"""Nothing a clinic loads or types is hidden by default.

The hidden-categories list (app/reserved_read.py) ships empty: an office in any specialty -- primary care, general
dentistry, pediatrics, imaging -- shows in the office list, search, the filter counts and the specialty pickers, by
id and in every route, and the vocabulary offers those specialties as standard picks. A deployment can still name a
filled list (RESERVED_CATEGORIES_FILE), and then the same offices are hidden again.
"""
from __future__ import annotations

import json

import pytest

from app import reserved_read, vocabulary
from app.models import Office, OfficeSpecialty, Specialty, Status

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")


@pytest.fixture()
def offices(db_session, seeded):
    org_id = seeded["org"].id
    fam = Specialty(org_id=org_id, name="Family Medicine")
    db_session.add(fam)
    db_session.flush()
    rows = {
        "Harbour Primary Care": dict(specialty="Primary Care", new_patients=Status.accepted),
        "Harbour Family Practice": dict(specialty="", specialty_id=fam.id),
        "Harbour Smiles": dict(specialty="Dentistry"),
        "Harbour Kids": dict(specialty="Pediatrics"),
        "Harbour Pictures": dict(specialty="Radiology"),
    }
    made = {}
    for name, extra in rows.items():
        made[name] = Office(org_id=org_id, provider_name=name, location="Waukesha", region="Waukesha County", **extra)
        db_session.add(made[name])
    db_session.flush()
    db_session.add(OfficeSpecialty(org_id=org_id, office_id=made["Harbour Family Practice"].id,
                                   specialty_id=fam.id, is_main=True, position=0))
    db_session.commit()
    return made


def test_the_shipped_list_is_empty():
    assert reserved_read.reserved_names() == frozenset()
    assert reserved_read.keep_rule().patterns == ()
    doc = json.loads(reserved_read.RESERVED_FILE.read_text(encoding="utf-8"))
    assert doc["entries"] == []


def test_every_office_shows_in_lists_search_and_by_id(client, offices):
    listed = {r["provider_name"] for r in client.get("/offices", params={"limit": 500}, headers=STAFF).json()}
    assert set(offices) <= listed
    search = client.get("/directory/search", params={"limit": 200}, headers=STAFF)
    for name in offices:
        assert name in search.text
    assert int(search.headers["X-Total-Site-Count"]) >= len(offices)
    for office in offices.values():
        assert client.get(f"/offices/{office.id}", headers=STAFF).status_code == 200
        assert client.get(f"/directory/offices/{office.id}", headers=STAFF).status_code == 200


def test_the_counts_and_the_specialty_pickers_include_them(client, offices):
    counts = json.dumps(client.get("/directory/filter-counts", headers=STAFF).json())
    for value in ("Primary Care", "Dentistry", "Pediatrics", "Radiology"):
        assert value in counts
    options = {o["value"]: o["count"] for o in client.get("/specialties", headers=STAFF).json()}
    assert options.get("Primary Care") == 1 and options.get("Dentistry") == 1 and options.get("Family Medicine") == 1


def test_the_vocabulary_offers_them_as_standard_names():
    for key in ("specialty:family-medicine", "specialty:pediatrics", "specialty:radiology",
                "subspecialty:pediatric-radiology"):
        found = vocabulary.entry(key)
        assert found is not None and found.reserved is False, key
    assert "Family Medicine" in [e.canonical for e, _ in vocabulary.suggest("specialty", "Family")]


def test_a_deployment_can_still_fill_the_list(client, offices, filled_reserved_list):
    assert "family medicine" in reserved_read.reserved_names()
    listed = {r["provider_name"] for r in client.get("/offices", params={"limit": 500}, headers=STAFF).json()}
    assert not set(offices) & listed
    assert vocabulary.entry("specialty:family-medicine").reserved is True
    assert vocabulary.entry("subspecialty:pediatric-radiology").reserved is True
    assert "Family Medicine" not in [e.canonical for e, _ in vocabulary.suggest("specialty", "Family")]


def test_a_named_file_that_is_missing_hides_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("RESERVED_CATEGORIES_FILE", str(tmp_path / "missing.json"))
    assert reserved_read.reserved_names() == frozenset()
