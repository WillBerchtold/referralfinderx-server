"""A Master's password reset ends the account's existing sessions.

`POST /users/{id}/reset-password` issues a new credential and moves
`sessions_valid_from`, so the bearer already in a thief's browser -- and any
token refreshed from it -- stops working. Token shapes and the refresh model:
see tests/test_session_revocation_survives_refresh.py. No test here calls Supabase.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from ._auth_providers import token_sign_in
from ._auth_providers import dev_sign_in_supabase_accounts
import httpx
from app import auth
from app.models import UsageEvent, User
from app.routers import users as users_module

from .conftest import auth_headers
from .test_session_revocation_survives_refresh import (  # noqa: F401 -- `staff` is a fixture
    ISSUER, OWNER, SECRET, assert_refused, present, staff, supabase_token,
)



def _fake_response(status_code, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = text
    return resp


@pytest.fixture()
def real_admin_mode(monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.org")


def _cutoff(db, person) -> datetime | None:
    db.expire_all()
    value = db.get(User, person.id).sessions_valid_from
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _assert_reset_ended_old_sessions(db, person, before: datetime, monkeypatch) -> None:
    cutoff = _cutoff(db, person)
    assert cutoff is not None, "the reset left the account's sessions alive"
    assert cutoff >= before - timedelta(seconds=1)
    assert db.query(UsageEvent).filter(UsageEvent.event_type == "user.password_reset").count() == 1
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    now = datetime.now(timezone.utc)
    # The bearer already in the attacker's browser, and one refreshed from it.
    assert_refused(db, supabase_token(signed_in_at=before - timedelta(minutes=20),
                                      issued_at=before - timedelta(minutes=20)))
    assert_refused(db, supabase_token(signed_in_at=before - timedelta(minutes=20), issued_at=now))
    # The person signing in with the new credential gets in.
    assert present(db, supabase_token(signed_in_at=now, issued_at=now, session_id="after-reset")).id == person.id


def test_temporary_password_reset_ends_existing_sessions(
        client, db_session, staff, real_admin_mode, monkeypatch):
    before = datetime.now(timezone.utc)
    with patch.object(httpx, "put", return_value=_fake_response(200)):
        resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    _assert_reset_ended_old_sessions(db_session, staff, before, monkeypatch)


def test_setup_link_reset_ends_existing_sessions(client, db_session, staff, real_admin_mode, monkeypatch):
    before = datetime.now(timezone.utc)
    link = _fake_response(200, {"action_link": "https://your-project-ref.supabase.co/verify?token=x",
                                "hashed_token": "pkce_hash_x"})
    with patch.object(httpx, "post", return_value=link):
        resp = client.post(f"/users/{staff.id}/reset-password", json={"provisioning": "link"},
                           headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    _assert_reset_ended_old_sessions(db_session, staff, before, monkeypatch)


def test_emailed_link_reset_ends_existing_sessions(client, db_session, staff, real_admin_mode, monkeypatch):
    before = datetime.now(timezone.utc)
    link = _fake_response(200, {"action_link": "https://your-project-ref.supabase.co/verify?token=x",
                                "hashed_token": "pkce_hash_x"})
    monkeypatch.setattr(users_module.emailer, "send_setup_email", lambda *a, **k: True)
    with patch.object(httpx, "post", return_value=link):
        resp = client.post(f"/users/{staff.id}/reset-password", json={"provisioning": "email"},
                           headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    _assert_reset_ended_old_sessions(db_session, staff, before, monkeypatch)


def test_dev_mode_reset_ends_existing_sessions_too(client, db_session, staff, monkeypatch):
    before = datetime.now(timezone.utc)
    resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    _assert_reset_ended_old_sessions(db_session, staff, before, monkeypatch)


def test_a_reset_that_failed_at_supabase_leaves_the_sessions_alone(
        client, db_session, staff, real_admin_mode):
    """Nothing was issued, so nothing is recorded and nobody is signed out --
    the same rule the audit row already follows."""
    with patch.object(httpx, "put", return_value=_fake_response(500, text="boom")):
        resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 502
    assert _cutoff(db_session, staff) is None


# --- no self-reset ----------------------------------------------------------------
#
# Because a reset now ends every session of the account, a Master resetting
# their OWN password would be signed out on the spot: the app's 401 handling
# takes them to the sign-in page and the screen holding the new temporary
# password goes with it -- a clinic's only Master could be locked out. The
# server refuses a self-reset, as it already refuses a self-disable.


@pytest.fixture()
def owner(seeded, db_session):
    person = seeded["users"]["owner"]
    person.auth_subject = "auth-subject-owner"
    db_session.commit()
    return person


@pytest.mark.parametrize("provisioning", ["password", "link", "email"])
def test_a_master_cannot_reset_their_own_password(client, db_session, owner, provisioning):
    resp = client.post(f"/users/{owner.id}/reset-password", json={"provisioning": provisioning},
                       headers=auth_headers(OWNER))
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "Forgot password" in detail and "another Master" in detail
    # Nothing changed: no session ended, no audit row.
    assert _cutoff(db_session, owner) is None
    assert db_session.query(UsageEvent).filter(UsageEvent.event_type == "user.password_reset").count() == 0


def test_the_self_reset_refusal_issues_no_credential_at_supabase(
        client, db_session, owner, real_admin_mode):
    with patch.object(httpx, "put", return_value=_fake_response(200)) as put, \
            patch.object(httpx, "post", return_value=_fake_response(200)) as post:
        resp = client.post(f"/users/{owner.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 400, resp.text
    put.assert_not_called()
    post.assert_not_called()
    assert _cutoff(db_session, owner) is None


def test_a_master_resetting_someone_else_still_ends_their_sessions(
        client, db_session, owner, staff, monkeypatch):
    before = datetime.now(timezone.utc)
    resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    assert resp.json()["temporary_password"]
    _assert_reset_ended_old_sessions(db_session, staff, before, monkeypatch)
    assert _cutoff(db_session, owner) is None
