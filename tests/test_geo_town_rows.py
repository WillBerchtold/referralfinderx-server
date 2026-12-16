"""How the directory writers find and make a clinic's town rows.

- A town is found by its Census GEOID when one is filed (`geo_write.find_or_make_town`), never a row that only
  shares the name; when the clinic has no row of that GEOID, one is made from the reference (name, state, county),
  once, even beside an unfiled namesake.
- A printed town name places a row only when it names exactly one of the clinic's towns in that state
  (`list_import_add._town_id`): a name with two rows in the state, or none, places nothing, and a list row whose
  town the clinic does not have makes no towns row and no office.
- Adding a directory source's offices (`app/sources/seed.py`) never writes the shared reference tables, and a town
  it makes carries no guessed GEOID.

Synthetic clinic; the towns are real Census rows from the vendored reference.
"""
from datetime import datetime, timezone

import pytest

from app import geo_write, list_import_add
from app.list_import import ListLead
from app.models import GeoCounty, GeoPlace, GeoTown, Office, Organization, Town

from .geo_rows import WARWICK_RI, load_geo

AT = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture()
def clinic(db_session):
    load_geo(db_session, (WARWICK_RI,))
    org = Organization(name="Synthetic Town Clinic", slug="synthetic-town-clinic")
    db_session.add(org)
    db_session.flush()
    return org


def _reference_counts(db) -> tuple:
    return tuple(db.query(m).count() for m in (GeoCounty, GeoTown, GeoPlace))


def test_a_filed_town_is_found_by_geoid_never_by_a_namesake(db_session, clinic):
    named = Town(org_id=clinic.id, name="Warwick", state="RI")                      # unfiled, same name
    filed = Town(org_id=clinic.id, name="Warwick City", state="RI", geoid=WARWICK_RI)  # filed, another name text
    db_session.add_all([named, filed])
    db_session.flush()
    assert geo_write.find_or_make_town(db_session, clinic.id, WARWICK_RI).id == filed.id


def test_a_missing_filed_town_is_made_from_the_reference_once_beside_an_unfiled_namesake(db_session, clinic):
    namesake = Town(org_id=clinic.id, name="Warwick", state="RI")
    db_session.add(namesake)
    db_session.flush()
    before = _reference_counts(db_session)
    made = geo_write.find_or_make_town(db_session, clinic.id, WARWICK_RI)
    assert made.id != namesake.id and made.org_id == clinic.id
    assert (made.geoid, made.name, made.state, made.county) == (WARWICK_RI, "Warwick", "RI", "Kent County")
    assert geo_write.find_or_make_town(db_session, clinic.id, WARWICK_RI).id == made.id
    assert db_session.query(Town).filter_by(org_id=clinic.id, geoid=WARWICK_RI).count() == 1
    assert _reference_counts(db_session) == before                                   # the reference is read only


def _lead(town: str, state: str = "RI", name: str = "Example Cardiology") -> ListLead:
    return ListLead(row_no=1, provider_name=name, location=town, phone="", state=state)


def test_a_printed_town_places_a_row_only_when_it_names_exactly_one(db_session, clinic):
    one = Town(org_id=clinic.id, name="Exampleton", state="RI")
    twin_a = Town(org_id=clinic.id, name="Twinford", state="RI")
    twin_b = Town(org_id=clinic.id, name="Twinford", state="RI", geoid=WARWICK_RI)
    other_state = Town(org_id=clinic.id, name="Exampleton", state="MA")
    db_session.add_all([one, twin_a, twin_b, other_state])
    db_session.flush()
    towns = list_import_add._towns_by_name(db_session, clinic.id)
    assert list_import_add._town_id(_lead(" exampleton "), "RI", towns) == one.id    # case and spaces aside
    assert list_import_add._town_id(_lead("Exampleton", "MA"), "MA", towns) == other_state.id
    assert list_import_add._town_id(_lead("Twinford"), "RI", towns) is None          # two rows: none
    assert list_import_add._town_id(_lead("Nowhereville"), "RI", towns) is None


def test_a_list_row_in_a_town_the_clinic_lacks_makes_no_town_and_no_office(db_session, clinic):
    db_session.add(Town(org_id=clinic.id, name="Exampleton", state="RI"))
    db_session.flush()
    before = (db_session.query(Town).filter_by(org_id=clinic.id).count(), _reference_counts(db_session))
    added = list_import_add.add_offices(db_session, clinic, [_lead("Nowhereville")], ["RI"], at=AT)
    assert (added.count, added.town_not_found) == (0, 1)
    assert db_session.query(Office).filter_by(org_id=clinic.id).count() == 0
    assert (db_session.query(Town).filter_by(org_id=clinic.id).count(), _reference_counts(db_session)) == before


def test_a_source_seed_never_writes_the_reference_and_guesses_no_geoid(db_session, clinic):
    from pathlib import Path

    from app.sources import FileSource
    from app.sources.seed import seed

    small = Path(__file__).resolve().parent.parent / "sample-data" / "small"
    before = _reference_counts(db_session)
    report = seed(db_session, clinic, FileSource(small), apply=True)
    assert report.added > 0 and report.towns_added > 0
    assert _reference_counts(db_session) == before
    towns = db_session.query(Town).filter_by(org_id=clinic.id).all()
    assert towns and all(t.geoid is None for t in towns)
