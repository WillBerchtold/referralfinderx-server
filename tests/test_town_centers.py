"""Town centers (app/town_centers.py): the two file formats, the load, the match to a clinic's towns, and
`python -m app.admin db load-town-centers`.

The sample file is sample-data/town-centers.json (Census internal points of the sample's towns, public domain). The
other points here are made up: a test only needs a number on the globe.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import town_centers as tc
from app.admin import cli
from app.models import GeoCounty, GeoPlace, GeoTown, Organization, Town, TownCenter

from .geo_rows import CRANSTON_RI, PROVIDENCE_RI, load_geo

SAMPLE = Path(__file__).resolve().parent.parent / "sample-data" / "town-centers.json"

GAZETTEER_HEADER = "USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG   "


def _gazetteer(tmp_path, *rows: str) -> Path:
    path = tmp_path / "places.txt"
    path.write_text("\n".join((GAZETTEER_HEADER, *rows)) + "\n", encoding="utf-8")
    return path


def _row(usps, geoid, name, lat, lon) -> str:
    return "\t".join((usps, geoid, "00000000", name, "25", "A", "1", "0", "0.1", "0.0", str(lat), str(lon)))


def _json(tmp_path, towns: dict) -> Path:
    path = tmp_path / "centers.json"
    path.write_text(json.dumps({"_about": "made-up points", "towns": towns}), encoding="utf-8")
    return path


# --- reading ---------------------------------------------------------------------------------------------------


def test_the_sample_file_reads_with_states_from_the_key_or_the_geoid():
    raw = json.loads(SAMPLE.read_text(encoding="utf-8"))
    assert raw["_about"].startswith("Where the sample map measures a town from")
    centers = {c.geoid: c for c in tc.read_file(SAMPLE)}
    assert len(centers) == len(raw["towns"])
    for key, row in raw["towns"].items():
        c = centers[row["geoid"]]
        assert (c.lat, c.lon) == (row["lat"], row["lon"])
        assert c.name == key.split(",")[0]
        assert c.state == tc.STATE_BY_FIPS[row["geoid"][:2]]
        if "," in key:
            assert key.endswith(", " + c.state)


def test_a_gazetteer_file_reads_and_drops_the_kind_of_place(tmp_path):
    path = _gazetteer(tmp_path, _row("OH", "3999901", "Exampleton city", 40.1, -83.1),
                      _row("OH", "3999902", "Sample Grove village", 40.2, -83.2),
                      _row("OH", "3999903", "Test Hollow CDP", 40.3, -83.3),
                      _row("OH", "3999904", "Plain Name", 40.4, -83.4))
    got = {c.geoid: (c.state, c.name, c.lat, c.lon) for c in tc.read_file(path)}
    assert got == {"3999901": ("OH", "Exampleton", 40.1, -83.1), "3999902": ("OH", "Sample Grove", 40.2, -83.2),
                   "3999903": ("OH", "Test Hollow", 40.3, -83.3), "3999904": ("OH", "Plain Name", 40.4, -83.4)}
    assert [c.geoid for c in tc.read_file(path, states=["oh"])] == sorted(got)
    assert tc.read_file(path, states=["WI"]) == []


@pytest.mark.parametrize("towns,words", [
    ({"Exampleton, WI": {"geoid": "3999901", "lat": 1, "lon": 1}}, "not the GEOID's state"),
    ({"Exampleton": {"geoid": "399990", "lat": 1, "lon": 1}}, "7-digit"),
    ({"Exampleton": {"geoid": "0399990", "lat": 1, "lon": 1}}, "state code"),
    ({"Exampleton": {"geoid": "3999901", "lat": 91, "lon": 1}}, "off the globe"),
    ({"Exampleton": {"geoid": "3999901", "lat": "x", "lon": 1}}, "not two numbers"),
    ({"Exampleton": {"geoid": "3999901", "lat": True, "lon": 1}}, "not two numbers"),
    ({"<b>": {"geoid": "3999901", "lat": 1, "lon": 1}}, "< or >"),
    ({"A": {"geoid": "3999901", "lat": 1, "lon": 1}, "B": {"geoid": "3999901", "lat": 2, "lon": 2}}, "twice"),
], ids=["state", "short", "no-state", "off-globe", "text", "bool", "markup", "twice"])
def test_a_bad_json_file_is_refused_in_plain_words(tmp_path, towns, words):
    with pytest.raises(tc.TownCentersError) as caught:
        tc.read_file(_json(tmp_path, towns))
    assert words in str(caught.value)
    assert "Exampleton" not in str(caught.value)       # never quotes the file


def test_a_bad_gazetteer_file_or_argument_is_refused(tmp_path):
    with pytest.raises(tc.TownCentersError, match="USPS"):
        tc.read_file(_gazetteer(tmp_path, _row("WI", "3999901", "Exampleton city", 40.1, -83.1)))
    (tmp_path / "cols.txt").write_text("GEOID\tNAME\n3999901\tExampleton\n", encoding="utf-8")
    with pytest.raises(tc.TownCentersError, match="INTPTLAT"):
        tc.read_file(tmp_path / "cols.txt")
    (tmp_path / "bad.json").write_text("{ not json", encoding="utf-8")
    with pytest.raises(tc.TownCentersError, match="not valid JSON"):
        tc.read_file(tmp_path / "bad.json")
    with pytest.raises(tc.TownCentersError, match="does not exist"):
        tc.read_file(tmp_path / "nowhere.json")
    with pytest.raises(tc.TownCentersError, match="state code"):
        tc.read_file(SAMPLE, states=["XX"])


# --- loading ---------------------------------------------------------------------------------------------------


def _rows(db) -> dict:
    return {r.geoid: (r.state, r.name, r.lat, r.lon) for r in db.query(TownCenter)}


def test_a_dry_run_loads_nothing_and_apply_loads_once(db_session):
    centers = tc.read_file(SAMPLE)
    dry = tc.load(db_session, centers, apply=False)
    assert (dry.added, dry.applied) == (len(centers), False) and _rows(db_session) == {}
    done = tc.load(db_session, centers, apply=True)
    assert (done.added, done.replaced, done.applied) == (len(centers), 0, True)
    assert len(_rows(db_session)) == len(centers)
    again = tc.load(db_session, centers, apply=True)
    assert (again.added, again.replaced, again.unchanged) == (0, 0, len(centers))


def test_a_moved_point_replaces_its_row_and_rows_the_file_omits_stay(db_session):
    first = [tc.Center("3999901", "OH", "Exampleton", 40.0, -83.0), tc.Center("3999902", "OH", "Other", 41.0, -84.0)]
    tc.load(db_session, first, apply=True)
    moved = tc.load(db_session, [tc.Center("3999901", "OH", "Exampleton", 40.5, -83.5)], apply=True)
    assert (moved.added, moved.replaced, moved.unchanged) == (0, 1, 0)
    assert _rows(db_session) == {"3999901": ("OH", "Exampleton", 40.5, -83.5), "3999902": ("OH", "Other", 41.0, -84.0)}


# --- matching a town --------------------------------------------------------------------------------------------


@pytest.fixture()
def org(db_session):
    load_geo(db_session, (CRANSTON_RI, PROVIDENCE_RI))
    org = Organization(name="Center Example Clinic", slug="center-example")
    db_session.add(org)
    db_session.flush()
    return org


def _town(db, org, name, state, geoid=None) -> tc.TownKey:
    row = Town(org_id=org.id, name=name, state=state, geoid=geoid)
    db.add(row)
    db.flush()
    return tc.TownKey(row.id, row.name, row.state, row.geoid)


def test_a_filed_town_matches_its_place_by_geoid_and_never_a_namesake(db_session, org):
    # Cranston's county subdivision id 4400719180 and its place 4419180 share the state and the five-digit code.
    tc.load(db_session, [tc.Center("4419180", "RI", "Cranston", 41.7, -71.4),
                         tc.Center("4499999", "RI", "Providence", 41.8, -71.4)], apply=True)
    cranston = _town(db_session, org, "Cranston City", "RI", CRANSTON_RI)       # the name differs: the id decides
    providence = _town(db_session, org, "Providence", "RI", PROVIDENCE_RI)    # 4459000 has no row: a namesake never
    got = tc.centers_for_towns(db_session, [cranston, providence])
    assert got == {cranston.id: (41.7, -71.4)}


def test_a_filed_town_matches_a_row_of_its_own_geoid(db_session, org):
    tc.load(db_session, [tc.Center("4419180", "RI", "Cranston", 41.7, -71.4)], apply=True)
    db_session.add(TownCenter(geoid=CRANSTON_RI, state="RI", name="Cranston", lat=41.6, lon=-71.5))
    db_session.flush()
    cranston = _town(db_session, org, "Cranston", "RI", CRANSTON_RI)
    assert tc.centers_for_towns(db_session, [cranston]) == {cranston.id: (41.6, -71.5)}


def test_an_unfiled_town_matches_by_name_and_state_and_an_ambiguous_name_gets_none(db_session, org):
    tc.load(db_session, [tc.Center("3999901", "OH", "Exampleton", 40.0, -83.0),
                         tc.Center("5599901", "WI", "Exampleton", 43.0, -88.0),
                         tc.Center("3999902", "OH", "Twinford", 40.1, -83.1),
                         tc.Center("3999903", "OH", "Twinford", 40.2, -83.2)], apply=True)
    oh = _town(db_session, org, "  exampleton ", "OH")
    wi = _town(db_session, org, "Exampleton", "WI")
    twin = _town(db_session, org, "Twinford", "OH")
    nowhere = _town(db_session, org, "Exampleton", "MN")
    blank = _town(db_session, org, "Exampleton", "")
    got = tc.centers_for_towns(db_session, [oh, wi, twin, nowhere, blank])
    assert got == {oh.id: (40.0, -83.0), wi.id: (43.0, -88.0)}


def test_matching_writes_nothing(db_session, org):
    tc.load(db_session, tc.read_file(SAMPLE), apply=True)
    columbus = _town(db_session, org, "Columbus", "OH")
    before = tuple(db_session.query(m).count() for m in (TownCenter, Town, GeoTown, GeoCounty, GeoPlace))
    assert columbus.id in tc.centers_for_towns(db_session, [columbus])
    db_session.flush()
    after = tuple(db_session.query(m).count() for m in (TownCenter, Town, GeoTown, GeoCounty, GeoPlace))
    assert after == before


def test_a_place_name_loses_only_a_trailing_kind():
    assert tc.without_kind("Columbus city") == "Columbus"
    assert tc.without_kind("Nashville-Davidson metropolitan government (balance)") == "Nashville-Davidson"
    assert tc.without_kind("City") == "City"
    assert tc.without_kind("Town and Country city") == "Town and Country"


# --- the admin command ------------------------------------------------------------------------------------------


def _admin(url: str, *argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_load_town_centers_command(tmp_path):
    url = f"sqlite:///{tmp_path / 'tc.db'}"
    assert _admin(url, "db", "upgrade")[0] == 0
    engine = create_engine(url)
    try:
        code, out, _ = _admin(url, "db", "load-town-centers", "--file", str(SAMPLE))
        assert code == 0 and "would be loaded" in out and "Dry run" in out
        with Session(engine) as db:
            assert db.query(TownCenter).count() == 0
        code, out, _ = _admin(url, "db", "load-town-centers", "--file", str(SAMPLE), "--states", "WI,OR", "--apply")
        assert code == 0 and "loaded" in out
        with Session(engine) as db:
            assert {s for (s,) in db.query(TownCenter.state).distinct()} == {"WI", "OR"}
        code, _out, err = _admin(url, "db", "load-town-centers", "--file", str(tmp_path / "nowhere.json"))
        assert code == cli.REFUSED and "does not exist" in err
    finally:
        engine.dispose()
