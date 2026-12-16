"""Unique-value races across the routes, SQLite level.

Each route below checked a unique value in Python and then wrote it; two requests at once
both passed the check and the database's key refused the second as a 500. Here the race is
forced one request at a time: the route's own check is made to miss once (or a second
connection writes the clashing row between the check and the write), and the route must
answer what a sequential repeat answers. Any other integrity error still raises.

The locks (`unique_clash.lock_rows`) and savepoints (`insert_or_refind`) act on Postgres
only; their real two-connection races are in tests/test_unique_clash_races_pg.py.
"""
import sqlite3

import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.exc import IntegrityError

from app.models import User

from .conftest import auth_headers


def _integrity(message: str) -> IntegrityError:
    return IntegrityError("INSERT ...", {}, sqlite3.IntegrityError(message))


def _second_connection(db_session, table, **values):
    """Commits one row through a connection of its own: the other request of the race."""
    other = create_engine(db_session.get_bind().url)
    try:
        with other.begin() as conn:
            conn.execute(insert(table).values(**values))
    finally:
        other.dispose()


def _miss_once(monkeypatch, module, name, missed):
    """`module.name` answers `missed` on its first call, then is itself again."""
    real = getattr(module, name)
    calls = []

    def once(*args, **kwargs):
        if not calls:
            calls.append(True)
            return missed
        return real(*args, **kwargs)
    monkeypatch.setattr(module, name, once)
    return calls


# -- the mapping: names SQLite does not print ------------------------------------------

def test_sqlite_mapping_knows_primary_keys_column_uniques_and_expression_indexes():
    from app.unique_clash import is_unique_violation

    assert is_unique_violation(_integrity("UNIQUE constraint failed: team_members.team_id, team_members.user_id"),
                               "team_members_pkey")
    assert is_unique_violation(_integrity("UNIQUE constraint failed: users.username"),
                               ("uq_users_username", "users_username_key"))
    assert is_unique_violation(_integrity("UNIQUE constraint failed: index 'uq_tags_org_type_name'"),
                               "uq_tags_org_type_name")
    assert not is_unique_violation(_integrity("UNIQUE constraint failed: users.email"), "users_username_key")
    assert not is_unique_violation(_integrity("FOREIGN KEY constraint failed"), "team_members_pkey")
    assert not is_unique_violation(_integrity("NOT NULL constraint failed: users.username"), "users_username_key")


def test_once_more_on_clash_runs_again_only_for_the_named_key(db_session):
    from app.unique_clash import once_more_on_clash

    runs = []

    def run():
        runs.append(True)
        if len(runs) == 1:
            raise _integrity("UNIQUE constraint failed: users.username")
        return "second"
    assert once_more_on_clash(db_session, "users_username_key", run) == "second" and len(runs) == 2

    def other():
        raise _integrity("NOT NULL constraint failed: users.username")
    with pytest.raises(IntegrityError):
        once_more_on_clash(db_session, "users_username_key", other)

    def always():
        raise _integrity("UNIQUE constraint failed: users.username")
    with pytest.raises(IntegrityError):
        once_more_on_clash(db_session, "users_username_key", always)


# -- PATCH /users/{id}: a rename racing a rename, with a role in the same body -------------

def test_a_rename_with_a_role_change_racing_another_rename_is_the_409_not_500(client, seeded, db_session,
                                                                               monkeypatch):
    from app.routers import users as users_router

    staff = seeded["users"]["staff"]
    org_id = seeded["org"].id
    real = users_router._is_synthetic_auth_email
    fired = []

    def racing(email):            # right after the route's own username check
        if not fired:
            fired.append(True)
            _second_connection(db_session, User.__table__, id="race-user-1", org_id=org_id, username="taken-name",
                               email="taken@example.org", auth_email="taken@example.org", role="staff")
        return real(email)
    monkeypatch.setattr(users_router, "_is_synthetic_auth_email", racing)
    resp = client.patch(f"/users/{staff.id}", json={"username": "taken-name", "role": "steward"},
                        headers=auth_headers("owner@example.org"))
    assert fired
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "A user with username 'taken-name' already exists"
    db_session.expire_all()
    assert db_session.get(User, staff.id).username == "staff"


# -- PATCH /specialties/rename: a clash on the tag's name key runs once more -------------

def test_specialty_rename_runs_once_more_on_the_tag_name_key_and_raises_anything_else(client, seeded,
                                                                                    monkeypatch):
    from app.routers import specialties

    calls = []

    def flaky(body, db, user):
        calls.append(True)
        if len(calls) == 1:
            raise _integrity("UNIQUE constraint failed: index 'uq_tags_org_type_name'")
        return {"affected": 0, "kind": "rename", "carried": None, "left_as_is": None, "change_id": None}
    monkeypatch.setattr(specialties, "_rename_specialty", flaky)
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Heart"},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200 and len(calls) == 2, resp.text

    def broken(body, db, user):
        raise _integrity("FOREIGN KEY constraint failed")
    monkeypatch.setattr(specialties, "_rename_specialty", broken)
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Heart"},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 500
