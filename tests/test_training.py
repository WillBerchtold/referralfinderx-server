"""Training, read by a Master.

`GET /training/tours`: each person of the clinic with their tour state from `ui_prefs.tour` alone. Master only; Lite, Basic and Advanced answer 403.
(The guide-use counts and the nudge were removed with the analytics area.)
"""
import json

import pytest


from app.training import tour_state

from .conftest import auth_headers

TRAINING_GETS = ("/training/tours",)

# --- who may read -------------------------------------------------------------


@pytest.mark.parametrize("path", TRAINING_GETS)
@pytest.mark.parametrize("email", ("lite@example.org", "staff@example.org", "steward@example.org"))
def test_lite_basic_and_advanced_are_refused(client, seeded, path, email):
    assert client.get(path, headers=auth_headers(email)).status_code == 403


@pytest.mark.parametrize("path", TRAINING_GETS)
def test_a_master_reads(client, seeded, path):
    assert client.get(path, headers=auth_headers("owner@example.org")).status_code == 200


# --- the people and their states -------------------------------------


def _set_tour(db, user, tour, **other):
    user.ui_prefs = {"tour": tour, **other} if tour is not None else (other or None)
    db.commit()


def test_the_list_is_the_clinics_people_without_support(client, db_session, seeded):
    body = client.get("/training/tours", headers=auth_headers("owner@example.org")).json()
    ids = {p["user_id"] for p in body["people"]}
    assert ids == {u.id for u in seeded["users"].values()}
    assert body["self_reported"] is True


def test_only_the_tour_is_returned(client, db_session, seeded):
    staff = seeded["users"]["staff"]
    _set_tour(db_session, staff, {"chapter": "search"}, search_columns=["phone", "website"], theme="dark",
              how_do_i=False)
    body = client.get("/training/tours", headers=auth_headers("owner@example.org"))
    text = body.text
    for leaked in ("search_columns", "website", "theme", "dark", "how_do_i", "ui_prefs"):
        assert leaked not in text
    row = next(p for p in body.json()["people"] if p["user_id"] == staff.id)
    assert set(row) == {"user_id", "username", "display_name", "role", "state", "chapter", "at"}


def _state_of(client, user_id):
    people = client.get("/training/tours", headers=auth_headers("owner@example.org")).json()["people"]
    return next(p for p in people if p["user_id"] == user_id)


def test_each_state_through_the_route(client, db_session, seeded):
    u = seeded["users"]["staff"]
    _set_tour(db_session, u, None)
    assert _state_of(client, u.id)["state"] == "not_started"

    _set_tour(db_session, u, {"chapter": "record"})
    row = _state_of(client, u.id)
    assert row["state"] == "in_progress"
    assert row["chapter"] == {"id": "record", "title": "Reading a record"}

    _set_tour(db_session, u, {"chapter": "master", "paused_at": "2026-10-14T13:00:00Z"})
    row = _state_of(client, u.id)
    assert row["state"] == "paused" and row["chapter"] == {"id": "dashboard", "title": "The dashboard"}
    assert row["at"].startswith("2026-10-14T13:00:00")

    _set_tour(db_session, u, {"chapter": None, "paused_at": None, "finished_at": "2026-10-15T09:30:00Z"})
    row = _state_of(client, u.id)
    assert row["state"] == "finished" and row["chapter"] is None
    assert row["at"].startswith("2026-10-15T09:30:00")

    _set_tour(db_session, u, {"chapter": None, "finished_at": "2026-10-15T09:30:00Z", "skipped": True})
    assert _state_of(client, u.id)["state"] == "skipped"


@pytest.mark.parametrize("prefs,expected", [
    (None, ("not_started", None)),
    ({}, ("not_started", None)),
    ({"tour": "nonsense"}, ("not_started", None)),
    ({"tour": {}}, ("not_started", None)),
    # skipped wins over everything, finished included.
    ({"tour": {"skipped": True, "finished_at": "2026-10-01T00:00:00Z", "chapter": "search"}}, ("skipped", None)),
    # An old tour's finish counts, whatever its chapter: the person does not retake it.
    ({"tour": {"finished_at": "2026-09-20T00:00:00Z", "chapter": "team"}}, ("finished", None)),
    ({"tour": {"finished_at": "2026-09-20T00:00:00Z", "paused_at": "2026-09-19T00:00:00Z",
               "chapter": "search"}}, ("finished", None)),
    # Paused needs a chapter.
    ({"tour": {"paused_at": "2026-10-14T00:00:00Z", "chapter": "saved"}}, ("paused", "saved")),
    ({"tour": {"paused_at": "2026-10-14T00:00:00Z"}}, ("not_started", None)),
    # In progress: a chapter, no pause, no finish. Old ids use the table; no row is Getting around.
    ({"tour": {"chapter": "help"}}, ("in_progress", "help")),
    ({"tour": {"chapter": "team"}}, ("in_progress", "help")),
    ({"tour": {"chapter": "master"}}, ("in_progress", "dashboard")),
    ({"tour": {"chapter": "a-chapter-no-tour-had"}}, ("in_progress", "start")),
    # skipped must be true itself, not any truthy value.
    ({"tour": {"skipped": "yes", "chapter": "add"}}, ("in_progress", "add")),
])
def test_tour_state_first_match_wins(prefs, expected):
    got = tour_state(prefs)
    assert (got["state"], (got["chapter"] or {}).get("id")) == expected


def test_a_stored_time_that_is_not_a_time_is_no_date():
    got = tour_state({"tour": {"finished_at": "<b>yesterday</b>"}})
    assert got["state"] == "finished" and got["at"] is None
    assert tour_state({"tour": {"paused_at": 12, "chapter": "search"}})["at"] is None

