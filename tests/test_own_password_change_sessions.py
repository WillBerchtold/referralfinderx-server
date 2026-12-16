"""Session revocation on a person's own password change.

A person sets their own password directly with the sign-in service, so the web app
tells the API afterwards with `POST /me/password-changed` (no body, any signed-in
account that has cleared the second factor). The change sets `sessions_valid_from`;
other sessions are refused at once;
the calling session survives; and the caller's other sessions are also ended at the
sign-in service with the caller's own token (best effort, never fails the request).
An audit row `user.password_changed` is written.

The sign-in-service call is `POST {SUPABASE_URL}/auth/v1/logout?scope=others` with the
caller's own bearer token (as auth-js 2.112.4 makes it).

The three revocations a Master makes for another person stay on the API cut-off: no
admin call ends another person's sessions at the sign-in service.

Fictional tokens and accounts only; no call leaves the process.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from ._auth_providers import token_sign_in
from ._auth_providers import sign_in_service
from app import auth
from app.models import UsageEvent, User

from .conftest import auth_headers
from .test_session_revocation_survives_refresh import (
    ISSUER, SECRET, SUBJECT, assert_refused, present, supabase_token,
)

ROUTE = "/me/password-changed"
EVENT = "user.password_changed"
SERVICE_URL = "https://project.example.test"
CALLING = "aaaaaaaa-0000-0000-0000-000000000001"
OTHER_OLD = "bbbbbbbb-0000-0000-0000-000000000002"
OTHER_NEW = "cccccccc-0000-0000-0000-000000000003"

@pytest.fixture()
def hs256(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


@pytest.fixture()
def staff(seeded, db_session):
    person = seeded["users"]["staff"]
    person.auth_subject = SUBJECT
    person.auth_email = "staff@example.org"
    db_session.commit()
    return person


def _token(minutes_ago_signed_in: int, session_id: str, *, issued_minutes_ago: int = 1) -> str:
    now = datetime.now(timezone.utc)
    return supabase_token(
        signed_in_at=now - timedelta(minutes=minutes_ago_signed_in),
        issued_at=now - timedelta(minutes=issued_minutes_ago),
        totp_at=now - timedelta(minutes=minutes_ago_signed_in), session_id=session_id)


def _refreshed(minutes_ago_signed_in: int, session_id: str) -> str:
    """Same session, new `iat`, as the sign-in service's refresh makes."""
    now = datetime.now(timezone.utc)
    return supabase_token(
        signed_in_at=now - timedelta(minutes=minutes_ago_signed_in), issued_at=now,
        totp_at=now - timedelta(minutes=minutes_ago_signed_in), session_id=session_id)


def _call(client, token: str):
    return client.post(ROUTE, headers={"Authorization": f"Bearer {token}"})


def _cutoff(db, person):
    db.expire_all()
    value = db.get(User, person.id).sessions_valid_from
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- the route exists and is guarded ----------------------------------------------


def test_the_route_needs_a_signed_in_account(client, seeded, hs256):
    resp = client.post(ROUTE)
    assert resp.status_code in (401, 403), resp.status_code


def test_the_route_is_mounted_behind_the_signed_in_dependency():
    from app.main import app  # noqa: PLC0415

    def calls(dependant):
        for sub in dependant.dependencies:
            yield sub.call
            yield from calls(sub)

    found = [r for r in app.routes if getattr(r, "path", None) == ROUTE and "POST" in r.methods]
    assert len(found) == 1, "POST /me/password-changed is not mounted"
    names = {getattr(c, "__name__", "") for c in calls(found[0].dependant)}
    assert names & {"get_current_user", "require_role", "require_verified_user"}, names


# --- the API cut-off ----------------------------------------------------------------


def test_the_change_sets_the_cutoff_and_answers_plainly(client, db_session, staff, hs256):
    before = datetime.now(timezone.utc)
    resp = _call(client, _token(20, CALLING))
    assert resp.status_code in (200, 204), resp.text
    cutoff = _cutoff(db_session, staff)
    assert cutoff is not None and cutoff >= before - timedelta(seconds=1)


def test_other_sessions_older_and_newer_are_refused_at_once(client, db_session, staff, hs256):
    assert _call(client, _token(20, CALLING)).status_code in (200, 204)
    db_session.expire_all()
    # an older session, and a refresh of it, however new its `iat`
    assert_refused(db_session, _token(40, OTHER_OLD))
    assert_refused(db_session, _refreshed(40, OTHER_OLD))
    # a session signed in after the calling one but before the change is also "other"
    assert_refused(db_session, _token(5, OTHER_NEW))
    assert_refused(db_session, _refreshed(5, OTHER_NEW))


def test_the_calling_session_survives_and_so_does_its_refresh(client, db_session, staff, hs256):
    assert _call(client, _token(20, CALLING)).status_code in (200, 204)
    db_session.expire_all()
    assert present(db_session, _token(20, CALLING)).id == staff.id
    assert present(db_session, _refreshed(20, CALLING)).id == staff.id
    # and it can keep working through the API after the change
    again = client.get("/me", headers={"Authorization": f"Bearer {_refreshed(20, CALLING)}"})
    assert again.status_code == 200, again.text


def test_a_fresh_sign_in_after_the_change_is_accepted(client, db_session, staff, hs256):
    assert _call(client, _token(20, CALLING)).status_code in (200, 204)
    db_session.expire_all()
    now = datetime.now(timezone.utc)
    fresh = supabase_token(signed_in_at=now, issued_at=now, totp_at=now,
                           session_id="dddddddd-0000-0000-0000-000000000004")
    assert present(db_session, fresh).id == staff.id


def test_a_revoked_caller_cannot_use_the_route_to_revive_itself(client, db_session, staff, hs256):
    """A session already signed out stays refused: the route must not exempt it."""
    staff.sessions_valid_from = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()
    resp = _call(client, _token(40, OTHER_OLD))
    assert resp.status_code == 401, resp.text
    assert_refused(db_session, _refreshed(40, OTHER_OLD))


def test_only_the_callers_own_account_is_touched(client, db_session, staff, seeded, hs256):
    bystander = seeded["users"]["steward"]
    assert _call(client, _token(20, CALLING)).status_code in (200, 204)
    assert _cutoff(db_session, bystander) is None
    assert _cutoff(db_session, seeded["users"]["owner"]) is None


def test_the_change_writes_one_audit_row_with_no_credential(client, db_session, staff, hs256):
    assert _call(client, _token(20, CALLING)).status_code in (200, 204)
    db_session.expire_all()
    rows = db_session.query(UsageEvent).filter(UsageEvent.event_type == EVENT).all()
    assert len(rows) == 1
    assert rows[0].user_id == staff.id
    flat = repr(rows[0].details).lower()
    assert "token" not in flat and "bearer" not in flat and "eyj" not in flat


def test_a_body_sent_with_the_call_is_never_stored(client, db_session, staff, hs256):
    resp = client.post(ROUTE, headers={"Authorization": f"Bearer {_token(20, CALLING)}"},
                       json={"password": "Fictional-Passw0rd!-never-stored"})
    assert resp.status_code in (200, 204, 422), resp.text
    db_session.expire_all()
    for row in db_session.query(UsageEvent).all():
        assert "Fictional-Passw0rd" not in repr(row.details)


# --- guards: the three other-user revocations stay on the API cut-off ----------------


def _no_service_logout(mock_post) -> bool:
    return not any("/logout" in str(c.args[0] if c.args else c.kwargs.get("url", ""))
                   for c in mock_post.call_args_list)


def test_a_masters_sign_out_everywhere_makes_no_sign_in_service_call(client, db_session, staff, seeded):
    with patch.object(httpx, "post") as post:
        resp = client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text
    assert _cutoff(db_session, staff) is not None
    assert _no_service_logout(post)


def test_a_masters_reset_of_another_person_sets_the_cutoff_without_a_logout_call(
        client, db_session, staff, seeded):
    with patch.object(httpx, "post") as post:
        resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text
    assert _cutoff(db_session, staff) is not None
    assert _no_service_logout(post)


def test_a_masters_two_step_reset_sets_the_cutoff_without_a_logout_call(
        client, db_session, staff, seeded):
    """The third revocation for another person, the two-step (MFA) reset
    (`app/routers/users.py` reset_user_mfa), stays on the API cut-off with no
    sign-in-service logout call."""
    with patch.object(httpx, "post") as post:
        resp = client.post(f"/users/{staff.id}/mfa/reset", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text
    assert _cutoff(db_session, staff) is not None
    assert _no_service_logout(post)


# --- the sign-in service part ------------------------------------------------------------


@pytest.fixture()
def service_on(monkeypatch):
    sign_in_service(monkeypatch, SERVICE_URL)


def test_the_callers_other_sessions_are_also_ended_at_the_sign_in_service(
        client, db_session, staff, hs256, service_on):
    token = _token(20, CALLING)
    with patch.object(httpx, "post") as post:
        resp = _call(client, token)
    assert resp.status_code in (200, 204), resp.text
    calls = [c for c in post.call_args_list if "/logout" in str(c.args[0] if c.args else c.kwargs.get("url"))]
    assert len(calls) == 1, post.call_args_list
    url = str(calls[0].args[0] if calls[0].args else calls[0].kwargs["url"])
    assert url == f"{SERVICE_URL}/auth/v1/logout?scope=others"  # keeps the calling session
    assert calls[0].kwargs["headers"]["Authorization"] == f"Bearer {token}"  # the caller's own token


@pytest.mark.parametrize("failure", ["raises", "refused"])
def test_a_failed_service_call_never_fails_the_request_or_the_cutoff(
        client, db_session, staff, hs256, service_on, failure):
    if failure == "raises":
        patcher = patch.object(httpx, "post", side_effect=httpx.ConnectError("down"))
    else:
        patcher = patch.object(httpx, "post", return_value=httpx.Response(500, text="boom"))
    with patcher:
        resp = _call(client, _token(20, CALLING))
    assert resp.status_code in (200, 204), resp.text
    assert _cutoff(db_session, staff) is not None


def test_the_service_token_is_never_logged(client, db_session, staff, hs256, service_on, caplog):
    token = _token(20, CALLING)
    with patch.object(httpx, "post"), caplog.at_level("DEBUG"):
        _call(client, token)
    assert token not in caplog.text
