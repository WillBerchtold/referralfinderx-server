"""The hidden-categories mechanism applies its keep rules (with a filled list: tests/fixtures/reserved-categories.json).

`app/reserved_read.py` hides an office when every specialty it names is
hidden (Dentistry -> general_dentistry). The list's
`office_kind_keep` patterns (infusion, oral surgery and the dental
specialties, special-care dentistry) are never a hidden kind: an office whose
own name, or one of its live subspecialty names, matches one stays shown.
Plain general dentistry stays hidden.
"""
from __future__ import annotations

import json
import logging
import re

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from app import reserved_read
from app.models import Office, OfficeSubspecialty, Subspecialty

from .conftest import RESERVED_EXAMPLE, auth_headers

pytestmark = pytest.mark.usefixtures("filled_reserved_list")

STAFF = auth_headers("staff@example.org")
TOWN = "New Berlin"  # a mapped town; the seeded Rivenmoor Cardio is there too
REGION = "Waukesha County"

# One sample name per keep pattern in the switch file. A pattern added to the
# file without a sample here fails `test_every_keep_pattern_has_a_sample`.
SAMPLES = {
    r"\boral (?:and maxillofacial )?surg": "Paddock Lake Oral and Maxillofacial Surgery",
    r"\borthodont": "Hopkinton Orthodontics",
    r"\bperiodont": "Ashaway Periodontal Associates",
    r"\bendodont": "Twin Lakes Endodontic Specialists",
    r"\bprosthodont": "Bradford Prosthodontics",
    r"\bpediatric dent": "New Berlin Pediatric Dentistry",
    r"\binfusion\b": "Harbour Infusion Suite",
    r"\boral medicine\b": "Harbour Oral Medicine Clinic",
    r"\bspecial[- ]?(?:care|needs) dent": "Tarnwell Health Special Needs Dentistry",
    r"\boral (?:and maxillofacial )?(?:pathology|radiology)\b": "Harbour Oral Pathology",
    r"\bdental anesthesi": "Harbour Dental Anesthesiology",
}

KEPT_BY_NAME = {
    "pediatric": "New Berlin Pediatric Dentistry",
    "special_care": "Tarnwell Health Special Care Dentistry Clinic",
    "special_needs": "Tarnwell Health Special Needs Dentistry",
    "upper_double_space": "PEDIATRIC  DENTISTRY OF CALEDONIA",
    "hyphen": "Special-Care Dentistry of Hope Valley",
    "lower": "special needs dentistry at harbour",
}
STILL_HIDDEN = {
    "family": "Smith Family Dentistry",
    "group": "Bright Smiles Dental Group",
}


def _keep_patterns_in_file() -> list[str]:
    doc = json.loads(RESERVED_EXAMPLE.read_text(encoding="utf-8"))
    return list(doc["office_kind_keep"])


def _office(org_id, name, specialty="Dentistry"):
    return Office(org_id=org_id, provider_name=name, specialty=specialty, location=TOWN, region=REGION)


@pytest.fixture()
def dental(db_session, seeded):
    org_id = seeded["org"].id
    rows = {k: _office(org_id, n) for k, n in {**KEPT_BY_NAME, **STILL_HIDDEN}.items()}
    rows["sub_pedi"] = _office(org_id, "Harbour Kids Teeth")
    rows["sub_oral"] = _office(org_id, "Harbour Jaw Clinic")
    rows["sub_retired"] = _office(org_id, "Harbour Tooth Place")
    rows["text_sub"] = _office(org_id, "Harbour Smile Studio")
    rows["text_sub"].subspecialty = "Orthodontics"
    rows["cardio"] = _office(org_id, "Hopkinton Heart", specialty="Cardiology")
    db_session.add_all(rows.values())
    db_session.flush()
    pedi = Subspecialty(org_id=org_id, name="Pediatric Dentistry")
    oral = Subspecialty(org_id=org_id, name="Oral Surgery")
    retired = Subspecialty(org_id=org_id, name="Endodontics", is_active=False)
    db_session.add_all([pedi, oral, retired])
    db_session.flush()
    db_session.add_all([
        OfficeSubspecialty(office_id=rows["sub_pedi"].id, subspecialty_id=pedi.id),
        OfficeSubspecialty(office_id=rows["sub_oral"].id, subspecialty_id=oral.id),
        OfficeSubspecialty(office_id=rows["sub_retired"].id, subspecialty_id=retired.id),
    ])
    db_session.commit()
    return {"org_id": org_id, "rows": rows}


SHOWN = tuple(KEPT_BY_NAME) + ("sub_pedi", "sub_oral", "text_sub", "cardio")
HIDDEN = tuple(STILL_HIDDEN) + ("sub_retired",)


def _shown_ids(db, org_id) -> set:
    return {i for (i,) in db.execute(select(Office.id).where(Office.org_id == org_id,
                                                            reserved_read.shown(org_id)))}


# --- the predicate itself ---------------------------------------------------


def test_the_predicate_keeps_and_hides_the_right_offices(db_session, dental):
    ids = _shown_ids(db_session, dental["org_id"])
    rows = dental["rows"]
    for key in SHOWN:
        assert rows[key].id in ids, (key, rows[key].provider_name)
    for key in HIDDEN:
        assert rows[key].id not in ids, (key, rows[key].provider_name)


@pytest.mark.parametrize("key", SHOWN)
def test_is_hidden_answers_false_for_a_kept_office(db_session, dental, key):
    assert reserved_read.is_hidden(db_session, dental["org_id"], dental["rows"][key].id) is False


@pytest.mark.parametrize("key", HIDDEN)
def test_is_hidden_answers_true_for_general_dentistry(db_session, dental, key):
    assert reserved_read.is_hidden(db_session, dental["org_id"], dental["rows"][key].id) is True


# --- every pattern in the file works in SQL ---------------------------------


def test_every_keep_pattern_has_a_sample():
    assert set(_keep_patterns_in_file()) == set(SAMPLES), "add a sample name for each office_kind_keep pattern"


def test_every_keep_pattern_translates():
    keep = reserved_read.keep_rule()
    assert keep.skipped == (), f"untranslatable keep patterns: {keep.skipped}"
    assert set(keep.patterns) == set(_keep_patterns_in_file())


@pytest.mark.parametrize("pattern", sorted(SAMPLES))
def test_each_pattern_keeps_its_sample(db_session, seeded, pattern):
    assert re.search(pattern, SAMPLES[pattern], re.IGNORECASE), "sample must match its own pattern"
    org_id = seeded["org"].id
    office = _office(org_id, SAMPLES[pattern], specialty="Dentistry")
    plain = _office(org_id, "Plain Tooth Office", specialty="Dentistry")
    db_session.add_all([office, plain])
    db_session.commit()
    ids = _shown_ids(db_session, org_id)
    assert office.id in ids and plain.id not in ids


def test_the_postgres_form_uses_word_boundaries_and_case_insensitive_match():
    keep = reserved_read.keep_rule()
    assert r"\y" in keep.pg and r"\b" not in keep.pg
    assert r"\b" in keep.py and r"\y" not in keep.py
    sql = str(select(Office.id).where(reserved_read.shown("o")).compile(dialect=postgresql.dialect()))
    assert "~*" in sql
    lite = str(select(Office.id).where(reserved_read.shown("o")).compile(dialect=sqlite.dialect()))
    assert "REGEXP" in lite


@pytest.mark.parametrize("pattern,py,pg", [
    (r"\bpediatric dent", r"\bpediatric\s+dent", r"\ypediatric\s+dent"),
    (r"\bspecial[- ]?(?:care|needs) dent", r"\bspecial[-\s]?(?:care|needs)\s+dent",
     r"\yspecial[-\s]?(?:care|needs)\s+dent"),
    (r"\binfusion\b", r"\binfusion\b", r"\yinfusion\y"),
    (r"\boral ?surg", r"\boral(?:\s+)?surg", r"\yoral(?:\s+)?surg"),
])
def test_translation_examples(pattern, py, pg):
    assert reserved_read.translate_keep_pattern(pattern) == (py, pg)


@pytest.mark.parametrize("pattern", [
    r"(?<=oral )surgery",      # lookbehind
    r"(oral)\1",               # back-reference
    r"[\b]oral",               # \b inside a class means backspace
    r"\Aoral",                 # anchors Postgres spells differently
    r"oral.*?surgery",         # lazy quantifier
    r"(?i)oral",               # inline flag
    r"(?P<x>oral)",            # named group
    r"oral(",                  # not a regex at all
])
def test_an_unsafe_pattern_is_refused(pattern):
    assert reserved_read.translate_keep_pattern(pattern) is None


def test_an_unsafe_pattern_is_logged_once_and_skipped(caplog):
    caplog.set_level(logging.WARNING, logger="app.reserved_read")
    keep = reserved_read._build_keep([r"\borthodont", r"(?<=oral )surgery"])
    assert keep.skipped == (r"(?<=oral )surgery",)
    assert keep.patterns == (r"\borthodont",)
    assert sum("(?<=oral )surgery" in r.getMessage() for r in caplog.records) == 1


def test_an_office_with_a_shown_specialty_is_unchanged(db_session, dental):
    assert dental["rows"]["cardio"].id in _shown_ids(db_session, dental["org_id"])


# --- the reads a clinic sees ------------------------------------------------


def test_the_office_list_shows_kept_and_hides_general(client, dental):
    listed = {r["id"] for r in client.get("/offices", params={"limit": 1000}, headers=STAFF).json()}
    rows = dental["rows"]
    assert {rows[k].id for k in SHOWN} <= listed
    assert not {rows[k].id for k in HIDDEN} & listed


def test_a_name_search_finds_the_pediatric_office(client, dental):
    name = "New Berlin Pediatric Dentistry"
    found = client.get("/offices", params={"name": name}, headers=STAFF).json()
    assert [r["provider_name"] for r in found] == [name]
    resp = client.get("/directory/search", params={"name": name}, headers=STAFF)
    assert resp.status_code == 200 and resp.headers["X-Total-Site-Count"] == "1"
    assert name in resp.text
    for hidden in STILL_HIDDEN.values():
        resp = client.get("/directory/search", params={"name": hidden}, headers=STAFF)
        assert resp.headers["X-Total-Site-Count"] == "0"


def test_the_search_tree_carries_the_kept_offices(client, dental):
    resp = client.get("/directory/search", params={"limit": 200}, headers=STAFF)
    assert resp.status_code == 200
    for name in ("New Berlin Pediatric Dentistry", "Tarnwell Health Special Needs Dentistry", "Harbour Kids Teeth"):
        assert name in resp.text
    for name in (*STILL_HIDDEN.values(), "Harbour Tooth Place"):
        assert name not in resp.text


def test_the_filter_counts_count_the_kept_offices(client, dental):
    counts = client.get("/directory/filter-counts", headers=STAFF).json()
    towns = {t["value"]: t["count"] for t in counts["towns"]}
    assert towns.get(TOWN) == len(SHOWN) + 1  # + the seeded Rivenmoor Cardio


@pytest.mark.parametrize("key", ["pediatric", "special_needs", "sub_pedi", "sub_oral"])
def test_by_id_the_kept_office_reads(client, dental, key):
    oid = dental["rows"][key].id
    assert client.get(f"/offices/{oid}", headers=STAFF).status_code == 200
    assert client.get(f"/directory/offices/{oid}", headers=STAFF).status_code == 200


@pytest.mark.parametrize("key", HIDDEN)
def test_by_id_general_dentistry_still_answers_missing(client, dental, key):
    oid = dental["rows"][key].id
    assert client.get(f"/offices/{oid}", headers=STAFF).status_code == 404
    assert client.get(f"/directory/offices/{oid}", headers=STAFF).status_code == 404
