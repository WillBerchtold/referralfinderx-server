"""The snapshot-restore citation tests, run on a real Postgres in the master's
shape.

`test_snapshot_restore_citations.py` runs on SQLite, where
`insurance_status_sources` is built from the model. The bug it guards -- a
restore deleting a status row an engine citation names (ON DELETE RESTRICT on
the composite key) -- only bites on Postgres, so this file re-runs the very
same tests against a scratch Postgres database built from the master's shape
(`createdb -T rfx_dc_base rfx_dc_api_restore_<n>`).

Fenced like the other Postgres tests here:
  * skipped unless `RFX_TEST_PG_MASTER_SHAPE_URL` is set (not the shared `RFX_TEST_PG_URL`, which may point at a
    plain database without the master's shape);
  * the URL must classify as a LOCAL Postgres (`db_url_guard`), and may not
    name `rfx_dc_base` itself;
  * every test runs inside one outer transaction that is rolled back, so the
    scratch database is left as it was built.

Run:  RFX_TEST_PG_MASTER_SHAPE_URL=postgresql://postgres@127.0.0.1:54317/rfx_dc_api_restore_1 \
      .venv/bin/python -m pytest -q tests/test_snapshot_restore_citations_pg.py
"""
import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_MASTER_SHAPE_URL")  # its own switch: the shared RFX_TEST_PG_URL may point at a plain database

pytestmark = pytest.mark.skipif(
    not RFX_TEST_PG_URL,
    reason="set RFX_TEST_PG_MASTER_SHAPE_URL to a scratch local Postgres database in the master's shape to run the restore tests on Postgres",
)

# The same tests and their fixtures; only `db_session` is replaced below.
from .test_snapshot_restore_citations import (  # noqa: E402,F401
    _fresh_catalog_cache,
    master_shaped,
    test_a_cited_status_the_snapshot_lacks_is_kept,
    test_a_database_without_the_citation_table_restores,
    test_a_restore_answers_200_when_a_status_is_cited,
    test_a_restore_without_citations_still_puts_every_status_back,
    test_an_unchanged_status_keeps_its_engine_date,
)


def _checked_url() -> str:
    import db_url_guard

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused(
            "RFX_TEST_PG_MASTER_SHAPE_URL names the master or production; this test refuses to run against either.")
    assert role == db_url_guard.LOCAL_POSTGRES, "RFX_TEST_PG_MASTER_SHAPE_URL must classify as a local Postgres instance."
    name = make_url(RFX_TEST_PG_URL).database or ""
    assert name != "rfx_dc_base", "run on a scratch copy (rfx_dc_api_restore_<n>), never on rfx_dc_base itself"
    return RFX_TEST_PG_URL


@pytest.fixture()
def db_session():
    engine = create_engine(_checked_url())
    # The master's shape: the citation table with its RESTRICT key on the
    # status pair. If the scratch copy lacks it, the proof below would be empty.
    assert sa_inspect(engine).has_table("insurance_status_sources"), "scratch database is not in the master's shape"
    assert engine.dialect.name == "postgresql"
    connection = engine.connect()
    outer = connection.begin()
    session = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")()
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()
        engine.dispose()
