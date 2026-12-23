"""How the directory writers find and make a clinic's town rows.

- A town is found by its Census GEOID when one is filed (`geo_write.find_or_make_town`), never a row that only
  shares the name; when the clinic has no row of that GEOID, one is made from the reference (name, state, county),
  once, even beside an unfiled namesake.
- A printed town name places a row only when it names exactly one of the clinic's towns in that state
  (`list_import_add._town_id`): a name with two rows in the state, or none, places nothing, and a list row whose
  town the clinic does not have makes no towns row and no office.
- Adding a directory source's offices (`app/sources/seed.py`) never writes the shared reference tables. A town it
  makes carries the GEOID a spreadsheet's town would get, so it can be searched; a name the reference does not settle
  is kept as written, without one.

Synthetic clinic; the towns are real Census rows from the vendored reference.
"""
from datetime import datetime, timezone

import pytest

from app import geo_filter, geo_write, list_import_add
from app.list_import import ListLead
from app.models import GeoCounty, GeoPlace, GeoTown, Office, Organization, Town
from app.sources import NullSource, SourceOffice
from app.sources.seed import seed

from .geo_rows import BOSTON_MA, WARWICK_RI, load_geo

LINCOLNS_ME = ("2301739422", "2301939475")  # Oxford County, Penobscot County
HARTFORD_CT = "0911037070"
ST_PAUL_MN = "2758000"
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


class _Source(NullSource):
    """A directory source that offers one office per (town, state, other fields)."""

    def __init__(self, *towns):
        self.offices = [SourceOffice(ref=f"ref-{i}", name=f"Example Office {i}", town=town, state=state,
                                     specialty="Cardiology", phone=f"555-010-{i:04d}", **more)
                        for i, (town, state, more) in enumerate(towns, start=1)]

    def fetch_offices(self, *, states=None, since=None):
        return self.offices


def _seeded_towns(db, clinic, *towns) -> list:
    """[(the office's location, its town row's name, GEOID)] after seeding one office per town."""
    seed(db, clinic, _Source(*towns), apply=True)
    rows = db.query(Office.location, Town.name, Town.geoid).outerjoin(Town, Town.id == Office.town_id)
    return [tuple(r) for r in rows.filter(Office.org_id == clinic.id).order_by(Office.source_ref)]


def _options(db, clinic) -> dict:
    return {o["label"]: (o["id"], o["count"]) for o in geo_filter.place_options(db, clinic.id)}


def test_a_town_from_a_source_can_be_searched(db_session, clinic):
    before = _reference_counts(db_session)
    assert _seeded_towns(db_session, clinic, ("Warwick", "RI", {}), ("warwick", "RI", {"county": "Kent County"})) == [
        ("Warwick", "Warwick", WARWICK_RI), ("warwick", "Warwick", WARWICK_RI)]
    options = _options(db_session, clinic)
    assert options["Warwick"] == (f"town:{WARWICK_RI}", 2) and options["Kent County"][1] == 2
    assert _reference_counts(db_session) == before


def test_a_source_town_the_reference_does_not_settle_is_kept_as_written(db_session, clinic):
    load_geo(db_session, (BOSTON_MA, *LINCOLNS_ME))
    assert _seeded_towns(
        db_session, clinic, ("Nowhereville", "RI", {}), ("Lincoln", "ME", {}),
        ("Jamaica Plain", "MA", {"postal_code": "02130"}), ("Boston", "MA", {})) == [
        ("Nowhereville", "Nowhereville", None), ("Lincoln", "Lincoln", None),
        ("Jamaica Plain", "Jamaica Plain", None), ("Boston", "Boston", BOSTON_MA)]
    # A town of the clinic's own is searched under the name it was given.
    assert {"Nowhereville", "Jamaica Plain", "Boston"} <= set(_options(db_session, clinic))


def test_a_county_or_a_zip_settles_a_source_town_and_never_hides_it(db_session, clinic):
    load_geo(db_session, (HARTFORD_CT, *LINCOLNS_ME))
    assert _seeded_towns(
        db_session, clinic, ("Lincoln", "ME", {"county": "Penobscot County"}), ("Lincoln", "ME", {"county": "Oxford"}),
        # Connecticut's old counties are not the reference's; a ZIP of the next town does not move the office.
        ("Hartford", "CT", {"county": "Hartford County"}), ("Warwick", "RI", {"postal_code": "02903-1234"})) == [
        ("Lincoln", "Lincoln", LINCOLNS_ME[1]), ("Lincoln", "Lincoln", LINCOLNS_ME[0]),
        ("Hartford", "Hartford", HARTFORD_CT), ("Warwick", "Warwick", WARWICK_RI)]


def test_a_source_office_joins_the_town_the_clinic_has_under_another_spelling(db_session, clinic):
    load_geo(db_session, (ST_PAUL_MN,))
    held = geo_write.find_or_make_town(db_session, clinic.id, ST_PAUL_MN)
    assert _seeded_towns(db_session, clinic, ("Saint Paul", "MN", {}), ("St Paul", "MN", {})) == [
        ("Saint Paul", held.name, ST_PAUL_MN), ("St Paul", held.name, ST_PAUL_MN)]
