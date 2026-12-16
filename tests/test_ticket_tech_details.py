"""Technical details on a ticket.

A new ticket carries a short technical details note read in the browser (browser, OS, screen and window size, pixel
ratio, appearance and navigation settings, page path, app version). The server keeps only the allowlisted keys with
their types, caps and ranges and drops everything else; a bad value never refuses the ticket. The note is returned to
the sender and the clinic's Masters; replies never touch it.

Every name and value here is synthetic."""
from __future__ import annotations

import pytest


from app import ticket_tech
from app.models import SupportTicket

from ._teams_helpers import clinic, headers

GOOD = {
    "browser": "Chrome 156", "os": "Windows", "screen_w": 1280, "screen_h": 1024, "window_w": 1263,
    "window_h": 881, "pixel_ratio": 1.25, "appearance": "dark", "navigation": "side",
    "page": "/catalog", "app_version": "1.4.27 (index-AbC12_x9.js)",
}


@pytest.fixture(autouse=True)
def _real_savepoints(sqlite_real_savepoints):
    """The ticket insert runs inside a savepoint: SQLite must begin before it."""


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


def _file(client, who, tech=GOOD, category="data_problem"):
    body = {"category": category, "subject": "SYNTHETIC tech subject", "body": "SYNTHETIC tech body"}
    if tech is not ...:
        body["tech_details"] = tech
    resp = client.post("/tickets", json=body, headers=headers(who))
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- the allowlist ---------------------------------------------------------------------------------------------


def test_good_note_is_kept_whole():
    assert ticket_tech.clean(dict(GOOD)) == GOOD


def test_unknown_keys_are_dropped():
    out = ticket_tech.clean({**GOOD, "cookie": "x", "email": "a@b.c", "nested": {"browser": "x"}})
    assert set(out) == set(GOOD)


@pytest.mark.parametrize("key,value", [
    ("browser", 156), ("browser", "x" * 41), ("browser", "<script>"), ("browser", ""), ("os", ["Windows"]),
    ("os", "Win­dows"), ("app_version", "1" * 65), ("screen_w", 0), ("screen_w", 20_001), ("screen_h", "1024"),
    ("window_w", True), ("window_h", 12.5), ("window_h", float("nan")), ("pixel_ratio", 0.05), ("pixel_ratio", 11),
    ("pixel_ratio", "1.25"), ("pixel_ratio", float("inf")), ("appearance", "Dark"), ("appearance", "blue"),
    ("navigation", "left"), ("page", "catalog"), ("page", "/" + "a" * 120), ("page", "/a b"),
    ("page", "/x<y"), ("page", None),
])
def test_a_bad_value_drops_only_its_key(key, value):
    out = ticket_tech.clean({**GOOD, key: value})
    assert key not in out
    assert {k: v for k, v in out.items()} == {k: v for k, v in GOOD.items() if k != key}


def test_page_loses_its_query_and_fragment():
    assert ticket_tech.clean({"page": "/offices/abc-1?q=Jane%20Doe#top"}) == {"page": "/offices/abc-1"}


def test_ratio_is_two_decimals_and_whole_floats_are_integers():
    assert ticket_tech.clean({"pixel_ratio": 1.3333333, "screen_w": 1280.0}) == {"pixel_ratio": 1.33,
                                                                                    "screen_w": 1280}


@pytest.mark.parametrize("raw", [None, "Chrome", [GOOD], 5, {}, {"cookie": "x"}, {f"k{i}": 1 for i in range(31)}])
def test_nothing_usable_is_none(raw):
    assert ticket_tech.clean(raw) is None


# --- stored and returned to the sender -------------------------------------------------------------------------


def test_new_ticket_stores_the_cleaned_note_and_returns_it_to_the_sender(client, db_session, c):
    out = _file(client, c["rosa"], {**GOOD, "extra": "dropped", "page": "/catalog?tab=insurance"})
    assert out["tech_details"] == GOOD
    db_session.expire_all()
    assert db_session.get(SupportTicket, out["id"]).tech_details == GOOD
    again = client.get(f"/tickets/{out['id']}", headers=headers(c["rosa"]))
    assert again.status_code == 200 and again.json()["tech_details"] == GOOD


def test_a_bad_note_never_refuses_the_ticket(client, db_session, c):
    out = _file(client, c["rosa"], "not an object")
    assert out["tech_details"] is None


# --- who sees it -------------------------------------------------------------------------------------------------


def test_a_master_sees_it_and_a_non_master_worker_does_not(client, db_session, c):
    out = _file(client, c["rosa"])
    master = client.get(f"/tickets/{out['id']}", headers=headers(c["maureen"]))
    assert master.status_code == 200 and master.json()["tech_details"] == GOOD
    worker = client.get(f"/tickets/{out['id']}", headers=headers(c["dev"]))
    assert worker.status_code == 200, worker.text
    assert worker.json()["tech_details"] is None


# --- the insurer request and the prior-auth body ---------------------------------------------------------------------


def test_insurer_request_stores_it(client, db_session, c):
    resp = client.post("/requests/addition", headers=headers(c["priya"]),
                       json={"kind": "insurer", "text": "SYNTHETIC Qqinsurer Plan", "tech_details": GOOD})
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    assert db_session.get(SupportTicket, resp.json()["ticket_id"]).tech_details == GOOD


# --- replies never touch it ------------------------------------------------------------------------------------


def test_a_reply_with_a_note_leaves_the_ticket_note_alone(client, db_session, c):
    out = _file(client, c["rosa"])
    resp = client.post(f"/tickets/{out['id']}/messages", headers=headers(c["rosa"]),
                       json={"body": "SYNTHETIC reply", "tech_details": {**GOOD, "browser": "Firefox 140"}})
    assert resp.status_code == 201, resp.text
    assert resp.json()["tech_details"] == GOOD
    db_session.expire_all()
    assert db_session.get(SupportTicket, out["id"]).tech_details == GOOD


# --- no note, no change ----------------------------------------------------------------------------------------


def test_a_ticket_with_no_note_answers_null(client, db_session, c):
    out = _file(client, c["rosa"], ...)
    assert out["tech_details"] is None
    db_session.expire_all()
    assert db_session.get(SupportTicket, out["id"]).tech_details is None


def test_the_model_carries_one_nullable_json_column():
    from app.db import Base

    col = Base.metadata.tables["support_tickets"].c.tech_details
    assert col.nullable is True


