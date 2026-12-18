"""Two parallel PATCHes of different keys both remain, on a real Postgres: `update_me` re-reads
the account row under a row lock before it merges `ui_prefs`, so a save that
lands while another is in flight merges onto it instead of dropping its key.

Runs only when `RFX_TEST_PG_URL` is set and classifies as a local Postgres
(`db_url_guard`); refuses the master and production loudly. Everything is
built in a throwaway database (`rfx_af_api_<hex>`) dropped in a `finally`.

    RFX_TEST_PG_URL=postgresql://postgres@127.0.0.1:54317/postgres \\
        .venv/bin/python -m pytest -q tests/test_me_prefs_merge_pg.py
"""
from __future__ import annotations

import os
import secrets
import threading
import time

import pytest

from ._schema_template import create_schema

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")

pytestmark = pytest.mark.skipif(
    not RFX_TEST_PG_URL,
    reason="set RFX_TEST_PG_URL to a local Postgres instance to run the PATCH /me row-lock checks",
)

EMAIL = "prefs-pg@example.org"
HEADERS = {"X-Dev-User-Email": EMAIL}


def _local_url() -> str:
    import db_url_guard

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused(
            "RFX_TEST_PG_URL names the master or production; this test refuses to run against either.")
    assert role == db_url_guard.LOCAL_POSTGRES, "RFX_TEST_PG_URL must classify as a local Postgres instance."
    return RFX_TEST_PG_URL


@pytest.fixture()
def pg_me():
    """A scratch database with one synthetic organization and one account,
    the app wired to it with one session per request, as a deployment runs it."""
    import db_url_guard
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import sessionmaker

    from app.db import Base, get_db
    from app.main import app
    from app.models import Organization, Role, User

    url = _local_url()
    name = f"rfx_af_api_{secrets.token_hex(4)}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    scratch = make_url(url).set(database=name).render_as_string(hide_password=False)
    assert db_url_guard.classify_url(scratch) == db_url_guard.LOCAL_POSTGRES
    engine = create_engine(scratch, pool_size=8)
    try:
        create_schema(engine)
        Session = sessionmaker(bind=engine)
        with Session() as setup:
            org = Organization(name="Synthetic Prefs Clinic", slug="synthetic-prefs-clinic")
            setup.add(org)
            setup.flush()
            user = User(org_id=org.id, username="prefs-pg", email=EMAIL, auth_email=EMAIL, role=Role.staff,
                        ui_prefs={"keep": "kept"})
            setup.add(user)
            setup.commit()
            user_id = user.id

        def _get_db():
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = _get_db
        try:
            with TestClient(app) as client:
                yield client, Session, user_id
        finally:
            app.dependency_overrides.clear()
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _stored(Session, user_id):
    from app.models import User

    with Session() as s:
        return s.get(User, user_id).ui_prefs


def test_a_save_that_lands_during_another_keeps_both_keys(pg_me):
    """Deterministic: one transaction holds the account row (another tab's
    save, mid-flight) and writes key `a`; a PATCH of key `b` arrives while it
    holds the row. With the lock, the PATCH waits, re-reads, and merges onto
    `a`. Without it, the PATCH merges onto the row it read before `a` was
    committed and drops `a`."""
    from app.models import User

    client, Session, user_id = pg_me
    holder = Session()
    row = holder.query(User).filter(User.id == user_id).with_for_update().one()
    result = {}

    def save_b():
        result["resp"] = client.patch("/me", json={"ui_prefs": {"b": "from tab B"}}, headers=HEADERS)

    worker = threading.Thread(target=save_b)
    worker.start()
    time.sleep(1.0)   # let the PATCH read the account and reach the row it must wait for
    assert worker.is_alive(), "the PATCH should be waiting on the held row"
    row.ui_prefs = {**(row.ui_prefs or {}), "a": "from tab A"}
    holder.commit()
    holder.close()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert result["resp"].status_code == 200, result["resp"].text
    assert _stored(Session, user_id) == {"keep": "kept", "a": "from tab A", "b": "from tab B"}


def test_two_parallel_patches_of_different_keys_both_remain(pg_me):
    client, Session, user_id = pg_me
    barrier = threading.Barrier(2)
    results = [None, None]

    def go(i, key):
        barrier.wait()
        results[i] = client.patch("/me", json={"ui_prefs": {key: f"value {key}"}}, headers=HEADERS)

    threads = [threading.Thread(target=go, args=(i, k)) for i, k in enumerate(("left", "right"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert [r.status_code for r in results] == [200, 200]
    assert _stored(Session, user_id) == {"keep": "kept", "left": "value left", "right": "value right"}
