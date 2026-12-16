"""A saved-filter name clash that only the
database's unique constraint `uq_saved_filter_user_name` catches -- two requests from one
person at once, both past the Python check -- answers what the same clash answers one
request at a time, never a 500. Any other integrity error still raises.

SQLite level: the race is forced by writing the clashing row from a second connection
between the route's check and its commit. The real two-connection race on Postgres is in
tests/test_saved_filter_race_pg.py.
"""
import sqlite3

import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.exc import IntegrityError

from app import markup_guard
from app.models import SavedFilter
from app.unique_clash import is_unique_violation

from .conftest import auth_headers

STAFF = "staff@example.org"


def _second_connection_writes(db_session, user_id: str, name: str):
    """A function that commits a saved filter called `name` for `user_id` through a
    connection of its own -- the other request of the race."""
    url = db_session.get_bind().url

    def write():
        other = create_engine(url)
        try:
            with other.begin() as conn:
                conn.execute(insert(SavedFilter.__table__).values(user_id=user_id, name=name, filters={"other": True}))
        finally:
            other.dispose()
    return write


def _race_at_markup_check(monkeypatch, write):
    """Run `write` once, at the route's markup check: after its name check, before its commit."""
    real = markup_guard.check_json_text
    fired = []

    def racing(*args, **kwargs):
        if not fired:
            fired.append(True)
            write()
        return real(*args, **kwargs)
    monkeypatch.setattr(markup_guard, "check_json_text", racing)
    return fired


# -- the mapping itself --------------------------------------------------------------

def _integrity(message: str) -> IntegrityError:
    return IntegrityError("INSERT ...", {}, sqlite3.IntegrityError(message))


def test_the_named_constraint_maps_on_sqlite():
    assert is_unique_violation(_integrity("UNIQUE constraint failed: saved_filters.user_id, saved_filters.name"),
                               "uq_saved_filter_user_name")


@pytest.mark.parametrize("message", [
    "NOT NULL constraint failed: saved_filters.name",
    "FOREIGN KEY constraint failed",
    "UNIQUE constraint failed: users.email",
    "UNIQUE constraint failed: saved_filters.user_id",
    "CHECK constraint failed: something",
])
def test_nothing_else_maps_on_sqlite(message):
    assert not is_unique_violation(_integrity(message), "uq_saved_filter_user_name")


def test_an_unknown_constraint_name_never_maps():
    assert not is_unique_violation(
        _integrity("UNIQUE constraint failed: saved_filters.user_id, saved_filters.name"), "uq_no_such_constraint")


class _PgDiag:
    def __init__(self, constraint_name):
        self.constraint_name = constraint_name


class _PgError(Exception):
    def __init__(self, pgcode, constraint_name):
        super().__init__("duplicate key value violates unique constraint")
        self.pgcode = pgcode
        self.diag = _PgDiag(constraint_name)


def test_postgres_shape_maps_only_23505_of_the_named_constraint():
    def err(code, name):
        return IntegrityError("INSERT ...", {}, _PgError(code, name))
    assert is_unique_violation(err("23505", "uq_saved_filter_user_name"), "uq_saved_filter_user_name")
    assert not is_unique_violation(err("23505", "uq_users_email"), "uq_saved_filter_user_name")
    assert not is_unique_violation(err("23502", "uq_saved_filter_user_name"), "uq_saved_filter_user_name")
    assert not is_unique_violation(err("23503", None), "uq_saved_filter_user_name")
    assert not is_unique_violation(IntegrityError("x", {}, None), "uq_saved_filter_user_name")


# -- the routes, with the race forced ------------------------------------------------

def test_create_racing_a_create_of_the_same_name_saves_in_place_not_500(client, seeded, db_session, monkeypatch):
    """The sequential answer to saving over an existing name is "updated in place" (201,
    test_saved_filters.py::test_saving_same_name_updates_in_place); the raced one is the same."""
    user_id = seeded["users"]["staff"].id
    fired = _race_at_markup_check(monkeypatch, _second_connection_writes(db_session, user_id, "Race"))
    resp = client.post("/saved-filters", json={"name": "Race", "filters": {"pedi_only": True}},
                       headers=auth_headers(STAFF))
    assert fired
    assert resp.status_code == 201, resp.text
    listed = client.get("/saved-filters", headers=auth_headers(STAFF)).json()
    assert [(f["name"], f["filters"]) for f in listed] == [("Race", {"pedi_only": True})]


def test_rename_racing_a_write_of_the_same_name_is_the_409_not_500(client, seeded, db_session, monkeypatch):
    headers = auth_headers(STAFF)
    saved_id = client.post("/saved-filters", json={"name": "Mine", "filters": {}}, headers=headers).json()["id"]
    user_id = seeded["users"]["staff"].id
    fired = _race_at_markup_check(monkeypatch, _second_connection_writes(db_session, user_id, "Taken"))
    resp = client.patch(f"/saved-filters/{saved_id}", json={"name": "Taken", "filters": {"spanish": True}},
                        headers=headers)
    assert fired
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "You already have a saved filter called 'Taken'"
    names = sorted(f["name"] for f in client.get("/saved-filters", headers=headers).json())
    assert names == ["Mine", "Taken"]           # rolled back: the rename and the filters change both undone
    mine = next(f for f in client.get("/saved-filters", headers=headers).json() if f["name"] == "Mine")
    assert mine["filters"] == {}


def test_another_integrity_error_on_create_still_raises(client, seeded, db_session, monkeypatch):
    """Only the named constraint is answered; a NOT NULL failure is a real bug and stays a 500."""
    real_commit = db_session.commit
    calls = []

    def failing_commit():
        if not calls:
            calls.append(True)
            raise _integrity("NOT NULL constraint failed: saved_filters.name")
        return real_commit()
    monkeypatch.setattr(db_session, "commit", failing_commit)
    resp = client.post("/saved-filters", json={"name": "Boom", "filters": {}}, headers=auth_headers(STAFF))
    assert calls
    assert resp.status_code == 500


def test_another_integrity_error_on_rename_still_raises(client, seeded, db_session, monkeypatch):
    headers = auth_headers(STAFF)
    saved_id = client.post("/saved-filters", json={"name": "Mine", "filters": {}}, headers=headers).json()["id"]
    real_commit = db_session.commit
    calls = []

    def failing_commit():
        if not calls:
            calls.append(True)
            raise _integrity("UNIQUE constraint failed: users.email")
        return real_commit()
    monkeypatch.setattr(db_session, "commit", failing_commit)
    resp = client.patch(f"/saved-filters/{saved_id}", json={"name": "Other"}, headers=headers)
    assert calls
    assert resp.status_code == 500
