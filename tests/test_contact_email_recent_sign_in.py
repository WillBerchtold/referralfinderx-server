"""Changing the contact email needs a recent sign-in.

Recovery links (forgot-password, a Master's reset, break-glass) are mailed to the contact email, so `PATCH /me` may
move it only when the session's password sign-in was within `auth.RECENT_SIGN_IN` (10 minutes). An older session
gets 403 and nothing is written; the person signs in again first. Keeping the same address, clearing it, and every
other field are unchanged.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

from app import auth
from app.models import User

from .test_one_session_per_device_kind import S_A, WINDOWS_CHROME, _token, hs256, staff  # noqa: F401  -- fixtures

NEW = "new-contact@example.org"


def _patch(client, token, body):
    return client.patch("/me", json=body, headers={"Authorization": f"Bearer {token}", "User-Agent": WINDOWS_CHROME})


def _email(db, person):
    db.expire_all()
    return db.get(User, person.id).email


def test_an_old_session_cannot_move_the_contact_email(client, db_session, staff, hs256):
    before = _email(db_session, staff)
    resp = _patch(client, _token(S_A, minutes_ago=60), {"email": NEW})
    assert resp.status_code == 403, resp.text
    assert "sign in again" in resp.json()["detail"].lower()
    assert _email(db_session, staff) == before


def test_a_fresh_sign_in_can_move_it(client, db_session, staff, hs256):
    resp = _patch(client, _token(S_A, minutes_ago=2), {"email": NEW})
    assert resp.status_code == 200, resp.text
    assert _email(db_session, staff) == NEW


def test_the_limit_is_ten_minutes():
    assert auth.RECENT_SIGN_IN.total_seconds() == 600


def test_an_old_session_can_still_resend_the_same_email_and_edit_other_fields(client, db_session, staff, hs256):
    old = _token(S_A, minutes_ago=60)
    same = _email(db_session, staff)
    assert _patch(client, old, {"email": same, "display_name": "Rosa Example"}).status_code == 200
    assert _patch(client, old, {"tutorial_dismissed": True}).status_code == 200
    assert _email(db_session, staff) == same


def test_an_old_session_can_clear_it(client, db_session, staff, hs256):
    assert _patch(client, _token(S_A, minutes_ago=60), {"email": None}).status_code == 200
    assert _email(db_session, staff) is None
