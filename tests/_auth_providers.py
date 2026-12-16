"""Installing a sign-in provider for one test (app/auth_provider/).

The suite runs on the development provider (tests/conftest.py). A test that
drives the token path, or the account calls of the Supabase provider, installs
one of these for its own duration with `monkeypatch`, so the next test gets
the development provider back.

* `token_sign_in` -- tokens are verified the way the Supabase provider does it
  (a test shared secret, or a fake key set), while account work behaves like
  the development provider (no sign-in service to create or reset accounts).
* `dev_sign_in_supabase_accounts` -- the development header signs people in,
  while account work goes to a stubbed Supabase admin API.

Each sets one provider; set `url` or `service_key` on the returned object to
point its service calls at a stub.
"""
from __future__ import annotations

from app import auth_provider
from app.auth_provider import DevProvider, SupabaseProvider

_ACCOUNT_CALLS = (
    "provision", "invite_account", "release_unclaimed", "move_sign_in_name", "reset_factors", "issue_reset",
    "self_service_link", "subject_for_delete", "delete_account",
    "invite", "send_recovery", "recovery_link", "clear_factors", "factor_count",
)


class TokenSignInDevAccounts(SupabaseProvider):
    """Supabase's token verification; the development provider's account calls."""

    is_development = True


for _name in _ACCOUNT_CALLS:
    setattr(TokenSignInDevAccounts, _name, getattr(DevProvider, _name))


class DevSignInSupabaseAccounts(SupabaseProvider):
    """The development header's sign-in; Supabase's account calls."""

    verifies_tokens = False
    is_development = True
    _identify = DevProvider._identify


def use(monkeypatch, provider):
    monkeypatch.setattr(auth_provider, "_current", provider)
    return provider


def token_sign_in(monkeypatch, *, secret=None, issuer=None, jwks=None, url=None, service_key=None):
    return use(monkeypatch, TokenSignInDevAccounts(url, jwt_secret=secret, service_key=service_key, issuer=issuer,
                                                   jwks=jwks))


def dev_sign_in_supabase_accounts(monkeypatch, *, url, service_key):
    return use(monkeypatch, DevSignInSupabaseAccounts(url, service_key=service_key, issuer=None, jwks=None))


def sign_in_service(monkeypatch, url, service_key=None):
    """Point the current provider's calls to the sign-in service at `url`
    (installing a token-verifying one first when the suite's development
    provider is current)."""
    provider = auth_provider.current()
    if not isinstance(provider, SupabaseProvider):
        provider = token_sign_in(monkeypatch)
    monkeypatch.setattr(provider, "url", url)
    if service_key is not None:
        monkeypatch.setattr(provider, "service_key", service_key)
    return provider
