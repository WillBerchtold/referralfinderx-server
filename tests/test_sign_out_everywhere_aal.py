"""A password alone cannot sign the real person out everywhere.

With the second factor enforced, a token from a password sign-in without the code (aal1) must not reach
`POST /me/sign-out-everywhere`. Otherwise someone holding only the password could end every session the real
person finished with their code, again and again (app/user_sessions.py: "a password alone can never sign the
real person out"; /me/password-changed has the same rule for the same reason).

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

from app import auth
from app.models import User

from .test_one_session_per_device_kind import (  # noqa: F401  -- fixtures
    S_A,
    S_B,
    WINDOWS_CHROME,
    _rows,
    _token,
    hs256,
    staff,
)

ROUTE = "/me/sign-out-everywhere"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "User-Agent": WINDOWS_CHROME}


def test_a_password_alone_cannot_sign_out_everywhere(client, db_session, staff, hs256, monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    real = _token(S_A, minutes_ago=30)
    assert client.get("/me", headers=_headers(real)).status_code == 200
    db_session.expire_all()
    before = db_session.get(User, staff.id).sessions_valid_from

    password_only = _token(S_B, minutes_ago=1, mfa=False)
    resp = client.post(ROUTE, headers=_headers(password_only))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "mfa_required"

    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_valid_from == before
    assert [r.ended_at for r in _rows(db_session, staff.id)] == [None]
    assert client.get("/me", headers=_headers(real)).status_code == 200


def test_a_full_sign_in_still_signs_out_everywhere(client, db_session, staff, hs256, monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    real = _token(S_A, minutes_ago=30)
    assert client.get("/me", headers=_headers(real)).status_code == 200
    assert client.post(ROUTE, headers=_headers(real)).status_code == 204
    assert client.get("/me", headers=_headers(real)).status_code == 401
