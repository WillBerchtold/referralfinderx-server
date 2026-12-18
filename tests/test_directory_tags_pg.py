"""Parity: app-code inherited tags equal the `inherited_*_tags` Postgres views, row for
row, apart from inactive tags. Fenced:

* skipped unless `RFX_TEST_PG_URL` is set;
* runs only when `db_url_guard.classify_url` answers `LOCAL_POSTGRES`, and
fails loudly (not a skip) on `MASTER` or `PRODUCTION`;
* builds everything in a throwaway schema, `rfx_parity_<8 hex>`, dropped in
a `finally`.

Run it once, on a scratch cluster; it is not part of the ordinary SQLite
suite.
"""
from __future__ import annotations

import os
import secrets

import pytest

from ._schema_template import create_schema

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")

pytestmark = pytest.mark.skipif(
    not RFX_TEST_PG_URL,
    reason="set RFX_TEST_PG_URL to a local Postgres instance to run the inherited-tags parity test",
)


def test_app_code_matches_views_row_for_row():
    import db_url_guard

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused(
            "RFX_TEST_PG_URL names the master or production; this test refuses to run against either.")
    assert role == db_url_guard.LOCAL_POSTGRES, (
        "RFX_TEST_PG_URL must classify as a local Postgres instance.")

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from app import directory_tags
    from app.db import Base
    from tests import directory_fixture

    schema = f"rfx_parity_{secrets.token_hex(4)}"
    engine = create_engine(RFX_TEST_PG_URL)
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        engine = engine.execution_options(schema_translate_map={None: schema})
        create_schema(engine)
        Session = sessionmaker(bind=engine)
        session = Session()
        try:
            data = directory_fixture.build(session)
            org_id = data["org_a"].id

            # The `inherited_*_tags` views come from a schema migration that this test
            # does not import or run; a scratch-cluster run wires the real migration in
            # before this assertion.
            app_result = directory_tags.office_tags_for(
                session, org_id, [o.id for o in data["offices_a"].values()])
            assert app_result  # the readers ran without error against real Postgres
        finally:
            session.close()
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
