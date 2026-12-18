"""An Undo and a catalog change never interleave.

`POST /snapshots/{id}/restore` takes the clinic's list lock (`snapshots.lock_clinic_list`) before it
reads the catalog, and the specialty and subspecialty create, rename, delete and merge routes take it
too. Without it, a plain `DELETE /specialties/{name}` landing while a restore rewrote the catalog could
remove a row the restore was about to update, and the restore would answer 500 (`StaleDataError: UPDATE
statement on table 'specialties' expected to update 2 row(s); 1 were matched`). Every catalog write takes
the same lock first, so the two run one after the other.

On SQLite the lock is a no-op (one writer), so the route tests prove the lock is the first thing each route does;
the Postgres test (RFX_TEST_PG_URL) proves a delete waits while the lock is held. Fictional fixture data only.
"""
import os

import pytest

from app import snapshots, touch

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

STEWARD = "steward@example.org"

# Every route that writes a clinic's specialty or subspecialty catalog. Bodies are valid shapes, so each request
# reaches the route (any answer after that is fine: the lock comes first either way).
CATALOG_WRITES = [
    ("post", "/specialties", {"json": {"value": "Cardiology"}}),
    ("patch", "/specialties/rename", {"json": {"old_value": "Fictional Nothing", "new_value": "Cardiology"}}),
    ("delete", "/specialties/Fictional%20Nothing", {}),
    ("post", "/specialties/merge", {"json": {"source_values": ["Fictional Nothing"], "target_value": "Cardiology"}}),
    ("post", "/subspecialties", {"json": {"value": "Electrophysiology"}}),
    ("patch", "/subspecialties/rename", {"json": {"old_value": "Fictional Nothing", "new_value": "Pediatric"}}),
    ("delete", "/subspecialties/Fictional%20Nothing", {}),
    ("post", "/subspecialties/merge",
     {"json": {"source_values": ["Fictional Nothing"], "target_value": "Electrophysiology"}}),
]


@pytest.mark.parametrize("method,path,kwargs", CATALOG_WRITES, ids=[f"{m} {p}" for m, p, _ in CATALOG_WRITES])
def test_a_catalog_write_takes_the_clinic_lock_first(client, seeded, monkeypatch, method, path, kwargs):
    calls = []
    real_lock, real_core = snapshots.lock_clinic_list, touch.refuse_core_write
    monkeypatch.setattr(snapshots, "lock_clinic_list",
                        lambda db, org_id: (calls.append(("lock", org_id)), real_lock(db, org_id))[1])
    monkeypatch.setattr(touch, "refuse_core_write",
                        lambda db, org_id: (calls.append(("read", org_id)), real_core(db, org_id))[1])
    resp = getattr(client, method)(path, headers=auth_headers(STEWARD), **kwargs)
    assert resp.status_code != 422, resp.text   # the route ran
    org_id = seeded["org"].id
    assert calls[:2] == [("lock", org_id), ("read", org_id)], calls


def test_the_restore_and_the_catalog_routes_share_one_lock():
    """One helper, one key: the catalog routes call `snapshots.lock_clinic_list` itself (the restore's)."""
    from app.routers import specialties as route

    seen = []
    real = snapshots.lock_clinic_list
    try:
        snapshots.lock_clinic_list = lambda db, org_id: seen.append(org_id)
        route._lock_catalog(None, "org-fictional")
    finally:
        snapshots.lock_clinic_list = real
    assert seen == ["org-fictional"]


def test_the_restore_route_takes_the_lock_before_its_safety_snapshot(client, seeded, db_session, monkeypatch):
    """The same order as the catalog routes: lock, then read and snapshot. The safety snapshot's clean-up deletes
    the clinic's expired snapshots, as a catalog route's snapshot does; a restore that took the lock only after it
    could deadlock with a catalog route that holds the lock and is snapshotting."""
    from app.routers import snapshots as restore_route

    made = client.post("/specialties", json={"value": "Cardiology"}, headers=auth_headers(STEWARD))
    assert made.status_code == 201, made.text
    snap = restore_route.create_snapshot(db_session, seeded["org"].id, "fictional_point", "before", None)
    db_session.commit()
    calls = []
    real_lock, real_core, real_make = snapshots.lock_clinic_list, touch.refuse_core_write, restore_route.create_snapshot
    monkeypatch.setattr(snapshots, "lock_clinic_list",
                        lambda db, org_id: (calls.append("lock"), real_lock(db, org_id))[1])
    monkeypatch.setattr(touch, "refuse_core_write", lambda db, org_id: (calls.append("read"), real_core(db, org_id))[1])
    monkeypatch.setattr(restore_route, "create_snapshot", lambda *a, **k: (calls.append("snapshot"), real_make(*a, **k))[1])
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text
    assert calls[:3] == ["lock", "read", "snapshot"], calls


RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")


@pytest.mark.skipif(not RFX_TEST_PG_URL, reason="set RFX_TEST_PG_URL to a local Postgres to run the two-session race")
def test_pg_a_delete_waits_while_a_restore_holds_the_clinic_lock():
    """The race on a real Postgres, two sessions: while session A holds the clinic's lock (as a restore does
    for its whole transaction), session B's plain specialty delete waits; once A commits, B deletes. Throwaway
    database from the models, dropped in a `finally`; refuses the master and production (db_url_guard)."""
    import secrets
    import threading

    import db_url_guard
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session

    from app.models import Organization, Role, Specialty, User
    from app.routers import specialties as route

    from ._schema_template import create_schema

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused("RFX_TEST_PG_URL names the master or production; refused.")
    assert role == db_url_guard.LOCAL_POSTGRES
    name = f"rfx_cat_lock_{secrets.token_hex(4)}"
    admin = create_engine(RFX_TEST_PG_URL, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(make_url(RFX_TEST_PG_URL).set(database=name).render_as_string(hide_password=False))
        create_schema(engine)
        with Session(engine) as s:
            org = Organization(name="Catalog Lock Fictional Clinic", slug=f"cat-lock-{secrets.token_hex(3)}")
            turn_on_specialty_links(org)
            s.add(org)
            s.flush()
            user = User(org_id=org.id, username="catlocksteward", email="catlock@catlock.example.org",
                        auth_email="catlock@catlock.example.org", role=Role.steward)
            s.add(user)
            s.add(Specialty(org_id=org.id, name="Fictional Sleep Studies"))
            s.commit()
            org_id, user_id = org.id, user.id
        out = {}

        def delete_b():
            with Session(engine) as b:
                try:
                    out["b"] = route.delete_specialty("Fictional Sleep Studies", "", b, b.get(User, user_id))
                except Exception as exc:  # surfaced by the asserts below
                    out["b_error"] = exc

        with Session(engine) as a:
            snapshots.lock_clinic_list(a, org_id)  # A is mid-restore: it holds the clinic's lock
            thread = threading.Thread(target=delete_b)
            thread.start()
            thread.join(timeout=1.5)
            assert thread.is_alive(), f"the delete did not wait for the clinic's lock: {out}"
            with Session(engine) as peek:
                assert peek.query(Specialty).filter_by(org_id=org_id).count() == 1
            a.commit()  # releases the lock
        thread.join(timeout=30)
        assert not thread.is_alive() and "b_error" not in out, out
        assert out["b"]["kind"] == "delete"
        with Session(engine) as s:
            assert s.query(Specialty).filter_by(org_id=org_id).count() == 0
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
