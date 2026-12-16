"""Input checks: the Turnstile hostname and search wildcards.

* The forgot-password Turnstile token must have been solved on the app's own hostname.
* `%` and `_` typed into a directory search are plain characters, not LIKE wildcards.

Fictional offices, addresses and tokens only; no call leaves the process.
"""
from __future__ import annotations

import pytest

from app import auth_provider
from app import tag_search, turnstile
from app.models import Office
from app.routers import forgot_password as fp
from app.routers import users as users_module

from .conftest import auth_headers
from .test_forgot_password import _FakeAsyncClient


# --- the Turnstile hostname ---------------------------------------------------------------------------------------

@pytest.fixture()
def siteverify(monkeypatch):
    """A real (non-test) secret, so the check goes to the stubbed siteverify; FRONTEND_URL is the app's."""
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "not-a-test-secret")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.test")
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", _FakeAsyncClient)
    scheduled = []
    monkeypatch.setattr(fp, "process_request", lambda bind, identifier: scheduled.append(identifier))
    _FakeAsyncClient.raises, _FakeAsyncClient.posted = None, []
    return scheduled


def _ask(client):
    return client.post("/auth/forgot-password", json={"identifier": "staff", "captcha_token": "widget-token"})


def test_a_token_solved_on_another_hostname_is_refused(client, siteverify):
    _FakeAsyncClient.answer = {"success": True, "hostname": "lookalike.example"}
    resp = _ask(client)
    assert resp.status_code == 400 and resp.json() == {"detail": "captcha_failed"}
    assert siteverify == []


def test_a_token_solved_on_the_apps_hostname_proceeds(client, siteverify):
    _FakeAsyncClient.answer = {"success": True, "hostname": "app.example.test"}
    resp = _ask(client)
    assert resp.status_code == 202, resp.text
    assert siteverify == ["staff"]


def test_off_dev_mode_no_hostname_to_compare_is_refused(client, siteverify, monkeypatch):
    monkeypatch.setattr(users_module, "FRONTEND_URL", "")
    monkeypatch.setattr(auth_provider.current(), "is_development", False)
    _FakeAsyncClient.answer = {"success": True, "hostname": "anything.example"}
    resp = _ask(client)
    assert resp.status_code == 503 and resp.json() == {"detail": "reset_unavailable"}
    assert siteverify == []


# --- LIKE wildcards in search are plain text ----------------------------------------------------------------------

def test_the_literal_pattern_escapes_both_wildcards_and_the_escape():
    assert tag_search.like_literal_contains("50%_a\\b") == "%50\\%\\_a\\\\b%"


@pytest.fixture()
def odd_names(db_session, seeded):
    org = seeded["org"]
    db_session.add_all([
        Office(org_id=org.id, provider_name="Half_Price Clinic", specialty="Dental", notes="walk-ins"),
        Office(org_id=org.id, provider_name="Fifty Percent Dental", specialty="Dental", notes="50% off Fridays"),
    ])
    db_session.commit()


@pytest.mark.parametrize("term, field, expected", [
    ("_", "provider_name", ["Half_Price Clinic"]),
    ("%", "provider_name", []),
    ("%", "notes", ["Fifty Percent Dental"]),
    ("_", "notes", []),
])
def test_a_wildcard_typed_into_a_search_matches_only_itself(client, odd_names, term, field, expected):
    resp = client.get("/offices", params={"name": term, "search_field": field, "include_closed": "true"},
                      headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200, resp.text
    assert sorted(o["provider_name"] for o in resp.json()) == expected


def test_the_person_search_takes_a_wildcard_as_text(db_session, seeded):
    from app import directory_search

    clause = directory_search.person_predicate(seeded["org"].id, "%")
    sql = str(clause.compile(compile_kwargs={"literal_binds": True}))
    assert "ESCAPE" in sql.upper()
