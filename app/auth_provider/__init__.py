"""Sign-in providers: one interface (`AuthProvider`), three implementations
(`SupabaseProvider`, `OidcProvider`, `DevProvider`), chosen by the `AUTH_PROVIDER` setting.
See docs/auth-providers.md.

The API selects its provider once, when `app.auth` is imported, and refuses to
start when the settings name none it can use. The admin command selects its
own (`select_provider(environ, for_admin=True)`). Code asks `current()`.
"""
from __future__ import annotations

import os

from .base import (
    AAL_MULTI_FACTOR,
    AAL_PASSWORD_ONLY,
    OUTSIDE_IDENTITY_METHODS,
    PROVIDER_SIGN_IN_REFUSED,
    SESSION_SIGNED_OUT,
    AuthProvider,
    Identity,
    ProviderConfigError,
    ProviderError,
    ProviderNoCredential,
    ProviderNotConfigured,
    ProviderRefused,
    ProviderUnreachable,
    refuse_outside_identity,
    token_session_id,
    token_signed_in_at,
    token_totp_at,
)
from .dev import DevProvider, dev_mode_boot_refusal
from .oidc import OidcProvider
from .select import PROVIDERS, provider_name, select_provider
from .supabase import SupabaseProvider

_current: AuthProvider | None = None


def configure(environ=None) -> AuthProvider:
    """Select the provider from `environ` (the process environment by
    default) and make it current. Raises ProviderConfigError."""
    global _current
    _current = select_provider(os.environ if environ is None else environ)
    return _current


def current() -> AuthProvider:
    """The provider this process uses; selected from the environment on first
    use when nothing has configured one yet."""
    return _current if _current is not None else configure()


__all__ = [
    "AAL_MULTI_FACTOR", "AAL_PASSWORD_ONLY", "OUTSIDE_IDENTITY_METHODS", "PROVIDER_SIGN_IN_REFUSED",
    "PROVIDERS", "SESSION_SIGNED_OUT", "AuthProvider", "DevProvider", "Identity", "ProviderConfigError",
    "OidcProvider", "ProviderError", "ProviderNoCredential", "ProviderNotConfigured", "ProviderRefused", "ProviderUnreachable", "SupabaseProvider",
    "configure", "current", "dev_mode_boot_refusal", "provider_name", "refuse_outside_identity",
    "select_provider", "token_session_id", "token_signed_in_at", "token_totp_at",
]
