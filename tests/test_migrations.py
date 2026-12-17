"""The schema runner (`app/migrations`) and its frozen baseline revision.

(a) The baseline builds exactly what the models declare (`Base.metadata` plus
    the tables no model maps, `app/migrations/unmapped.py`): every table,
    column, type, nullability, default, key, index, unique and check, on
    SQLite and on a local Postgres (RFX_TEST_PG_URL; skipped without it).
(b) The runner is idempotent and refuses a database it did not build, a
    revision it does not know, and an unsupported database.
(c) The app refuses to start, with a plain message, unless the database is at
    the head revision; an empty database brought up with `db upgrade` starts.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.engine import make_url

from app import migrations
from app.db import Base
from app.migrations import unmapped

ROOT = Path(__file__).resolve().parent.parent
PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()
needs_pg = pytest.mark.skipif(not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)")


def _norm_type(t) -> str:
    return str(t.compile() if hasattr(t, "compile") else t).upper().replace(" ", "")


def _shape(engine) -> dict:
    """Everything the inspector reports about every table, normalized for comparison."""
    insp = inspect(engine)
    out = {}
    for table in sorted(insp.get_table_names()):
        if table == "schema_migrations":
            continue
        cols = {c["name"]: (str(c["type"]).upper().replace(" ", ""), c["nullable"],
                            (str(c.get("default")) if c.get("default") is not None else None))
                for c in insp.get_columns(table)}
        pk = tuple(insp.get_pk_constraint(table).get("constrained_columns") or ())
        fks = sorted((tuple(f["constrained_columns"]), f["referred_table"], tuple(f["referred_columns"]),
                      (f.get("options") or {}).get("ondelete"))
                     for f in insp.get_foreign_keys(table))
        idx = sorted((i["name"], tuple(str(c) for c in i["column_names"]), bool(i["unique"]))
                     for i in insp.get_indexes(table))
        uqs = sorted((u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(table))
        cks = sorted((c["name"], " ".join(str(c["sqltext"]).split())) for c in insp.get_check_constraints(table))
        out[table] = {"columns": cols, "pk": pk, "fks": fks, "indexes": idx, "uniques": uqs, "checks": cks}
    return out


def _models_metadata() -> list[MetaData]:
    return [Base.metadata, unmapped.metadata]


def _compare(baseline_engine, models_engine) -> None:
    got, want = _shape(baseline_engine), _shape(models_engine)
    assert sorted(got) == sorted(want), (sorted(set(got) ^ set(want)))
    for table in want:
        for part in ("columns", "pk", "fks", "indexes", "uniques", "checks"):
            assert got[table][part] == want[table][part], (table, part)


# --- (a) baseline == the models ---------------------------------------------------------------------


def test_the_baseline_builds_what_the_models_declare_sqlite(tmp_path):
    base = create_engine(f"sqlite:///{tmp_path / 'baseline.db'}")
    models = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
    try:
        assert migrations.upgrade(base) == list(migrations.REVISIONS)
        for md in _models_metadata():
            md.create_all(bind=models)
        _compare(base, models)
        # The inspector skips expression indexes on SQLite; compare their stored definitions too.
        assert _sqlite_index_sql(base) == _sqlite_index_sql(models)
    finally:
        base.dispose()
        models.dispose()


def _sqlite_index_sql(engine) -> dict:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"))
        return {name: " ".join(sql.split()) for name, sql in rows}


@pytest.fixture()
def pg_database():
    """A throwaway database on the local Postgres; dropped afterwards."""
    admin_url = make_url(PG_URL)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    names = []

    def make() -> str:
        name = f"rfx_mig_{uuid.uuid4().hex[:10]}"
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        names.append(name)
        return admin_url.set(database=name).render_as_string(hide_password=False)

    try:
        yield make
    finally:
        with admin.connect() as conn:
            for name in names:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@needs_pg
def test_the_baseline_builds_what_the_models_declare_postgres(pg_database):
    base = create_engine(pg_database())
    models = create_engine(pg_database())
    try:
        assert migrations.upgrade(base) == list(migrations.REVISIONS)
        with models.begin() as conn:
            for ext in ("pg_trgm", "citext", "unaccent"):
                conn.execute(text(f"CREATE EXTENSION IF NOT EXISTS {ext}"))
        for md in _models_metadata():
            md.create_all(bind=models)
        _compare(base, models)
        with base.connect() as conn:
            # Postgres-only checks the models attach (app/pg_checks.py) are there.
            names = {r for (r,) in conn.execute(text("SELECT conname FROM pg_constraint WHERE contype = 'c'"))}
            assert {"ck_offices_postal_code", "ck_ticket_messages_kind"} <= names
            # Every table has row security on and no policy: only the server's own role reads it.
            off = [r for (r,) in conn.execute(text(
                "SELECT relname FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace "
                "AND relname <> 'schema_migrations' AND NOT relrowsecurity"))]
            assert off == []
    finally:
        base.dispose()
        models.dispose()


def test_the_sqlite_baseline_carries_no_postgres_only_piece():
    pg_only = re.compile(r"\b(ck_offices_postal_code|ix_support_tickets_escalated)\b")
    sql = "\n".join(migrations.baseline_sql("sqlite"))
    assert not pg_only.search(sql) and "ROW LEVEL SECURITY" not in sql
    pg = "\n".join(migrations.baseline_sql("postgresql"))
    assert set(pg_only.findall(pg)) == {"ck_offices_postal_code", "ix_support_tickets_escalated"}
    assert "ENABLE ROW LEVEL SECURITY" in pg


# --- (b) the runner -------------------------------------------------------------------------------


def test_upgrade_is_idempotent_and_status_reads_head(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    try:
        empty = migrations.status(engine)
        assert not empty.at_head and "empty" in empty.describe()
        assert migrations.upgrade(engine, dry_run=True) == list(migrations.REVISIONS)
        assert inspect(engine).get_table_names() == []  # a dry run changes nothing
        assert migrations.upgrade(engine) == list(migrations.REVISIONS)
        assert migrations.upgrade(engine) == []
        assert migrations.status(engine).at_head
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM schema_migrations")).scalar_one() == len(migrations.REVISIONS)
    finally:
        engine.dispose()


def test_upgrade_refuses_a_newer_or_unknown_revision(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    try:
        migrations.upgrade(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO schema_migrations (revision, applied_at) "
                              "VALUES ('0999_from_the_future', CURRENT_TIMESTAMP)"))
        with pytest.raises(migrations.MigrationError, match="0999_from_the_future"):
            migrations.upgrade(engine)
        with pytest.raises(migrations.SchemaNotAtHead, match="newer code"):
            migrations.check_at_head(engine)
    finally:
        engine.dispose()


def test_upgrade_refuses_a_database_it_did_not_build(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE offices (id integer primary key)"))
        with pytest.raises(migrations.MigrationError, match="not built by this runner"):
            migrations.upgrade(engine)
        assert inspect(engine).get_table_names() == ["offices"]
    finally:
        engine.dispose()


def test_a_failed_upgrade_leaves_nothing_behind_sqlite(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    real = migrations.baseline_sql("sqlite")
    monkeypatch.setattr(migrations._module("0001_baseline"), "baseline_sql",
                        lambda dialect, revision="0001_baseline": real[:20] + ["BROKEN"])
    try:
        with pytest.raises(Exception):
            migrations.upgrade(engine)
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_an_unsupported_database_is_refused():
    with pytest.raises(migrations.MigrationError, match="Unsupported"):
        migrations.baseline_sql("mysql")


@needs_pg
def test_upgrade_is_idempotent_postgres(pg_database):
    engine = create_engine(pg_database())
    try:
        assert migrations.upgrade(engine) == list(migrations.REVISIONS)
        assert migrations.upgrade(engine) == []
        migrations.check_at_head(engine)
    finally:
        engine.dispose()


# --- (c) the app's start-up check -----------------------------------------------------------------


def _boot(db_url: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "DATABASE_URL": db_url, "AUTH_DEV_MODE": "1", "APP_ENV": "development",
           "RATE_LIMIT_DISABLED": "1",
           "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-c", "import app.main; print('started')"], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=120)


def test_the_app_refuses_to_start_on_an_empty_database_and_says_what_to_run(tmp_path):
    done = _boot(f"sqlite:///{tmp_path / 'empty.db'}")
    assert done.returncode != 0 and "started" not in done.stdout
    assert "The database is empty. Run `python -m app.admin db upgrade`" in done.stderr


def test_the_app_starts_after_db_upgrade(tmp_path):
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    env = {"PATH": "/usr/bin:/bin", "DATABASE_URL": url}
    up = subprocess.run([sys.executable, "-m", "app.admin", "db", "upgrade"], cwd=str(ROOT), env=env,
                        capture_output=True, text=True, timeout=120)
    assert up.returncode == 0, up.stderr
    assert "Applied: " + ", ".join(migrations.REVISIONS) in up.stdout
    again = subprocess.run([sys.executable, "-m", "app.admin", "db", "status"], cwd=str(ROOT), env=env,
                           capture_output=True, text=True, timeout=120)
    assert again.returncode == 0 and "current revision" in again.stdout
    done = _boot(url)
    assert done.returncode == 0, done.stderr
    assert "started" in done.stdout


def test_the_app_refuses_a_database_ahead_of_it(tmp_path):
    url = f"sqlite:///{tmp_path / 'ahead.db'}"
    engine = create_engine(url)
    migrations.upgrade(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO schema_migrations (revision, applied_at) VALUES ('0002_later', CURRENT_TIMESTAMP)"))
    engine.dispose()
    done = _boot(url)
    assert done.returncode != 0
    assert "0002_later" in done.stderr and "newer code" in done.stderr


def test_the_test_suite_schema_is_the_baseline(db_session):
    """The suite copies a schema built from the models (tests/_schema_template.py) and records the baseline in it;
    this holds the two together: what the suite runs on is what `db upgrade` builds."""
    assert migrations.status(db_session.get_bind()).at_head


# --- (d) 0002_sign_in_setup_links on a database at the public baseline --------------------------------------------


def _at_baseline(engine) -> None:
    """A database as the public baseline left it: 0001 applied, nothing after."""
    with engine.begin() as conn:
        migrations._module("0001_baseline").upgrade(conn)
        migrations.record(conn, "0001_baseline")


def _upgrade_keeps_rows_and_adds_the_links(engine) -> None:
    _at_baseline(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO organizations (id, name, slug, kind) VALUES ('o1', 'Invented', 'invented', "
                          "'tenant')"))
        conn.execute(text("INSERT INTO users (id, org_id, username, role, auth_subject, analytics_excluded) "
                          "VALUES ('u1', 'o1', 'pat', 'owner', 'supabase-id', false)"))
    status = migrations.status(engine)
    later = ["0002_sign_in_setup_links", "0003_geo_town_name_lookup", "0004_office_points",
             "0005_office_place_suggestions", "0006_office_point_unreadable"]
    assert not status.at_head and status.pending == later
    assert migrations.upgrade(engine) == later
    assert migrations.status(engine).at_head
    with engine.begin() as conn:
        assert conn.execute(text("SELECT auth_subject FROM users WHERE id = 'u1'")).scalar_one() == "supabase-id"
        conn.execute(text("INSERT INTO sign_in_setup_links (id, user_id, org_id, code_hash, address, expires_at) "
                          "VALUES ('l1', 'u1', 'o1', 'h1', 'pat@example.org', CURRENT_TIMESTAMP)"))
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO sign_in_setup_links (id, user_id, org_id, code_hash, address, "
                              "expires_at) VALUES ('l2', 'u1', 'o1', 'h1', 'pat@example.org', CURRENT_TIMESTAMP)"))
    # The map's tables (0004): empty, and the switch starts off.
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM office_points")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM map_lookups")).scalar_one() == 0


def test_a_database_at_the_public_baseline_upgrades_to_the_setup_links_sqlite(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    try:
        _upgrade_keeps_rows_and_adds_the_links(engine)
    finally:
        engine.dispose()


@needs_pg
def test_a_database_at_the_public_baseline_upgrades_to_the_setup_links_postgres(pg_database):
    engine = create_engine(pg_database())
    try:
        _upgrade_keeps_rows_and_adds_the_links(engine)
        with engine.connect() as conn:
            for table in ("sign_in_setup_links", "office_points", "map_lookups"):
                assert conn.execute(text("SELECT relrowsecurity FROM pg_class WHERE relname = :t"), {"t": table})\
                    .scalar_one() is True
    finally:
        engine.dispose()


def test_the_baseline_files_are_unchanged():
    """The public baseline is frozen; a schema change is a new revision."""
    import hashlib
    digests = {d: hashlib.sha256((migrations.SQL_DIR / f"0001_baseline.{d}.sql").read_bytes()).hexdigest()
               for d in migrations.DIALECTS}
    assert digests == BASELINE_DIGESTS


BASELINE_DIGESTS = {'sqlite': '0cb1717db5f6bb594538275c62594ed1db9551648c3c535aea4dced55e02db27', 'postgresql': 'c12f3d7823a4e2a58923ef19bacae7614b745b80c8bcd09e0d22ee225d4a1e51'}
