"""Revocation that a token refresh cannot undo.

A clinic sign-out-everywhere, MFA reset or password reset sets
`sessions_valid_from`. Comparing only the access token's `iat` with it is not
enough: a Supabase refresh mints a new access token with a new `iat` from the
same old session, so the refreshed token would sail past the cutoff. The API
also compares the time the session was signed into.

What Supabase puts in a clinic access token (GoTrue, internal/models/
sessions.go `CalculateAALAndAMR`): `sub`, `iat`, `exp`, `aal`, `session_id`
and `amr` -- a list of {method, timestamp}, one per way this *session* was
authenticated, each timestamp read from the session's stored claim. A refresh
keeps the session (same `session_id`) and its stored claims, so the earliest
`amr` timestamp is the moment the session was signed into, and a refresh
cannot move it. There is no `auth_time` claim. These tests mint tokens shaped
that way: a "refreshed" token keeps the old `amr` and `session_id` and carries
a new `iat`.

No test here calls Supabase: every admin call is replaced.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from app import auth
from app.models import User

from ._auth_providers import token_sign_in
from .conftest import auth_headers

SECRET = "fullcov-test-signing-secret-not-real-anywhere"
ISSUER = "https://your-project-ref.supabase.co/auth/v1"
OWNER = "owner@example.org"
SUBJECT = "auth-subject-staff"
SESSION = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def hs256_mode(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


def supabase_token(*, signed_in_at: datetime, issued_at: datetime, totp_at: datetime | None = None,
                   session_id: str = SESSION, subject: str = SUBJECT) -> str:
    amr = [{"method": "password", "timestamp": _ts(signed_in_at)}]
    if totp_at is not None:
        amr.insert(0, {"method": "totp", "timestamp": _ts(totp_at)})
    claims = {
        "sub": subject, "email": "staff@example.org", "aud": "authenticated", "iss": ISSUER,
        "iat": _ts(issued_at), "exp": _ts(issued_at + timedelta(hours=1)),
        "aal": "aal2" if totp_at is not None else "aal1", "amr": amr, "session_id": session_id,
        "role": "authenticated",
    }
    return jwt.encode(claims, SECRET, algorithm="HS256")


def present(db, token: str) -> User:
    return auth.get_current_user(
        SimpleNamespace(state=SimpleNamespace()), authorization=f"Bearer {token}",
        x_dev_user_email=None, x_dev_aal=None, db=db,
    )


def assert_refused(db, token: str) -> None:
    with pytest.raises(HTTPException) as exc:
        present(db, token)
    assert exc.value.status_code == 401


@pytest.fixture()
def staff(seeded, db_session):
    person = seeded["users"]["staff"]
    person.auth_subject = SUBJECT
    person.auth_email = "staff@example.org"
    db_session.commit()
    return person


def _revoke(db, person, at: datetime) -> None:
    person.sessions_valid_from = at
    db.commit()


# --- the API's own check ------------------------------------------------------


def test_a_token_from_before_the_revocation_is_refused(hs256_mode, db_session, staff):
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=10)
    _revoke(db_session, staff, now - timedelta(minutes=5))
    assert_refused(db_session, supabase_token(signed_in_at=old, issued_at=old))


def test_a_token_refreshed_from_a_session_older_than_the_revocation_is_refused(
        hs256_mode, db_session, staff):
    """Same session, new `iat` after the cutoff."""
    now = datetime.now(timezone.utc)
    _revoke(db_session, staff, now - timedelta(minutes=5))
    refreshed = supabase_token(signed_in_at=now - timedelta(minutes=40), issued_at=now)
    assert_refused(db_session, refreshed)


def test_a_refreshed_token_that_re_enrolled_a_factor_after_the_reset_is_refused(
        hs256_mode, db_session, staff):
    """After an MFA reset the old session can enrol a new factor and verify it:
    that adds a fresh `totp` entry, but the session's password entry still says
    when it was signed into."""
    now = datetime.now(timezone.utc)
    _revoke(db_session, staff, now - timedelta(minutes=5))
    refreshed = supabase_token(signed_in_at=now - timedelta(minutes=40), issued_at=now,
                               totp_at=now - timedelta(minutes=1))
    assert_refused(db_session, refreshed)


def test_a_fresh_sign_in_after_the_revocation_is_accepted(hs256_mode, db_session, staff):
    now = datetime.now(timezone.utc)
    _revoke(db_session, staff, now - timedelta(minutes=5))
    fresh = supabase_token(signed_in_at=now, issued_at=now,
                           session_id="99999999-8888-7777-6666-555555555555")
    assert present(db_session, fresh).id == staff.id


def test_a_sign_in_just_before_a_fast_clocked_revocation_still_works(hs256_mode, db_session, staff):
    """The leeway (REVOCATION_LEEWAY) applies to the sign-in time as it does to
    `iat`, so a revoking clock 30 s fast does not lock the account out."""
    now = datetime.now(timezone.utc)
    _revoke(db_session, staff, now + timedelta(seconds=30))
    assert present(db_session, supabase_token(signed_in_at=now, issued_at=now)).id == staff.id


def test_sign_out_everywhere_then_refresh_is_refused(client, db_session, staff, monkeypatch):
    resp = client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text

    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    db_session.expire_all()
    now = datetime.now(timezone.utc)
    assert_refused(db_session, supabase_token(signed_in_at=now - timedelta(minutes=30), issued_at=now))
    later = now
    assert present(db_session, supabase_token(signed_in_at=later, issued_at=later,
                                              session_id="new-session")).id == staff.id


def test_mfa_reset_then_refresh_is_refused(client, db_session, staff, monkeypatch):
    resp = client.post(f"/users/{staff.id}/mfa/reset", headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text

    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    db_session.expire_all()
    now = datetime.now(timezone.utc)
    assert_refused(db_session, supabase_token(signed_in_at=now - timedelta(minutes=30), issued_at=now))


# --- a malformed sign-in time is refused -----------------------------------------
#
# The sign-in time is read from the token's `amr` timestamps. A signed token
# whose timestamps are not plain numbers (a string, null, a value past the
# calendar's end, a list mixing types) must not make `token_signed_in_at`
# raise TypeError/OverflowError -- a 500. It is refused like a revoked session
# with a 401, never read as "no sign-in time", which would skip the revocation
# check on the sign-in time altogether.

MALFORMED_AMR = {
    "string": [{"method": "password", "timestamp": "1700000000"}],
    "null": [{"method": "password", "timestamp": None}],
    "too_large": [{"method": "password", "timestamp": 10 ** 20}],
    "too_small": [{"method": "password", "timestamp": -(10 ** 20)}],
    "boolean": [{"method": "password", "timestamp": True}],
    "mixed": [{"method": "totp", "timestamp": "soon"}, {"method": "password", "timestamp": 1700000000}],
    "nested": [{"method": "password", "timestamp": [1700000000]}],
}


def token_with_amr(amr, *, subject: str = SUBJECT, email: str = "staff@example.org") -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "sub": subject, "email": email, "aud": "authenticated", "iss": ISSUER,
        "iat": _ts(now), "exp": _ts(now + timedelta(hours=1)), "aal": "aal1", "amr": amr,
        "session_id": SESSION, "role": "authenticated",
    }
    return jwt.encode(claims, SECRET, algorithm="HS256")


@pytest.mark.parametrize("shape", sorted(MALFORMED_AMR))
def test_a_malformed_sign_in_time_is_refused_like_a_revoked_session(hs256_mode, db_session, staff, shape):
    with pytest.raises(HTTPException) as exc:
        present(db_session, token_with_amr(MALFORMED_AMR[shape]))
    assert exc.value.status_code == 401
    assert exc.value.detail == "This session was signed out. Please sign in again."


@pytest.mark.parametrize("shape", sorted(MALFORMED_AMR))
def test_a_malformed_sign_in_time_is_a_401_over_http(hs256_mode, client, db_session, staff, shape):
    token = token_with_amr(MALFORMED_AMR[shape])
    resp = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401, resp.text


def test_a_normal_token_is_still_accepted_over_http(hs256_mode, client, db_session, staff):
    now = datetime.now(timezone.utc)
    token = supabase_token(signed_in_at=now - timedelta(minutes=5), issued_at=now)
    resp = client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text


def test_the_sign_in_time_helpers_read_a_well_formed_token():
    claims = {"amr": [{"method": "totp", "timestamp": 1700000100},
                      {"method": "password", "timestamp": 1700000000}]}
    assert auth.token_signed_in_at(claims) == datetime.fromtimestamp(1700000000, timezone.utc)
    assert auth.token_totp_at(claims) == datetime.fromtimestamp(1700000100, timezone.utc)
    assert auth.token_signed_in_at({"amr": []}) is None
    assert auth.token_signed_in_at({}) is None
