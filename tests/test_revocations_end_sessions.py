"""A Master's or the admin command's sign-out ends the person's recorded sessions too.

Each of these moves the account's cut-off (`sessions_valid_from`) to now: the Master's "sign out everywhere",
"reset two-step" and "reset password", and the admin command's reset-password and reset-mfa. The cut-off
spares a token issued in its last 60 seconds (clock-skew leeway), so on its own a session that signed in just before
could carry on. Each also ends every live `user_sessions` row of the account (`signed_out`), as
POST /me/sign-out-everywhere does, so that session ends too.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

import pytest

from app import auth_provider
from app.admin import recovery
from app.auth_provider import AuthProvider
from app.routers import users as users_router

from .test_one_session_per_device_kind import (  # noqa: F401  -- fixtures
    S_A,
    WINDOWS_CHROME,
    _refused,
    _rows,
    _token,
    hs256,
    staff,
)

MASTER_SUBJECT = "auth-subject-master"


@pytest.fixture()
def master(seeded, db_session):
    person = seeded["users"]["owner"]
    person.auth_subject = MASTER_SUBJECT
    db_session.commit()
    return person


def _master_headers() -> dict:
    return {"Authorization": f"Bearer {_token('dddddddd-0000-0000-0000-00000000000d', subject=MASTER_SUBJECT)}",
            "User-Agent": WINDOWS_CHROME}


def _fresh_live_session(client, db):
    """A session that signed in within the cut-off's leeway, recorded by its first request."""
    fresh = _token(S_A, minutes_ago=0, issued_minutes_ago=0)
    resp = client.get("/me", headers={"Authorization": f"Bearer {fresh}", "User-Agent": WINDOWS_CHROME})
    assert resp.status_code == 200, resp.text
    return fresh


def _assert_ended(db, person, fresh):
    rows = _rows(db, person.id)
    assert rows and all(r.ended_at is not None and r.end_reason == "signed_out" for r in rows)
    assert _refused(db, fresh)["code"] == "signed_out"


@pytest.mark.parametrize("path, body", [
    ("sign-out-everywhere", None),
    ("mfa/reset", None),
    ("reset-password", {"provisioning": "password"}),
])
def test_a_master_sign_out_ends_a_session_inside_the_leeway(client, db_session, staff, master, hs256, monkeypatch,
                                                            path, body):
    monkeypatch.setattr(auth_provider.current(), "reset_factors", lambda subject: 0)
    fresh = _fresh_live_session(client, db_session)
    resp = client.post(f"/users/{staff.id}/{path}", json=body, headers=_master_headers())
    assert resp.status_code == 200, resp.text
    _assert_ended(db_session, staff, fresh)


class _QuietProvider(AuthProvider):
    name = "a stub sign-in service"

    def send_recovery(self, email, *, redirect_to=None):
        return None

    def recovery_link(self, email, *, redirect_to=None):
        return "https://signin.example.test/r"

    def clear_factors(self, subject):
        return 0


@pytest.mark.parametrize("action", ["reset-password", "reset-mfa"])
def test_an_admin_command_reset_ends_a_session_inside_the_leeway(client, db_session, staff, hs256, action):
    fresh = _fresh_live_session(client, db_session)
    req = recovery.Request(org=staff.org.slug, username=staff.username, action=action, reason="locked out",
                           actor="Pat Example", apply=True, show_link_once=True)
    recovery.apply(db_session, req, staff.org, staff, _QuietProvider(), show_link=lambda link: None)
    _assert_ended(db_session, staff, fresh)


def test_another_persons_sessions_are_not_ended(client, db_session, staff, master, seeded, hs256):
    fresh = _fresh_live_session(client, db_session)
    other = seeded["users"]["steward"]
    assert client.post(f"/users/{other.id}/sign-out-everywhere", headers=_master_headers()).status_code == 200
    assert all(r.ended_at is None for r in _rows(db_session, staff.id))
    assert client.get("/me", headers={"Authorization": f"Bearer {fresh}",
                                      "User-Agent": WINDOWS_CHROME}).status_code == 200
