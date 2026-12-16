"""The geography reference covers the sample directory (sample-data/): every office's town, county and state is in
it, and after `python -m app.admin db load-reference` and a seed of the full sample, the town filter finds the
sample's offices and the town centers reach the sample's towns. SQLite; every office is invented.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import filter_counts, geo_reference, migrations
from app import town_centers as tc
from app.admin import reference as admin_reference
from app.models import Office, Organization, Role, Town, User
from app.sources import FileSource
from app.sources.seed import seed

SAMPLE = Path(__file__).resolve().parent.parent / "sample-data"
OFFICES = json.loads((SAMPLE / "offices.json").read_text(encoding="utf-8"))["offices"]
# Sample towns with no Census place: each is an other name of the place its offices lie in.
NEIGHBORHOODS = {("Whiteaker", "OR"): ("4123850", "Whiteaker (Eugene)"),
                 ("Trevor", "WI"): ("5571163", "Trevor (Salem Lakes)")}


def _fold(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _town_of(name: str, state: str) -> dict | None:
    """The reference town a sample office's town text names in its state: a town by name, display or label, else
    the town an other name of that text points to. None when there is none or more than one."""
    ref = geo_reference.reference()
    hits = {t["geoid"] for t in ref.towns.values()
            if t["state"] == state and _fold(name) in {_fold(t["name"]), _fold(t["display"]), _fold(t["label"])}}
    if not hits:
        hits = {p["geoid"] for p in ref.places.values()
                if p["state"] == state and p["scope"] == "name" and _fold(name) in {_fold(p["name"]), p["key"]}}
    return ref.towns[hits.pop()] if len(hits) == 1 else None


def test_every_sample_office_names_a_town_and_county_of_the_reference():
    ref = geo_reference.reference()
    counties = {(c["state"], c["name"]): c["id"] for c in ref.counties.values()}
    pairs = {(o["town"], o["state"], o["county"]) for o in OFFICES}
    assert len(OFFICES) == 528 and len(pairs) == 32
    for name, state, county in sorted(pairs):
        town = _town_of(name, state)
        assert town is not None, (name, state)
        assert (state, county) in counties, (state, county)
        assert town["county_id"] == counties[(state, county)], (name, state, county)
    for (name, state), (geoid, card) in NEIGHBORHOODS.items():
        assert _town_of(name, state)["geoid"] == geoid
        assert geo_reference.place(geo_reference.place_id(geoid, name.casefold()))["card"] == card
    states = {o["state"] for o in OFFICES}
    assert states <= {t["state"] for t in ref.towns.values()} and len(states) == 12


def test_every_sample_town_with_a_census_place_has_the_town_centers_geoid():
    """The reference town and the sample's town center are the same Census place."""
    centers = json.loads((SAMPLE / "town-centers.json").read_text(encoding="utf-8"))["towns"]
    by_town = {}
    for key, row in centers.items():
        name, _, state = key.partition(", ")
        by_town[(name, state or tc.STATE_BY_FIPS[row["geoid"][:2]])] = row["geoid"]
    sample = {(o["town"], o["state"]) for o in OFFICES}
    assert set(by_town) == sample - set(NEIGHBORHOODS)
    for (name, state), geoid in by_town.items():
        assert _town_of(name, state)["geoid"] == geoid, (name, state)


def _clinic(db: Session) -> Organization:
    org = Organization(name="Example Sample Clinic", slug="sample-geo-clinic")
    db.add(org)
    db.flush()
    db.add(User(org_id=org.id, username="sample-geo-master", email="sample-geo@example.org",
                auth_email="sample-geo@example.org", role=Role.owner))
    db.commit()
    return org


@pytest.fixture(scope="module")
def seeded_sample(tmp_path_factory):
    """A fresh database: the reference loaded as `db load-reference` loads it, then the full sample seeded."""
    engine = create_engine(f"sqlite:///{tmp_path_factory.mktemp('geo-sample') / 'sample.db'}",
                           connect_args={"check_same_thread": False})
    migrations.upgrade(engine)
    lines = admin_reference.load(engine)
    assert any(line.startswith(f"geography {geo_reference.PINNED_VERSION}: loaded") for line in lines), lines
    with Session(engine) as db:
        org = _clinic(db)
        report = seed(db, org, FileSource(SAMPLE), apply=True)
        assert report.added == 528
        org_id = org.id
    yield engine, org_id
    engine.dispose()


def _found(db: Session, org_id: str, locations: list[str] | None) -> set[str]:
    """The source refs of the offices the directory's filters keep (closed ones too) for `locations`."""
    query = filter_counts.empty_query(locations=locations, include_closed=True)
    ids = {i for (i,) in filter_counts.matching_offices(db, org_id, query, Office.id)}
    return {ref for (ref,) in db.query(Office.source_ref).filter(Office.id.in_(sorted(ids) or [0]))}


@pytest.mark.parametrize("name, state", [("Columbus", "OH"), ("Tucson", "AZ"), ("Richmond", "VA"),
                                         ("Jefferson", "OR"), ("Jefferson", "WI"), ("Salem Lakes", "WI")])
def test_the_town_filter_finds_the_seeded_sample_offices(seeded_sample, name, state):
    engine, org_id = seeded_sample
    town = _town_of(name, state)
    with Session(engine) as db:
        shown = _found(db, org_id, None)
        want = {o["ref"] for o in OFFICES if (o["town"], o["state"]) == (name, state)} & shown
        assert want and _found(db, org_id, [f"town:{town['geoid']}"]) == want


def test_every_sample_town_answers_its_own_offices(seeded_sample):
    """Each town of the sample with a Census place finds exactly its own offices among those the directory shows
    (a reserved category hides some); the namesake Jeffersons of Oregon and Wisconsin stay apart."""
    engine, org_id = seeded_sample
    by_town: dict = {}
    for o in OFFICES:
        by_town.setdefault((o["town"], o["state"]), set()).add(o["ref"])
    with Session(engine) as db:
        shown = _found(db, org_id, None)
        assert len(shown) > 400
        for (name, state), refs in sorted(by_town.items()):
            if (name, state) in NEIGHBORHOODS:
                continue
            assert _found(db, org_id, [f"town:{_town_of(name, state)['geoid']}"]) == refs & shown, (name, state)


def test_town_centers_reach_every_sample_town_with_a_census_place(seeded_sample):
    engine, org_id = seeded_sample
    with Session(engine) as db:
        tc.load(db, tc.read_file(SAMPLE / "town-centers.json"), apply=True)
        db.commit()
        towns = db.query(Town).filter_by(org_id=org_id).all()
        assert len(towns) == 32
        by_text = tc.centers_for_towns(db, [tc.TownKey(t.id, t.name, t.state, t.geoid) for t in towns])
        missing = {(t.name, t.state) for t in towns if t.id not in by_text}
        assert missing == set(NEIGHBORHOODS)
        # Filed by the reference's GEOID instead of by name, each town finds the same point.
        filed = [tc.TownKey(t.id, t.name, t.state, _town_of(t.name, t.state)["geoid"]) for t in towns
                 if (t.name, t.state) not in NEIGHBORHOODS]
        assert tc.centers_for_towns(db, filed) == by_text
