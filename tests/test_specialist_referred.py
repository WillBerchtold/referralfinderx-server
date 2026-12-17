"""Specialties usually referred by a specialist.

The list is a byte copy of the data engine's specialist-referred list,
shipped as `app/vocabulary_sources/specialist_referred.json`; its sha256 is
pinned here (`test_the_shipped_list_is_pinned`). Every specialty object the app reads
carries `specialist_referred: {referred_by, note} | null`, `note` exactly
"Usually referred by a specialist ({referred_by})", matched by key, or by name
or also_named ignoring case.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app import specialist_referred as SR
from app import vocabulary
from app.directory_schemas import SpecialtyName
from app.models import Office, Specialty, Subspecialty

from .conftest import auth_headers
from .test_record_specialties_and_npi import _staff, api, shaped  # noqa: F401  (fixtures reused)

ROOT = Path(__file__).resolve().parent.parent
COPY = ROOT / "app" / "vocabulary_sources" / "specialist_referred.json"
# The sha256 of the shipped list. A change to the file moves this pin in the same commit.
SHIPPED_SHA256 = "9195d5f7c3c8f9448f60b3a14d870b9eb1e372f075759221ede7708a81d11398"

NEURO = {"referred_by": "ophthalmology or neurology",
         "note": "Usually referred by a specialist (ophthalmology or neurology)"}

LITE = auth_headers("lite@example.org")
STEWARD = auth_headers("steward@example.org")


@pytest.fixture(autouse=True)
def _fresh_cache():
    SR.reset_cache_for_tests()
    vocabulary.reset_cache_for_tests()
    yield
    SR.reset_cache_for_tests()
    vocabulary.reset_cache_for_tests()


# --- the copy -----------------------------------------------------------------


def test_the_shipped_list_is_pinned():
    assert hashlib.sha256(COPY.read_bytes()).hexdigest() == SHIPPED_SHA256, (
        "app/vocabulary_sources/specialist_referred.json changed: move this pin with it")


def test_the_files_sentence_is_the_standard_sentence():
    doc = json.loads(COPY.read_text(encoding="utf-8"))
    assert doc["note"] == SR.NOTE_TEMPLATE == "Usually referred by a specialist ({referred_by})"
    assert len(doc["entries"]) == 29


def test_every_entry_reads_back_by_its_key_and_its_name():
    doc = json.loads(COPY.read_text(encoding="utf-8"))
    for e in doc["entries"]:
        want = {"referred_by": e["referred_by"],
                "note": f"Usually referred by a specialist ({e['referred_by']})"}
        assert SR.for_name("", e["key"]) == want, e["key"]
        assert SR.for_name(e["name"]) == want, e["name"]


# --- matching -----------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "Neuro Ophthalmology", "neuro ophthalmology", "NEURO OPHTHALMOLOGY", "  Neuro   Ophthalmology ",
    "Neuro-ophthalmology", "neuro-OPHTHALMOLOGY",  # also_named, any case
])
def test_by_name_or_also_named_ignoring_case(name):
    assert SR.for_name(name) == NEURO


def test_by_key_whatever_the_name():
    assert SR.for_name("Neuro Eye Clinic", "subspecialty:neuro-ophthalmology") == NEURO
    # A key the list does not hold falls back to the name.
    assert SR.for_name("Neuro-ophthalmology", "subspecialty:not-on-the-list") == NEURO


def test_by_the_key_a_vocabulary_spelling_names():
    # vocabulary.json: "Mohs" replaces -> procedure:mohs-surgery; "Neurovascular"
    # replaces -> subspecialty:vascular-neurology. Neither is a name in the list.
    assert SR.for_name("Mohs") == {"referred_by": "dermatology",
                                   "note": "Usually referred by a specialist (dermatology)"}
    assert SR.for_name("neurovascular")["referred_by"] == "the stroke team or neurology"


@pytest.mark.parametrize("name", ["Cardiology", "Family Medicine", "", None, "Oncology",
                                  "Interventional Pulmonology"])  # not_yet_in_vocabulary is not an entry
def test_anything_else_is_null(name):
    assert SR.for_name(name) is None


def test_a_joint_name_never_matches(tmp_path, monkeypatch):
    vocab = {"schema": 1, "entries": [
        {"key": "subspecialty:electrophysiology", "kind": "subspecialty", "canonical": "Electrophysiology"},
        {"key": "specialty:cardiology", "kind": "specialty", "canonical": "Cardiology"},
        {"key": "specialty:cardiology-and-ep", "kind": "specialty", "canonical": "Cardiology & EP",
         "rule": "joint", "stands_for": ["specialty:cardiology", "subspecialty:electrophysiology"]},
    ]}
    path = tmp_path / "vocabulary.json"
    path.write_text(json.dumps(vocab), encoding="utf-8")
    monkeypatch.setattr(vocabulary, "DEFAULT_PATH", path)
    vocabulary.reset_cache_for_tests()
    assert SR.for_name("Cardiology & EP") is None
    assert SR.for_name("Electrophysiology")["referred_by"] == "cardiology"


def test_each_answer_is_a_fresh_dict():
    one = SR.for_name("Epilepsy")
    one["note"] = "changed"
    assert SR.for_name("Epilepsy")["note"] == "Usually referred by a specialist (neurology)"


# --- a bad or missing file ----------------------------------------------------


def _write(path: Path, doc) -> None:
    path.write_text(json.dumps(doc) if not isinstance(doc, str) else doc, encoding="utf-8")


def _doc(entries, note=SR.NOTE_TEMPLATE):
    return {"note": note, "entries": entries}


ONC = {"key": "specialty:oncology", "kind": "specialty", "name": "Oncology", "also_named": ["Cancer Care"],
       "referred_by": "a test team"}


def test_a_file_that_will_not_parse_keeps_the_last_good_list(tmp_path, monkeypatch):
    path = tmp_path / "specialist_referred.json"
    monkeypatch.setattr(SR, "SPECIALIST_REFERRED_FILE", path)
    _write(path, _doc([ONC]))
    assert SR.for_name("cancer care")["referred_by"] == "a test team"
    _write(path, "{not json at all")
    assert SR.for_name("Oncology")["referred_by"] == "a test team"
    # A changed sentence is refused too (the contract cannot drift).
    _write(path, _doc([ONC], note="Something else ({referred_by})!"))
    assert SR.for_name("Oncology")["note"] == "Usually referred by a specialist (a test team)"


def test_a_missing_file_is_an_empty_list(tmp_path, monkeypatch):
    monkeypatch.setattr(SR, "SPECIALIST_REFERRED_FILE", tmp_path / "absent.json")
    assert SR.for_name("Neuro-ophthalmology") is None


def test_a_missing_file_is_logged_once_at_error_level(tmp_path, monkeypatch, caplog):
    path = tmp_path / "specialist_referred.json"
    monkeypatch.setattr(SR, "SPECIALIST_REFERRED_FILE", path)
    caplog.set_level("ERROR", logger=SR.logger.name)
    assert SR.for_name("Oncology") is None
    assert SR.for_name("Oncology") is None
    missing = [r for r in caplog.records if r.levelname == "ERROR" and "is missing" in r.getMessage()]
    assert len(missing) == 1  # once, not on every read
    # The file comes back: it is read again and nothing more is logged.
    _write(path, _doc([ONC]))
    assert SR.for_name("Oncology")["referred_by"] == "a test team"
    # It goes away again: one more line, and the last good list stays in use.
    path.unlink()
    assert SR.for_name("Oncology")["referred_by"] == "a test team"
    assert SR.for_name("Oncology")["referred_by"] == "a test team"
    missing = [r for r in caplog.records if r.levelname == "ERROR" and "is missing" in r.getMessage()]
    assert len(missing) == 2


# --- the response models ------------------------------------------------------


def test_specialty_name_carries_the_field_and_never_the_key():
    item = SpecialtyName.model_validate({"name": "Gynecologic Oncology", "main": True})
    assert item.model_dump() == {"name": "Gynecologic Oncology", "main": True, "specialist_referred": {
        "referred_by": "gynecology or oncology", "note": "Usually referred by a specialist (gynecology or oncology)"}}
    plain = SpecialtyName.model_validate({"name": "Cardiology", "main": False, "vocab_key": "x"}).model_dump()
    assert plain == {"name": "Cardiology", "main": False, "specialist_referred": None}


# --- GET /specialties -----------------------------------------------------------


def _catalog(db, org_id, *rows):
    for name, key in rows:
        db.add(Specialty(org_id=org_id, name=name, vocab_key=key))
    db.commit()


def test_every_specialty_option_carries_the_field(client, db_session, seeded):
    org_id = seeded["org"].id
    _catalog(db_session, org_id, ("Neuro-Ophthalmology", None), ("Cardiology", None),
             ("Eye and Brain Clinic", "subspecialty:neuro-ophthalmology"))
    db_session.add(Office(org_id=org_id, provider_name="Fixture Rad Onc", specialty="radiation oncology"))
    db_session.commit()
    body = client.get("/specialties", headers=LITE).json()
    by_value = {r["value"]: r for r in body}
    assert all("specialist_referred" in r for r in body)
    assert all("vocab_key" not in r for r in body)
    assert by_value["Neuro-Ophthalmology"]["specialist_referred"] == NEURO
    assert by_value["Eye and Brain Clinic"]["specialist_referred"] == NEURO  # by the catalog row's key
    assert by_value["radiation oncology"]["specialist_referred"]["referred_by"] == "oncology or a cancer surgeon"
    assert by_value["Cardiology"]["specialist_referred"] is None


@pytest.mark.usefixtures("filled_reserved_list")
def test_the_upkeep_list_with_reserved_names_carries_it_too(client, db_session, seeded):
    _catalog(db_session, seeded["org"].id, ("Neuro-Ophthalmology", None), ("Radiology", None))
    body = client.get("/specialties", params={"include_reserved": "true"}, headers=STEWARD).json()
    by_value = {r["value"]: r for r in body}
    assert by_value["Neuro-Ophthalmology"]["specialist_referred"] == NEURO
    assert by_value["Radiology"]["reserved"] is True and by_value["Radiology"]["specialist_referred"] is None
    assert all("vocab_key" not in r for r in body)


# --- GET /subspecialties --------------------------------------------------------


def test_a_subspecialty_option_carries_it_and_others_stay_byte_for_byte(client, db_session, seeded):
    org_id = seeded["org"].id
    db_session.add_all([Subspecialty(org_id=org_id, name="Neuro-ophthalmology"),
                        Subspecialty(org_id=org_id, name="Sleep Medicine")])
    db_session.add(Office(org_id=org_id, provider_name="Fixture Eye", specialty="Ophthalmology",
                          subspecialty="Retina, Glaucoma"))
    db_session.commit()
    for params in ({}, {"scope": "search"}):
        body = client.get("/subspecialties", params=params, headers=LITE).json()
        by_value = {r["value"]: r for r in body}
        assert by_value["Neuro-ophthalmology"]["specialist_referred"] == NEURO, params
        assert by_value["Retina"]["specialist_referred"]["referred_by"] == "ophthalmology or optometry"
        # Null is left out, like `type` and `abbreviation`.
        assert "specialist_referred" not in by_value["Sleep Medicine"], params
        assert "specialist_referred" not in by_value["Glaucoma"], params


def test_a_condition_tag_of_a_listed_name_is_not_one():
    from app.routers.specialties import SearchTagOption
    cond = SearchTagOption.model_validate({"value": "Epilepsy", "count": 1, "type": "condition"}).model_dump()
    assert "specialist_referred" not in cond
    sub = SearchTagOption.model_validate({"value": "Epilepsy", "count": 1, "type": "subspecialty"}).model_dump()
    assert sub["specialist_referred"]["referred_by"] == "neurology"


# --- the rows and records (a clinic's specialty lists) ---------------


@pytest.fixture()
def oncology_listed(tmp_path, monkeypatch):
    """A list naming the fixture clinic's Oncology, so every nested object shows it."""
    path = tmp_path / "specialist_referred.json"
    _write(path, _doc([ONC]))
    monkeypatch.setattr(SR, "SPECIALIST_REFERRED_FILE", path)
    SR.reset_cache_for_tests()
    return {"referred_by": "a test team", "note": "Usually referred by a specialist (a test team)"}


def _check(items, want):
    by_name = {i["name"]: i for i in items}
    assert by_name["Oncology"]["specialist_referred"] == want
    assert by_name["Hematology"]["specialist_referred"] is None


def test_the_office_read_list_rows_and_directory_records_carry_it(shaped, api, oncology_listed):  # noqa: F811
    want = oncology_listed
    _check(api.get(f"/offices/{shaped['linked'].id}", headers=_staff()).json()["specialties"], want)
    rows = {r["provider_name"]: r for r in api.get("/offices", headers=_staff()).json()}
    _check(rows["Fixture Linked Practice"]["specialties"], want)
    resp = api.get("/directory/search", params={"specialty": "Oncology"}, headers=_staff())
    nodes = [o for e in resp.json() for p in e["places"] for o in p["offices"]]
    node = next(o for o in nodes if o["name"] == "Fixture Linked Practice")
    _check(node["specialties"], want)
    person = next(p for p in node["people"] if p["display"] == "Fixture Npi MD, MD")
    _check(person["specialties"], want)
    _check(api.get(f"/directory/people/{shaped['npi'].id}", headers=_staff()).json()["specialties"], want)
    place = api.get(f"/directory/places/{shaped['facility'].id}", headers=_staff()).json()
    _check(next(o for o in place["offices"] if o["name"] == "Fixture Linked Practice")["specialties"], want)
