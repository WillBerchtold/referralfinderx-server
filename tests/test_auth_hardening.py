"""
Covers the token-verification path, which the rest of the suite never reaches.

Every other test authenticates through AUTH_DEV_MODE's X-Dev-User-Email header
(see conftest), so `_verify_supabase_jwt` and the account-lookup logic that
follows it are reached only here -- the one part of the system where a mistake
is an authentication bypass rather than a bug. These tests drive it directly by
pointing the module at a known shared secret and minting tokens with it.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from app import auth
from app.models import Organization, Role, User

from ._auth_providers import token_sign_in

SECRET = "test-signing-secret-not-used-anywhere-real"
ISSUER = "https://your-project-ref.supabase.co/auth/v1"


@pytest.fixture()
def hs256_mode(monkeypatch):
    """Point the auth module at a shared secret we control.

    _jwks_client is forced to None so verification takes the HS256 branch;
    otherwise it would try to fetch a real project's public keys.
    """
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


def make_token(**overrides) -> str:
    claims = {
        "sub": "auth-subject-1",
        "email": "someone@example.org",
        "aud": "authenticated",
        "iss": ISSUER,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    # A Supabase user token always carries `session_id` and `amr` (the password sign-in time, here just now);
    # the server refuses a clinic token without them.
    claims["session_id"] = "hardening-session-1"
    for key, value in overrides.items():
        if value is _OMIT:
            claims.pop(key, None)
        else:
            claims[key] = value
    claims.setdefault("amr", [{"method": "password", "timestamp": int(datetime.now(timezone.utc).timestamp())}])
    return jwt.encode(claims, SECRET, algorithm="HS256")


class _Omit:
    pass


_OMIT = _Omit()


class _Request:
    """Enough of a Request for get_current_user, which only writes the assurance
    level onto `state` for require_verified_user to read back."""
    def __init__(self):
        self.state = SimpleNamespace()


def call(db, token: str, request=None) -> User:
    return auth.get_current_user(
        request or _Request(), authorization=f"Bearer {token}",
        x_dev_user_email=None, x_dev_aal=None, db=db,
    )


@pytest.fixture()
def org_with_user(db_session):
    org = Organization(name="Example Demo Org 2", slug="abc")
    db_session.add(org)
    db_session.flush()
    user = User(org_id=org.id, username="claimed", email="claimed@example.org",
                auth_email="claimed@example.org", auth_subject="auth-subject-1",
                role=Role.steward)
    db_session.add(user)
    db_session.commit()
    return org, user


# --- token verification ----------------------------------------------------

def test_valid_token_resolves_the_account(hs256_mode, db_session, org_with_user):
    _, user = org_with_user
    assert call(db_session, make_token()).id == user.id


def test_token_from_another_issuer_is_refused(hs256_mode, db_session, org_with_user):
    """A token correctly signed for a different Supabase project is still not ours."""
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(iss="https://someone-else.example.test/auth/v1"))
    assert exc.value.status_code == 401


def test_token_without_an_expiry_is_refused(hs256_mode, db_session, org_with_user):
    """`exp` used to be checked only if present, so a token issued without one
    was valid forever."""
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(exp=_OMIT))
    assert exc.value.status_code == 401


def test_expired_token_is_refused(hs256_mode, db_session, org_with_user):
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(exp=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert exc.value.status_code == 401


def test_token_without_a_subject_is_a_401_not_a_500(hs256_mode, db_session, org_with_user):
    """This used to raise KeyError on claims["sub"] and surface as a server error."""
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(sub=_OMIT))
    assert exc.value.status_code == 401


def test_token_for_the_wrong_audience_is_refused(hs256_mode, db_session, org_with_user):
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(aud="anon"))
    assert exc.value.status_code == 401


def test_token_signed_with_the_wrong_key_is_refused(hs256_mode, db_session, org_with_user):
    forged = jwt.encode(
        {"sub": "auth-subject-1", "aud": "authenticated", "iss": ISSUER,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        "not-the-real-secret",
        algorithm="HS256",
    )
    with pytest.raises(HTTPException) as exc:
        call(db_session, forged)
    assert exc.value.status_code == 401


def test_unsigned_token_is_refused(hs256_mode, db_session, org_with_user):
    """alg=none must not be accepted -- the algorithm list is explicit."""
    unsigned = jwt.encode(
        {"sub": "auth-subject-1", "aud": "authenticated", "iss": ISSUER,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        key="",
        algorithm="none",
    )
    with pytest.raises(HTTPException) as exc:
        call(db_session, unsigned)
    assert exc.value.status_code == 401


# --- what a refusal tells the caller ---------------------------------------

def test_refusal_detail_is_the_same_for_every_reason(hs256_mode, db_session, org_with_user):
    """One string, whatever failed.

    The detail used to interpolate PyJWT's exception, which names the check that
    failed and -- for the issuer and audience checks -- the value this
    deployment expected. That handed the project's auth configuration to whoever
    presented the most malformed token they could think of. It also let a caller
    tell "expired" from "wrong signature" from "wrong project", which is a probe
    oracle for free.
    """
    forged = jwt.encode(
        {"sub": "auth-subject-1", "aud": "authenticated", "iss": ISSUER,
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        "not-the-real-secret",
        algorithm="HS256",
    )
    refusals = [
        make_token(iss="https://someone-else.example.test/auth/v1"),
        make_token(aud="anon"),
        make_token(exp=datetime.now(timezone.utc) - timedelta(seconds=1)),
        make_token(sub=_OMIT),
        forged,
        "not-even-a-token",
    ]
    details = set()
    for token in refusals:
        with pytest.raises(HTTPException) as exc:
            call(db_session, token)
        assert exc.value.status_code == 401
        details.add(exc.value.detail)

    assert details == {"Invalid or expired token"}


def test_refusal_detail_never_names_the_issuer_or_the_audience(hs256_mode, db_session, org_with_user):
    """Stated separately from the equality above so the failure says which leak
    came back, rather than only that some string changed."""
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(iss="https://someone-else.example.test/auth/v1"))
    detail = exc.value.detail
    assert ISSUER not in detail
    assert "authenticated" not in detail
    assert "signature" not in detail.lower()


def test_the_reason_is_logged_rather_than_discarded(hs256_mode, db_session, org_with_user, caplog):
    """Withholding it from the caller is not the same as throwing it away.

    PyJWT's message is the first thing worth reading when a real login stops
    working -- clock skew, a rotated signing key, a project still on the legacy
    secret. Server logs are the right side of the boundary for it.
    """
    with caplog.at_level("WARNING", logger="app.auth"):
        with pytest.raises(HTTPException):
            call(db_session, make_token(exp=datetime.now(timezone.utc) - timedelta(seconds=1)))

    assert "Signature has expired" in caplog.text


# --- account resolution ----------------------------------------------------

def test_valid_token_with_no_provisioned_account_is_refused(hs256_mode, db_session, org_with_user):
    """Supabase owns identity; this application owns authorization. A real
    login with no account here gets 403, not default access."""
    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(sub="nobody", email="nobody@example.org"))
    assert exc.value.status_code == 403


def test_unclaimed_account_is_bound_on_first_login(hs256_mode, db_session, org_with_user):
    """The legacy path: a row created before auth_subject was captured gets it
    filled in the first time that person signs in."""
    org, _ = org_with_user
    legacy = User(org_id=org.id, username="legacy", email="legacy@example.org",
                  auth_email="legacy@example.org", auth_subject=None, role=Role.staff)
    db_session.add(legacy)
    db_session.commit()

    resolved = call(db_session, make_token(sub="brand-new-subject", email="legacy@example.org"))

    assert resolved.id == legacy.id
    assert resolved.auth_subject == "brand-new-subject"


def test_claimed_account_is_not_rebound_by_a_matching_email(hs256_mode, db_session, org_with_user):
    """The case this check exists for.

    An account that already has an auth_subject must not be reassigned to a
    different identity that merely presents the same email claim. Usernames map
    to a synthetic domain that receives no verification mail, so if self-signup
    were ever enabled, rebinding would hand over the matching account and its
    role.
"""
    _, claimed = org_with_user
    original_subject = claimed.auth_subject

    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(sub="attacker-subject", email="claimed@example.org"))

    assert exc.value.status_code == 403
    db_session.refresh(claimed)
    assert claimed.auth_subject == original_subject


# --- revocation and suspension ---------------------------------------------

def test_a_session_issued_before_revocation_is_refused(hs256_mode, db_session, org_with_user):
    """Signing out breaks the refresh chain, but the access token in the browser
    would keep working for up to an hour. This is what ends it."""
    _, user = org_with_user
    issued = datetime.now(timezone.utc) - timedelta(minutes=10)
    user.sessions_valid_from = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(iat=issued))
    assert exc.value.status_code == 401


def test_a_session_issued_after_revocation_still_works(hs256_mode, db_session, org_with_user):
    """Signing back in has to work, or revocation is a lockout."""
    _, user = org_with_user
    user.sessions_valid_from = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()

    fresh = make_token(iat=datetime.now(timezone.utc))
    assert call(db_session, fresh).id == user.id


def test_a_slightly_fast_revocation_clock_does_not_lock_the_account_out(hs256_mode, db_session, org_with_user):
    """The lockout this leeway exists to prevent.

    `iat` is stamped by Supabase; the cutoff is written by whatever performed
    the revocation -- this API, or the server's admin command. If that clock
    runs fast, a token issued *after* the revocation reads as older than it, and
    the account cannot sign back in until real time catches up. For a sole owner
    that takes the whole organization with it.
    """
    _, user = org_with_user
    signed_in_at = datetime.now(timezone.utc)
    # Revoking machine's clock is 30s ahead of Supabase's.
    user.sessions_valid_from = signed_in_at + timedelta(seconds=30)
    db_session.commit()

    assert call(db_session, make_token(iat=signed_in_at)).id == user.id


def test_a_genuinely_old_session_is_still_refused_despite_the_leeway(hs256_mode, db_session, org_with_user):
    """The leeway must not become a hole. Anything older than it still dies."""
    _, user = org_with_user
    user.sessions_valid_from = datetime.now(timezone.utc)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token(iat=datetime.now(timezone.utc) - timedelta(minutes=10)))
    assert exc.value.status_code == 401


def test_an_account_that_was_never_revoked_is_unaffected(hs256_mode, db_session, org_with_user):
    _, user = org_with_user
    assert user.sessions_valid_from is None
    assert call(db_session, make_token(iat=datetime.now(timezone.utc) - timedelta(days=30))).id == user.id


def test_a_disabled_account_is_refused(hs256_mode, db_session, org_with_user):
    _, user = org_with_user
    user.disabled_at = datetime.now(timezone.utc)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        call(db_session, make_token())
    assert exc.value.status_code == 403


def test_re_enabling_an_account_restores_access(hs256_mode, db_session, org_with_user):
    _, user = org_with_user
    user.disabled_at = datetime.now(timezone.utc)
    db_session.commit()
    user.disabled_at = None
    db_session.commit()

    assert call(db_session, make_token()).id == user.id


def test_missing_bearer_header_is_refused(hs256_mode, db_session, org_with_user):
    with pytest.raises(HTTPException) as exc:
        auth.get_current_user(_Request(), authorization=None, x_dev_user_email=None,
                              x_dev_aal=None, db=db_session)
    assert exc.value.status_code == 401


def test_dev_header_is_ignored_when_supabase_is_configured(hs256_mode, db_session, org_with_user):
    """AUTH_DEV_MODE is on in the test environment. With a real verification
    mode configured, the header must not be a way past it."""
    with pytest.raises(HTTPException) as exc:
        auth.get_current_user(
            _Request(), authorization=None, x_dev_user_email="claimed@example.org",
            x_dev_aal=None, db=db_session)
    assert exc.value.status_code == 401
