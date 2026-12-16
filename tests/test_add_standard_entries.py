"""tools/add_standard_entries.py: the catalog step that adds the standard entries.

Every organization except the core and held clinics gains the Home Health specialty and the In-Home Services
service tag when it lacks one of the same name; add-only; an exact undo that refuses a linked row. Fictional
fixture organizations only. The live Postgres case runs on a throwaway rfx_p0_* database (skipped without
RFX_TEST_PG_URL naming a local Postgres)."""
from __future__ import annotations

import json
import os
import uuid

import pytest

from tools import add_standard_entries as A
from app.models import Office, Organization, Specialty, Tag

from ._specialty_links import turn_on_specialty_links

NAMES, TAGS = ["Home Health"], ["In-Home Services"]


@pytest.fixture(autouse=True)
def _allow_sqlite(monkeypatch):
    monkeypatch.setenv(A.ALLOW_SQLITE_ENV, "1")


def _org(db, name, kind="tenant", purpose="clinic", links=True):
    org = Organization(name=name, slug=name.lower().replace(" ", "-"), kind=kind, specialty_links=links)
    if links or purpose in ("demo", "scan"):
        turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    return org


def _orgs(db):
    core = _org(db, "Fixture Core", kind="core", links=False)
    granted = _org(db, "Fixture Granted Clinic")
    held = _org(db, "Fixture Held Clinic", links=False)
    demo = _org(db, "Fixture Demo", purpose="demo", links=False)
    has = _org(db, "Fixture Has It Clinic")
    db.add(Specialty(org_id=has.id, name=" home health ", abbreviation="", sort_order=0))
    db.add(Tag(org_id=has.id, tag_type="service", name="In-Home Services", abbreviation=""))
    db.commit()
    return core, granted, held, demo, has


def _rows(db, org_id):
    return (sorted((s.name, s.vocab_key, s.is_active) for s in db.query(Specialty).filter_by(org_id=org_id)),
            sorted((t.name, t.tag_type, t.vocab_key) for t in db.query(Tag).filter_by(org_id=org_id)))


def test_the_vocabulary_holds_the_two_entries():
    assert A.vocab_specialty("Home Health") == ("specialty:home-health", "Home Health")
    assert A.vocab_tag("In-Home Services") == ("service:in-home-services", "In-Home Services", "service")
    with pytest.raises(A.Refused):
        A.vocab_specialty("Home Care")


def test_dry_run_plans_per_org_and_changes_nothing(db_session):
    core, granted, held, demo, has = _orgs(db_session)
    lines = []
    got = A.apply(db_session, NAMES, TAGS, execute=False, undo_out=None, out=lines.append)
    by = {o["org"]: o for o in got["plan"]["orgs"]}
    assert set(by) == {"Fixture Granted Clinic", "Fixture Demo", "Fixture Has It Clinic"}
    assert by["Fixture Has It Clinic"]["specialties"] == [] and by["Fixture Has It Clinic"]["tags"] == []
    assert [a["name"] for a in by["Fixture Granted Clinic"]["specialties"]] == ["Home Health"]
    assert [h["org"] for h in got["plan"]["held"]] == ["Fixture Held Clinic"]
    assert "Skipped Fixture Held Clinic: a held clinic." in lines
    assert db_session.query(Specialty).count() == 1 and db_session.query(Tag).count() == 1


def test_execute_adds_only_where_missing_then_the_undo_removes_exactly_them(db_session, tmp_path):
    core, granted, held, demo, has = _orgs(db_session)
    undo = tmp_path / "undo.json"
    A.apply(db_session, NAMES, TAGS, execute=True, undo_out=str(undo), out=lambda _l: None)
    assert _rows(db_session, granted.id) == ([("Home Health", "specialty:home-health", True)],
                                             [("In-Home Services", "service", "service:in-home-services")])
    assert _rows(db_session, core.id) == ([], []) and _rows(db_session, held.id) == ([], [])
    assert len(_rows(db_session, has.id)[0]) == 1           # its own row is left as it is
    doc = json.loads(undo.read_text())
    assert len(doc["added"]["specialties"]) == 2 and len(doc["added"]["tags"]) == 2
    # Idempotent: a second run adds nothing.
    again = A.apply(db_session, NAMES, TAGS, execute=False, undo_out=None, out=lambda _l: None)
    assert all(not o["specialties"] and not o["tags"] for o in again["plan"]["orgs"])
    got = A.run_undo(db_session, doc, execute=True, out=lambda _l: None)
    assert len(got["deleted"]) == 4 and got["refused"] == []
    assert _rows(db_session, granted.id) == ([], [])
    assert len(_rows(db_session, has.id)[0]) == 1


def test_the_undo_refuses_a_row_something_links_to(db_session, tmp_path):
    core, granted, held, demo, has = _orgs(db_session)
    undo = tmp_path / "undo.json"
    A.apply(db_session, NAMES, [], execute=True, undo_out=str(undo), out=lambda _l: None)
    spec = db_session.query(Specialty).filter_by(org_id=granted.id).one()
    office = Office(org_id=granted.id, provider_name="Fixture Home Health Agency", specialty="Home Health",
                    specialty_id=spec.id)
    db_session.add(office)
    db_session.commit()
    got = A.run_undo(db_session, json.loads(undo.read_text()), execute=True, out=lambda _l: None)
    assert len(got["refused"]) == 1 and "offices.specialty_id" in got["refused"][0]
    assert db_session.get(Specialty, spec.id) is not None


def test_execute_needs_an_undo_file(db_session):
    _orgs(db_session)
    with pytest.raises(A.Refused):
        A.apply(db_session, NAMES, TAGS, execute=True, undo_out=None, out=lambda _l: None)


def test_the_master_is_refused(monkeypatch, capsys):
    # An invented ref for the shared directory project, set through the guard's setting.
    monkeypatch.setenv("DB_GUARD_SHARED_REF", "examplesharedrefabcd")
    monkeypatch.setenv("X_URL", "postgresql://postgres.examplesharedrefabcd:pw@aws-0-us-east-1.pooler.supabase.com"
                                ":5432/postgres")
    assert A.main(["--db-var", "X_URL", "--names", "Home Health"]) == 1
    assert "MASTER" in capsys.readouterr().out


def test_an_unset_variable_is_refused(monkeypatch, capsys):
    monkeypatch.delenv("X_UNSET_URL", raising=False)
    assert A.main(["--db-var", "X_UNSET_URL", "--names", "Home Health"]) == 1


PG = os.environ.get("RFX_TEST_PG_URL", "")


def _local_pg() -> str:
    """RFX_TEST_PG_URL, once `db_url_guard` classifies it as a local Postgres. The master and production are
    refused loudly, never skipped."""
    import db_url_guard

    role = db_url_guard.classify_url(PG)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused(
            "RFX_TEST_PG_URL names the master or production; this test refuses to run against either.")
    assert role == db_url_guard.LOCAL_POSTGRES, "RFX_TEST_PG_URL must classify as a local Postgres instance."
    return PG


@pytest.mark.skipif(not PG, reason="set RFX_TEST_PG_URL to a local Postgres instance to run this check")
def test_on_a_throwaway_local_postgres_database(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from app.db import Base

    pg = _local_pg()
    name = "rfx_p0_addentries_%s" % uuid.uuid4().hex[:8]
    admin = create_engine(pg, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text("CREATE DATABASE %s" % name))
    url = pg.rsplit("/", 1)[0] + "/" + name
    try:
        eng = create_engine(url)
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng)()
        _orgs(db)
        monkeypatch.setenv("P0_TEST_URL", url)
        undo = tmp_path / "undo.json"
        assert A.main(["--db-var", "P0_TEST_URL", "--names", "Home Health", "--tags", "In-Home Services"]) == 0
        assert db.query(Specialty).count() == 1
        assert A.main(["--db-var", "P0_TEST_URL", "--names", "Home Health", "--tags", "In-Home Services",
                       "--execute", "--undo-out", str(undo)]) == 0
        db.expire_all()
        assert db.query(Specialty).count() == 3 and db.query(Tag).count() == 3
        assert A.main(["--db-var", "P0_TEST_URL", "--run-undo", str(undo), "--execute"]) == 0
        db.expire_all()
        assert db.query(Specialty).count() == 1 and db.query(Tag).count() == 1
        db.close()
        eng.dispose()
    finally:
        with admin.connect() as c:
            c.execute(text("DROP DATABASE IF EXISTS %s WITH (FORCE)" % name))
        admin.dispose()
