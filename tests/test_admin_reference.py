"""`python -m app.admin db load-reference`: the vendored insurance tree and
geography, loaded into a fresh database once; the same version is skipped;
another version or a half-loaded set is refused with nothing changed. SQLite,
and a local Postgres when RFX_TEST_PG_URL is set."""
from __future__ import annotations

import io
import os
import uuid

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import geo_reference, insurer_reference
from app.admin import cli
from app.models import GeoReference, GeoTown, InsuranceNode, InsurerReference

PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.skipif(
    not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)"))])
def built(request, tmp_path):
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'ref.db'}"
        assert _run(url, "db", "upgrade")[0] == 0
        yield url
        return
    admin_url = make_url(PG_URL)
    name = f"rfx_ref_{uuid.uuid4().hex[:10]}"
    server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        assert _run(url, "db", "upgrade")[0] == 0
        yield url
    finally:
        with server.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        server.dispose()


def _run(url, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _counts(url):
    engine = create_engine(url)
    try:
        with Session(engine) as db:
            return (db.scalar(select(func.count()).select_from(InsuranceNode)),
                    db.scalar(select(func.count()).select_from(GeoTown)),
                    db.scalars(select(InsurerReference.version)).all(),
                    db.scalars(select(GeoReference.version)).all())
    finally:
        engine.dispose()


def test_load_once_then_skip(built):
    code, out, _ = _run(built, "db", "load-reference", "--dry-run")
    assert code == 0 and "would load" in out and "Dry run" in out
    assert _counts(built) == (0, 0, [], [])
    code, out, err = _run(built, "db", "load-reference")
    assert code == 0, err
    nodes, towns, ins, geo = _counts(built)
    us = insurer_reference.load(insurer_reference.file_of("us"))      # the real list is the default
    assert nodes == len(us.rows()) and towns == len(geo_reference.load().town_rows())
    assert ins == [insurer_reference.LISTS["us"][0]] and geo == [geo_reference.PINNED_VERSION]
    assert f"{towns} town centers loaded ({towns} new" in out           # the centers come with the geography
    code, out, _ = _run(built, "db", "load-reference")
    assert code == 0 and out.count("already loaded") == 2 and "0 town centers loaded" in out
    assert _counts(built)[:2] == (nodes, towns)


def test_the_sample_list_is_asked_for(built):
    code, out, err = _run(built, "db", "load-reference", "--insurance", "sample", "--without-centers")
    assert code == 0, err
    nodes, _, ins, _ = _counts(built)
    assert nodes == len(insurer_reference.load().rows()) and ins == [insurer_reference.PINNED_VERSION]
    assert "town centers" not in out


def test_another_version_is_refused_with_nothing_changed(built):
    engine = create_engine(built)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO insurer_reference (version, sha256) VALUES ('2020-01-01.1', 'x')"))
    engine.dispose()
    code, _, err = _run(built, "db", "load-reference", "--insurance", "sample")
    assert code == 2 and "another insurance version (2020-01-01.1)" in err
    assert _counts(built)[:2] == (0, 0)


def test_a_half_loaded_set_is_refused(built):
    engine = create_engine(built)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO geo_counties (id, state, name) VALUES ('44001', 'RI', 'Bristol')"))
    engine.dispose()
    code, _, err = _run(built, "db", "load-reference")
    assert code == 2 and "only partly loaded" in err
    assert _counts(built)[0] == 0


def test_load_reference_refuses_a_database_not_at_head(tmp_path):
    code, _, err = _run(f"sqlite:///{tmp_path / 'empty.db'}", "db", "load-reference")
    assert code == 2 and "db upgrade" in err
