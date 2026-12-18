"""The sign-in provider interface (app/auth_provider/): choosing a provider from
the settings, refusing to start without a usable one, the identity a provider
hands the API, and the refusal of outside identity providers' tokens.

Invented accounts and secrets only; no call leaves the process.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from app import auth, auth_provider
from app.admin.cli import select_admin_provider
from app.admin.common import Refused
from app.auth_provider import (
    DevProvider,
    Identity,
    ProviderConfigError,
    SupabaseProvider,
    refuse_outside_identity,
    select_provider,
)
from app.models import Organization, Role, User

from ._auth_providers import token_sign_in

ROOT = Path(__file__).resolve().parent.parent
SECRET = "provider-test-secret-of-a-decent-length-0001"
ISSUER = "https://signin.example.test/auth/v1"
SQLITE = {"DATABASE_URL": "sqlite:///local.db", "APP_ENV": "development"}


# --- choosing the provider ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("environ, kind", [
    ({**SQLITE, "AUTH_PROVIDER": "supabase", "SUPABASE_URL": "https://signin.example.test"}, SupabaseProvider),
    ({**SQLITE, "AUTH_PROVIDER": "Supabase ", "SUPABASE_JWT_SECRET": SECRET}, SupabaseProvider),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1"}, DevProvider),
    # Unset: chosen the way it always was.
    ({**SQLITE, "SUPABASE_URL": "https://signin.example.test"}, SupabaseProvider),
    ({**SQLITE, "SUPABASE_JWT_SECRET": SECRET}, SupabaseProvider),
    ({**SQLITE, "AUTH_DEV_MODE": "1"}, DevProvider),
    ({**SQLITE, "AUTH_DEV_MODE": "1", "SUPABASE_URL": "https://signin.example.test"}, SupabaseProvider),
])
def test_the_setting_chooses_the_provider(environ, kind):
    assert type(select_provider(environ)) is kind


@pytest.mark.parametrize("environ, words", [
    ({**SQLITE, "AUTH_PROVIDER": "saml"}, "not a sign-in provider this API knows"),
    ({**SQLITE, "AUTH_PROVIDER": "supabase"}, "needs SUPABASE_URL"),
    ({**SQLITE, "AUTH_PROVIDER": "supabase", "SUPABASE_SERVICE_ROLE_KEY": "k"}, "needs SUPABASE_URL"),
    (SQLITE, "No sign-in provider is configured"),
    ({**SQLITE, "AUTH_DEV_MODE": "yes"}, "No sign-in provider is configured"),
])
def test_an_unknown_or_incomplete_setting_is_refused(environ, words):
    with pytest.raises(ProviderConfigError, match=words):
        select_provider(environ)


@pytest.mark.parametrize("environ, words", [
    # Two switches, never one.
    ({**SQLITE, "AUTH_PROVIDER": "dev"}, "also needs AUTH_DEV_MODE=1"),
    # Anything that looks like a real deployment.
    ({"DATABASE_URL": "postgresql://rfx@db.example.org/rfx", "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1"},
     "non-SQLite DATABASE_URL"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "MASTER_READ_URL": "postgresql://u@db.example.org/m"},
     "non-SQLite MASTER_READ_URL"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": "production"}, "APP_ENV"),
    # A development machine is said outright: unset, or any other value, is refused.
    ({"DATABASE_URL": "sqlite:///local.db", "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1"}, "APP_ENV unset"),
    ({"DATABASE_URL": "sqlite:///local.db", "AUTH_DEV_MODE": "1"}, "APP_ENV unset"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": ""}, "APP_ENV unset"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": "test"}, "APP_ENV=test"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": "local"}, "APP_ENV=local"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": "staging"}, "APP_ENV=staging"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "SUPABASE_URL": "https://signin.example.test"},
     "SUPABASE_URL"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "SUPABASE_JWT_SECRET": SECRET},
     "SUPABASE_JWT_SECRET"),
    ({**SQLITE, "AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "SUPABASE_SERVICE_ROLE_KEY": "k"},
     "SUPABASE_SERVICE_ROLE_KEY"),
    # Unset but implied: the same checks.
    ({"DATABASE_URL": "postgresql://rfx@db.example.org/rfx", "AUTH_DEV_MODE": "1"}, "non-SQLite DATABASE_URL"),
    ({**SQLITE, "AUTH_DEV_MODE": "1", "SUPABASE_SERVICE_ROLE_KEY": "k"}, "SUPABASE_SERVICE_ROLE_KEY"),
])
def test_the_development_provider_is_never_chosen_where_it_does_not_belong(environ, words):
    with pytest.raises(ProviderConfigError, match=words):
        select_provider(environ)


def test_the_admin_command_needs_the_service_key_as_well():
    with pytest.raises(Refused, match="SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY"):
        select_admin_provider({**SQLITE, "SUPABASE_URL": "https://signin.example.test"})
    with pytest.raises(Refused, match="SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY"):
        select_admin_provider(SQLITE)
    with pytest.raises(Refused, match="not a sign-in provider"):
        select_admin_provider({**SQLITE, "AUTH_PROVIDER": "saml"})
    chosen = select_admin_provider({**SQLITE, "SUPABASE_URL": "https://signin.example.test",
                                    "SUPABASE_SERVICE_ROLE_KEY": "k"})
    assert isinstance(chosen, SupabaseProvider)
    assert isinstance(select_admin_provider({**SQLITE, "AUTH_DEV_MODE": "1"}), DevProvider)


def _boot(tmp_path, **settings):
    """`import app.auth` in a fresh process, with only these settings for sign-in."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("AUTH_PROVIDER", "AUTH_DEV_MODE", "SUPABASE_URL", "SUPABASE_JWT_SECRET",
                        "SUPABASE_SERVICE_ROLE_KEY", "MASTER_READ_URL", "APP_ENV")}
    env.update({"DATABASE_URL": f"sqlite:///{tmp_path}/boot.db", "APP_ENV": "development", **settings})
    if env["APP_ENV"] is None:
        del env["APP_ENV"]
    return subprocess.run([sys.executable, "-c", "import app.auth"], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.parametrize("settings, words", [
    ({"AUTH_PROVIDER": "saml"}, "not a sign-in provider this API knows"),
    ({}, "No sign-in provider is configured"),
    ({"AUTH_PROVIDER": "supabase"}, "needs SUPABASE_URL"),
    ({"AUTH_PROVIDER": "dev"}, "also needs AUTH_DEV_MODE=1"),
    ({"AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "SUPABASE_URL": "https://signin.example.test"},
     "not a local development setup"),
    ({"AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1", "APP_ENV": ""}, "APP_ENV=development"),
    ({"AUTH_DEV_MODE": "1", "APP_ENV": None}, "APP_ENV unset"),
    ({"AUTH_DEV_MODE": "1", "APP_ENV": "production"}, "APP_ENV=production"),
])
def test_the_api_refuses_to_start_with_a_plain_sentence(tmp_path, settings, words):
    done = _boot(tmp_path, **settings)
    assert done.returncode != 0
    assert "Refusing to start" in done.stderr and words in done.stderr


@pytest.mark.parametrize("settings", [
    {"AUTH_PROVIDER": "dev", "AUTH_DEV_MODE": "1"},
    {"AUTH_DEV_MODE": "1"},
    {"SUPABASE_JWT_SECRET": SECRET},
])
def test_the_api_starts_with_a_usable_provider(tmp_path, settings):
    done = _boot(tmp_path, **settings)
    assert done.returncode == 0, done.stderr


# --- the identity a provider hands the API --------------------------------------------------------------------------

def _claims(**overrides) -> dict:
    now = int(datetime.now(timezone.utc).timestamp())
    claims = {"sub": "subject-1", "email": "pat@example.org", "aud": "authenticated", "iss": ISSUER,
              "iat": now, "exp": now + 3600, "session_id": "session-1", "aal": "aal2",
              "amr": [{"method": "password", "timestamp": now - 60}, {"method": "totp", "timestamp": now - 30}]}
    claims.update(overrides)
    return claims


def _bearer(**overrides) -> str:
    return "Bearer " + jwt.encode(_claims(**overrides), SECRET, algorithm="HS256")


def test_a_verified_token_becomes_a_normalized_identity(monkeypatch):
    provider = token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    claims = _claims()
    identity = provider.authenticate(SimpleNamespace(state=SimpleNamespace()),
                                     authorization="Bearer " + jwt.encode(claims, SECRET, algorithm="HS256"))
    assert identity.from_token
    assert (identity.subject, identity.email, identity.aal) == ("subject-1", "pat@example.org", "aal2")
    assert identity.methods == ("password", "totp")
    assert identity.session_id == "session-1"
    assert identity.signed_in_at == datetime.fromtimestamp(claims["amr"][0]["timestamp"], timezone.utc)
    assert identity.second_factor_at == datetime.fromtimestamp(claims["amr"][1]["timestamp"], timezone.utc)
    assert (identity.issued_at, identity.expires_at) == (claims["iat"], claims["exp"])


def test_the_development_header_becomes_an_identity_with_no_token():
    request = SimpleNamespace(state=SimpleNamespace())
    identity = DevProvider().authenticate(request, authorization=None, dev_email="pat@example.org")
    assert not identity.from_token
    assert (identity.subject, identity.email, identity.aal) == (None, "pat@example.org", "aal2")
    assert identity.methods == () and identity.session_id is None and identity.signed_in_at is None
    lowered = DevProvider().authenticate(request, authorization=None, dev_email="pat@example.org", dev_aal="aal1")
    assert lowered.aal == "aal1"
    with pytest.raises(HTTPException) as refused:
        DevProvider().authenticate(request, authorization=None)
    assert refused.value.status_code == 401


def test_the_supabase_provider_never_takes_the_development_header(monkeypatch):
    provider = token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    with pytest.raises(HTTPException) as refused:
        provider.authenticate(SimpleNamespace(state=SimpleNamespace()), authorization=None,
                              dev_email="pat@example.org")
    assert refused.value.status_code == 401 and refused.value.detail == "Missing bearer token"


def test_a_supabase_provider_with_no_key_refuses_every_token():
    provider = SupabaseProvider(issuer=ISSUER, jwks=None)
    with pytest.raises(HTTPException) as refused:
        provider.verify_token(jwt.encode(_claims(), SECRET, algorithm="HS256"))
    assert refused.value.status_code == 401


# --- outside identity providers -------------------------------------------------------------------------------------

@pytest.fixture()
def signed_up(db_session):
    """An account whose subject and address match the tokens below, so a refusal can only come from the rule."""
    org = Organization(name="Example Clinic", slug="example-clinic-provider")
    db_session.add(org)
    db_session.flush()
    person = User(org_id=org.id, username="pat-provider", email="pat@example.org", auth_email="pat@example.org",
                  auth_subject="subject-1", role=Role.staff)
    db_session.add(person)
    db_session.commit()
    return person


@pytest.mark.parametrize("method", ["oauth", "id_token", "sso/saml"])
@pytest.mark.parametrize("position", ["first", "last"])
def test_an_outside_identity_providers_token_is_refused(monkeypatch, db_session, signed_up, method, position):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    now = int(datetime.now(timezone.utc).timestamp())
    entries = [{"method": "password", "timestamp": now - 60}]
    outside = {"method": method, "timestamp": now - 60}
    amr = [outside, *entries] if position == "first" else [*entries, outside]
    with pytest.raises(HTTPException) as refused:
        auth.get_current_user(SimpleNamespace(state=SimpleNamespace()), authorization=_bearer(amr=amr),
                              x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert refused.value.status_code == 403
    assert refused.value.detail == auth_provider.PROVIDER_SIGN_IN_REFUSED == "provider_sign_in_refused"


def test_the_same_token_without_the_outside_entry_signs_in(monkeypatch, db_session, signed_up):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    user = auth.get_current_user(SimpleNamespace(state=SimpleNamespace()), authorization=_bearer(),
                                 x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert user.id == signed_up.id


@pytest.mark.parametrize("method", ["oauth", "id_token", "sso/saml"])
def test_the_refusal_is_the_interfaces_for_every_provider(method):
    """Applied in `AuthProvider.authenticate`, which every provider inherits, so a new provider cannot skip it."""
    identity = Identity(subject="s", email="pat@example.org", claims={"amr": [{"method": method}]})
    with pytest.raises(HTTPException) as refused:
        refuse_outside_identity(identity)
    assert refused.value.detail == "provider_sign_in_refused"

    class _Passthrough(DevProvider):
        def _identify(self, request, **_kw):
            return identity

    with pytest.raises(HTTPException) as refused:
        _Passthrough().authenticate(SimpleNamespace(state=SimpleNamespace()), authorization=None)
    assert refused.value.detail == "provider_sign_in_refused"


def test_the_refusal_comes_before_any_account_lookup(monkeypatch, db_session):
    """No account exists for this subject: an outside token is still a 403 for the rule, not "no account"."""
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    now = int(datetime.now(timezone.utc).timestamp())
    with pytest.raises(HTTPException) as refused:
        auth.get_current_user(SimpleNamespace(state=SimpleNamespace()),
                              authorization=_bearer(sub="nobody", amr=[{"method": "oauth", "timestamp": now}]),
                              x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert refused.value.detail == "provider_sign_in_refused"


# --- the provider's own session calls -------------------------------------------------------------------------------

def test_the_development_provider_has_no_session_to_end_and_no_password_to_confirm():
    dev = DevProvider()
    assert dev.end_session("Bearer x", "global") is False
    with pytest.raises(auth_provider.ProviderNotConfigured):
        dev.caller_account("Bearer x")


def test_no_sign_in_service_and_no_credential_fail_closed(monkeypatch):
    from app.routers import password_changed

    provider = token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    monkeypatch.setattr(provider, "is_development", False)
    assert password_changed.prove_recent_change("Bearer x", "subject-1") == password_changed.UNREACHABLE
    monkeypatch.setattr(provider, "url", "https://signin.example.test")
    assert password_changed.prove_recent_change(None, "subject-1") == password_changed.NOT_RECENT


def test_the_token_expiry_is_still_enforced(monkeypatch):
    provider = token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)
    past = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
    with pytest.raises(HTTPException) as refused:
        provider.verify_token(jwt.encode(_claims(iat=past - 10, exp=past), SECRET, algorithm="HS256"))
    assert refused.value.status_code == 401
