"""On a real Postgres: two requests from one
person at once on `POST /saved-filters` / `PATCH /saved-filters/{id}` never answer 500.

The overlap is forced, not hoped for: every session the routes get sleeps 0.5 s before it
flushes a saved filter, so both requests are inside the check-to-commit window. Each race
runs twice -- with the route's per-person lock (the normal path: the second request waits
and then answers as it would one at a time) and with the lock switched off (the path where
the unique constraint `uq_saved_filter_user_name` refuses the second write, and the route
maps exactly that constraint).

Skipped unless RFX_TEST_PG_DSN names a scratch Postgres database (tests only; each test
builds its own schema there and drops it afterwards). No network otherwise.
"""
import os
import threading
import time
import uuid

import pytest

from ._schema_template import create_schema

pytestmark = pytest.mark.pg

DSN = os.environ.get("RFX_TEST_PG_DSN", "").strip()
SKIP = pytest.mark.skipif(not DSN, reason="RFX_TEST_PG_DSN is not set: these races need a real Postgres")
STAFF = "staff@race.example.org"


@pytest.fixture()
def pg_app(monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.db import Base, get_db
    from app.main import app
    from app.models import Organization, Role, SavedFilter, User

    schema = f"fa3_{uuid.uuid4().hex[:10]}"
    admin = create_engine(DSN)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(DSN, connect_args={"options": f"-c search_path={schema}"}, pool_size=6)
    try:
        create_schema(engine)
        make = sessionmaker(bind=engine)
        with make() as db:
            org = Organization(name="Race Fictional Clinic", slug="race-fictional")
            db.add(org)
            db.flush()
            user = User(org_id=org.id, username="race-staff", email=STAFF, auth_email=STAFF, role=Role.staff)
            db.add(user)
            db.commit()
            user_id = user.id

        def slow_flush(session, _ctx, _instances):
            if any(isinstance(o, SavedFilter) for o in list(session.new) + list(session.dirty)):
                time.sleep(0.5)

        def override():
            session = make()
            event.listen(session, "before_flush", slow_flush)
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override
        yield {"client": TestClient(app), "make": make, "user_id": user_id}
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _at_once(*calls):
    """Run each `call()` in its own thread, released together; their responses in order."""
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, call):
        barrier.wait(timeout=10)
        out[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return out


def _headers():
    return {"X-Dev-User-Email": STAFF}


def _lock_switch(monkeypatch, locked: bool):
    if not locked:
        from app.routers import saved_filters
        monkeypatch.setattr(saved_filters, "_lock_person", lambda db, user_id: None)


def _rows(pg):
    from app.models import SavedFilter
    with pg["make"]() as db:
        return sorted((f.name, f.filters) for f in db.query(SavedFilter).all())


@SKIP
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "constraint"])
def test_two_creates_of_one_name_at_once_both_save_one_row_never_500(pg_app, monkeypatch, locked):
    """One at a time, the second save of a name updates the first in place (201); at once, the same."""
    _lock_switch(monkeypatch, locked)
    client = pg_app["client"]
    a, b = _at_once(
        lambda: client.post("/saved-filters", json={"name": "Same", "filters": {"a": True}}, headers=_headers()),
        lambda: client.post("/saved-filters", json={"name": "Same", "filters": {"b": True}}, headers=_headers()),
    )
    assert sorted([a.status_code, b.status_code]) == [201, 201], (a.text, b.text)
    rows = _rows(pg_app)
    assert len(rows) == 1 and rows[0][0] == "Same" and rows[0][1] in ({"a": True}, {"b": True})


@SKIP
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "constraint"])
def test_two_renames_to_one_name_at_once_are_one_200_and_one_409(pg_app, monkeypatch, locked):
    _lock_switch(monkeypatch, locked)
    client = pg_app["client"]
    first = client.post("/saved-filters", json={"name": "First", "filters": {}}, headers=_headers()).json()["id"]
    second = client.post("/saved-filters", json={"name": "Second", "filters": {}}, headers=_headers()).json()["id"]
    a, b = _at_once(
        lambda: client.patch(f"/saved-filters/{first}", json={"name": "Same"}, headers=_headers()),
        lambda: client.patch(f"/saved-filters/{second}", json={"name": "Same"}, headers=_headers()),
    )
    assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
    loser = a if a.status_code == 409 else b
    assert loser.json()["detail"] == "You already have a saved filter called 'Same'"
    names = sorted(name for name, _ in _rows(pg_app))
    assert names in (["First", "Same"], ["Same", "Second"])


@SKIP
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "constraint"])
def test_a_create_racing_a_rename_to_its_name_never_500(pg_app, monkeypatch, locked):
    """A create racing a rename to its name (POST /saved-filters with PATCH /saved-filters/{id}): whichever goes second
    answers as it would one at a time -- the rename a 409, or the create a save in place."""
    _lock_switch(monkeypatch, locked)
    client = pg_app["client"]
    existing = client.post("/saved-filters", json={"name": "Old", "filters": {}}, headers=_headers()).json()["id"]
    create, rename = _at_once(
        lambda: client.post("/saved-filters", json={"name": "Same", "filters": {"c": True}}, headers=_headers()),
        lambda: client.patch(f"/saved-filters/{existing}", json={"name": "Same"}, headers=_headers()),
    )
    assert create.status_code == 201, create.text
    assert rename.status_code in (200, 409), rename.text
    if rename.status_code == 409:
        assert rename.json()["detail"] == "You already have a saved filter called 'Same'"
        assert sorted(name for name, _ in _rows(pg_app)) == ["Old", "Same"]
    else:
        assert _rows(pg_app) == [("Same", {"c": True})]


@SKIP
def test_two_creates_at_the_cap_at_once_never_pass_it(pg_app):
    """With nine saved, two new names at once: one saves, the other is the cap's 409."""
    from app.routers.saved_filters import MAX_SAVED_FILTERS
    client = pg_app["client"]
    for i in range(MAX_SAVED_FILTERS - 1):
        assert client.post("/saved-filters", json={"name": f"F{i}", "filters": {}},
                           headers=_headers()).status_code == 201
    a, b = _at_once(
        lambda: client.post("/saved-filters", json={"name": "New A", "filters": {}}, headers=_headers()),
        lambda: client.post("/saved-filters", json={"name": "New B", "filters": {}}, headers=_headers()),
    )
    assert sorted([a.status_code, b.status_code]) == [201, 409], (a.text, b.text)
    loser = a if a.status_code == 409 else b
    assert loser.json()["detail"] == (
        f"You already have {MAX_SAVED_FILTERS} saved filters -- delete one to make room")
    assert len(_rows(pg_app)) == MAX_SAVED_FILTERS
