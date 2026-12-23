"""`python -m app.admin db upgrade-reference [--apply]`: a database that holds an older geography or insurance tree
moves to the version this code carries in one transaction, its clinic rows untouched; a row the new version drops
is removed only when nothing points at it. SQLite."""
from __future__ import annotations

import io

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app import geo_reference, insurer_reference
from app.admin import cli
from app.models import (
    GeoPlace,
    GeoReference,
    GeoTown,
    InsuranceNode,
    InsurerReference,
    Office,
    Organization,
    Town,
    TownCenter,
)

from .geo_rows import found_by_the_list


def _run(url, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _older(tmp_path):
    """A database loaded with this version, then turned back into an 'older' one: a version row of another name, a
    state's towns missing, a label changed, and one town the new version does not have."""
    url = f"sqlite:///{tmp_path / 'old.db'}"
    assert _run(url, "db", "upgrade")[0] == 0
    assert _run(url, "db", "load-reference", "--insurance", "sample")[0] == 0
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("UPDATE geo_reference SET version = 'census-2020.1', sha256 = 'old'"))
        conn.execute(text("DELETE FROM geo_places WHERE state = 'TX'"))
        conn.execute(text("DELETE FROM geo_towns WHERE state = 'TX'"))
        conn.execute(text("UPDATE geo_towns SET label = 'Old label' WHERE geoid = '5584250'"))
        conn.execute(text("INSERT INTO geo_towns (geoid, state, name, display, label, kind, county_id) "
                          "VALUES ('5599999', 'WI', 'Gone', 'Gone', 'Gone', 'city', '55133')"))
        conn.execute(text("INSERT INTO organizations (id, name, slug) VALUES ('org-1', 'Example Clinic', 'ex')"))
        conn.execute(text("INSERT INTO towns (org_id, name, state, county, is_active, geoid) "
                          "VALUES ('org-1', 'Waukesha', 'WI', 'Waukesha County', 1, '5584250')"))
        conn.execute(text("INSERT INTO towns (org_id, name, state, county, is_active) "
                          "VALUES ('org-1', 'Typed Town', 'TX', '', 1)"))
    return url, engine


def test_a_dry_run_changes_nothing(tmp_path):
    url, engine = _older(tmp_path)
    code, out, err = _run(url, "db", "upgrade-reference")
    assert code == 0, err
    assert "geography census-2025.2: would move from census-2020.1" in out and "Dry run" in out
    assert "insurance tree" in out and "already at this version" in out
    with Session(engine) as db:
        assert db.scalars(select(GeoReference.version)).all() == ["census-2020.1"]
        assert db.scalar(select(func.count()).select_from(GeoTown).where(GeoTown.state == "TX")) == 0
    engine.dispose()


def test_the_move_adds_updates_and_drops_unused_rows(tmp_path):
    url, engine = _older(tmp_path)
    with Session(engine) as db:
        towns_before = [(t.id, t.name, t.state, t.county, t.geoid) for t in db.query(Town).order_by(Town.id)]
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    ref = geo_reference.reference()
    with Session(engine) as db:
        assert db.scalars(select(GeoReference.version)).all() == [geo_reference.PINNED_VERSION]
        assert db.scalars(select(GeoReference.sha256)).all() == [geo_reference.PINNED_SHA256]
        assert db.scalar(select(func.count()).select_from(GeoTown)) == len(ref.towns)
        assert db.scalar(select(func.count()).select_from(GeoPlace)) == len(ref.places)
        assert db.get(GeoTown, "5584250").label == ref.towns["5584250"]["label"]
        assert db.get(GeoTown, "5599999") is None
        # The clinic's rows are as they were: a typed town keeps its text and stays unfiled.
        assert [(t.id, t.name, t.state, t.county, t.geoid) for t in db.query(Town).order_by(Town.id)] == towns_before
        assert db.scalars(select(InsurerReference.version)).all() == [insurer_reference.PINNED_VERSION]
        assert db.scalar(select(func.count()).select_from(InsuranceNode)) == len(insurer_reference.load().rows())
    code, out, _ = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0 and out.count("already at this version") == 2
    engine.dispose()


def test_a_dropped_row_still_in_use_refuses_the_whole_move(tmp_path):
    url, engine = _older(tmp_path)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO towns (org_id, name, state, county, is_active, geoid) "
                          "VALUES ('org-1', 'Gone', 'WI', '', 1, '5599999')"))
    code, _, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 2 and "1 rows still point at geo_towns rows" in err and "Nothing was changed" in err
    with Session(engine) as db:
        assert db.scalars(select(GeoReference.version)).all() == ["census-2020.1"]
        assert db.get(GeoTown, "5599999") is not None
        assert db.scalar(select(func.count()).select_from(GeoTown).where(GeoTown.state == "TX")) == 0
    engine.dispose()


def test_a_stored_town_without_its_census_number_gets_it_once(tmp_path):
    """Only when one Census town of the state carries the name. The county is never read: an earlier version kept it
    from the first of the offices on the row."""
    url = f"sqlite:///{tmp_path / 'clinic.db'}"
    assert _run(url, "db", "upgrade")[0] == 0
    assert _run(url, "db", "load-reference", "--insurance", "sample")[0] == 0
    engine = create_engine(url)
    madison, columbus, hartford = "5548000", "3918000", "0911037070"
    stored = [("Columbus", "OH", "Delaware County", None), ("hartford", "CT", "Hartford County", None),
              # Two towns carry the name, whatever the county says; in Texas the other is Warren City.
              ("Rochester", "NY", "Ulster Co.", None), ("Lincoln", "ME", "Penobscot County", None),
              ("Springfield", "NJ", "Union County", None), ("Warren", "TX", "", None),
              # No town carries it, no state is given, or another row of the clinic has the number.
              ("Nowhereville", "WI", "", None), ("Saint Paul", "MN", "", None), ("Columbus", "", "", None),
              ("Madison", "WI", "", None), ("Madison", "WI", "Dane County", madison)]
    with Session(engine) as db:
        db.add(Organization(id="org-1", name="Example Clinic", slug="ex"))
        db.flush()
        for name, state, county, geoid in stored:
            town = Town(org_id="org-1", name=name, state=state, county=county, geoid=geoid)
            db.add(town)
            db.flush()
            db.add(Office(org_id="org-1", provider_name=f"Example {town.id}", location=name, town_id=town.id))
        db.commit()

    def towns():
        with Session(engine) as db:
            return [(t.name, t.state, t.county, t.geoid) for t in db.query(Town).order_by(Town.id)]

    def listed():
        with Session(engine) as db:
            return found_by_the_list(db, "org-1")

    before = listed()
    code, out, err = _run(url, "db", "upgrade-reference")
    assert code == 0 and "2 stored towns would get their Census number" in out, err
    assert towns() == stored
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0 and "2 stored towns got their Census number" in out, err
    assert towns() == [("Columbus", "OH", "Delaware County", columbus),
                       ("hartford", "CT", "Hartford County", hartford), *stored[2:]]
    after = listed()  # the counties of the two towns are new in the list; every town finds what it found before
    assert {after.pop("Franklin County") is not None, after.pop("Capitol Planning Region") is not None} == {True}
    assert after == before
    code, out, _ = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0 and "Census number" not in out
    engine.dispose()


def test_a_town_spelled_another_way_gets_its_number_only_from_the_directory_source(tmp_path):
    """"Saint Paul" for the Census's "St. Paul": a clinic may have kept that spelling on purpose, the source did not."""
    url = f"sqlite:///{tmp_path / 'clinic.db'}"
    assert _run(url, "db", "upgrade")[0] == 0
    assert _run(url, "db", "load-reference", "--insurance", "sample")[0] == 0
    engine = create_engine(url)
    stored = {"Saint Paul": ("a", "b"), "Saint Cloud": (None,), "Saint Peter": ("c", None), "Saint James": ()}
    with Session(engine) as db:
        db.add(Organization(id="org-1", name="Example Clinic", slug="ex"))
        db.flush()
        for name, refs in stored.items():
            town = Town(org_id="org-1", name=name, state="MN")
            db.add(town)
            db.flush()
            for ref in refs:
                db.add(Office(org_id="org-1", provider_name=f"Example {name} {ref}", location=name, town_id=town.id,
                              source_ref=ref))
        db.commit()
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0 and "1 stored town got its Census number" in out, err
    with Session(engine) as db:
        held = {t.name: t.geoid for t in db.query(Town)}
        assert held == {"Saint Paul": "2758000", "Saint Cloud": None, "Saint Peter": None, "Saint James": None}
    engine.dispose()


def test_every_town_center_loads_from_the_reference(tmp_path):
    url, engine = _older(tmp_path)
    code, out, err = _run(url, "db", "load-town-centers", "--reference", "--states", "WI")
    assert code == 0 and "Dry run" in out, err
    code, out, err = _run(url, "db", "load-town-centers", "--reference", "--apply")
    assert code == 0, err
    ref = geo_reference.reference()
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(TownCenter)) == len(ref.centers)
        canton = db.get(TownCenter, "2616313120")
        assert (canton.state, canton.name) == ("MI", "Canton")
    engine.dispose()


def test_an_older_insurance_tree_moves_the_same_way(tmp_path):
    url, engine = _older(tmp_path)
    with engine.begin() as conn:
        conn.execute(text("UPDATE insurer_reference SET version = '2020-01-01.1', sha256 = 'old'"))
        first = conn.execute(text("SELECT id FROM insurance_nodes WHERE level = 'insurer' ORDER BY id")).first()[0]
        conn.execute(text("UPDATE insurance_nodes SET name = 'Old name' WHERE id = :i"), {"i": first})
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    assert "insurance tree" in out and "moved from 2020-01-01.1" in out
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == [insurer_reference.PINNED_VERSION]
        want = {r["id"]: r for r in insurer_reference.load().rows()}
        assert db.get(InsuranceNode, first).name == want[first]["name"]
        assert db.scalar(select(func.count()).select_from(Organization)) == 1
    engine.dispose()


def test_a_real_clinic_loads_the_us_list_and_the_two_lists_never_mix(tmp_path):
    us = insurer_reference.reference("us")
    url = f"sqlite:///{tmp_path / 'real.db'}"
    assert _run(url, "db", "upgrade")[0] == 0
    code, out, err = _run(url, "db", "load-reference", "--insurance", "us")
    assert code == 0, err
    engine = create_engine(url)
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == [us.version]
        assert db.scalar(select(func.count()).select_from(InsuranceNode)) == len(us.rows())
        assert db.scalar(select(func.count()).select_from(InsuranceNode)
                         .where(InsuranceNode.insurer == "Ashcombe Health")) == 0
    # The sample list is not loaded over it, and the move never switches lists.
    code, out, err = _run(url, "db", "load-reference", "--insurance", "sample")
    assert code != 0 and "never mix" in out + err
    code, out, err = _run(url, "db", "upgrade-reference", "--insurance", "sample", "--apply")
    assert code != 0 and "never mix" in out + err
    # The move keeps the list it holds: an older us version moves to this one.
    with engine.begin() as conn:
        conn.execute(text("UPDATE insurer_reference SET version = 'us-2025.1', sha256 = 'old'"))
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == [us.version]
    engine.dispose()
    # A sample database refuses the us list the same way.
    url2 = f"sqlite:///{tmp_path / 'sample.db'}"
    assert _run(url2, "db", "upgrade")[0] == 0
    assert _run(url2, "db", "load-reference", "--insurance", "sample")[0] == 0
    code, out, err = _run(url2, "db", "load-reference")
    assert code != 0 and "never mix" in out + err
