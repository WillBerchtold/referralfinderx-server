"""Choosing the provider from the settings: `AUTH_PROVIDER`.

* `AUTH_PROVIDER=supabase` -- needs `SUPABASE_URL` (or, for an older project,
  `SUPABASE_JWT_SECRET`). Account work also needs `SUPABASE_SERVICE_ROLE_KEY`.
* `AUTH_PROVIDER=dev` -- local development; needs `AUTH_DEV_MODE=1` and
  `APP_ENV=development` too, and is refused anywhere that looks like a real
  deployment (`dev.py`).
* `AUTH_PROVIDER=oidc` -- the clinic's own OpenID Connect identity system
  (Microsoft Entra first); needs the `OIDC_*` settings and `FRONTEND_URL`
  (`oidc.py`), and refuses Supabase settings beside it. Never chosen unless
  named.
* unset -- chosen the way it always was: `supabase` when `SUPABASE_URL` or
  `SUPABASE_JWT_SECRET` is set, else `dev` when `AUTH_DEV_MODE=1`.

Anything else refuses to start with one plain sentence: an unknown name, a
provider missing a setting it needs, or no provider at all. A new provider adds
its class to `PROVIDERS` and its own settings check below.
"""
from __future__ import annotations

from .base import AuthProvider, ProviderConfigError
from .dev import DevProvider, dev_mode_boot_refusal
from .oidc import OidcProvider
from .supabase import SupabaseProvider

PROVIDERS: dict[str, type[AuthProvider]] = {
    SupabaseProvider.key: SupabaseProvider,
    DevProvider.key: DevProvider,
    OidcProvider.key: OidcProvider,
}

_SUPABASE_SETTINGS = ("SUPABASE_URL", "SUPABASE_JWT_SECRET", "SUPABASE_SERVICE_ROLE_KEY")
_SIGN_IN_SERVICE_SETTINGS = _SUPABASE_SETTINGS + ("OIDC_ISSUER",)


def _set(environ, name: str) -> bool:
    return bool((environ.get(name) or "").strip())


def provider_name(environ) -> str:
    """The provider `environ` names, or the one it implies when
    `AUTH_PROVIDER` is unset. Raises ProviderConfigError when it names none."""
    name = (environ.get("AUTH_PROVIDER") or "").strip().lower()
    if name:
        if name not in PROVIDERS:
            raise ProviderConfigError(
                f"AUTH_PROVIDER={name!r} is not a sign-in provider this API knows. "
                f"Use one of: {', '.join(sorted(PROVIDERS))}.")
        return name
    if _set(environ, "SUPABASE_URL") or _set(environ, "SUPABASE_JWT_SECRET"):
        return SupabaseProvider.key
    if environ.get("AUTH_DEV_MODE") == "1":
        return DevProvider.key
    raise ProviderConfigError(
        "No sign-in provider is configured. Set AUTH_PROVIDER=supabase with SUPABASE_URL, "
        "AUTH_PROVIDER=oidc with the OIDC_* settings (docs/auth-providers.md), or AUTH_PROVIDER=dev with AUTH_DEV_MODE=1 and APP_ENV=development on a local "
        "SQLite database.")


def select_provider(environ, *, for_admin: bool = False) -> AuthProvider:
    """The provider `environ` configures, checked; ProviderConfigError when it
    cannot be used. `for_admin` is the admin command, which needs the
    service-role key as well (it creates accounts and clears factors)."""
    try:
        name = provider_name(environ)
    except ProviderConfigError:
        # The admin command with nothing configured: say what Supabase needs.
        if not for_admin or _set(environ, "AUTH_PROVIDER"):
            raise
        name = SupabaseProvider.key
    if name == DevProvider.key:
        if environ.get("AUTH_DEV_MODE") != "1":
            raise ProviderConfigError(
                "AUTH_PROVIDER=dev also needs AUTH_DEV_MODE=1. The development sign-in trusts a header "
                "with no secret, so it takes both switches.")
        why_not = dev_mode_boot_refusal(environ)
        if why_not is not None:
            raise ProviderConfigError(
                f"AUTH_DEV_MODE=1 is set with {why_not}; the development sign-in is for a local SQLite "
                "database only. Unset AUTH_DEV_MODE.")
        configured = [s for s in _SIGN_IN_SERVICE_SETTINGS if _set(environ, s)]
        if configured:
            raise ProviderConfigError(
                f"AUTH_PROVIDER=dev is set with {', '.join(configured)}; a configured sign-in service means "
                "this is not a local development setup. Unset one or the other.")
        return DevProvider()
    if name == OidcProvider.key:
        configured = [s for s in _SUPABASE_SETTINGS if _set(environ, s)]
        if configured:
            raise ProviderConfigError(
                f"AUTH_PROVIDER=oidc is set with {', '.join(configured)}. One sign-in system per installation: "
                "unset the Supabase settings.")
        if environ.get("AUTH_DEV_MODE") == "1":
            raise ProviderConfigError("AUTH_PROVIDER=oidc is set with AUTH_DEV_MODE=1. Unset AUTH_DEV_MODE.")
        return OidcProvider.from_environ(environ)
    if for_admin and not (_set(environ, "SUPABASE_URL") and _set(environ, "SUPABASE_SERVICE_ROLE_KEY")):
        raise ProviderConfigError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must both be set for this command.")
    if not (_set(environ, "SUPABASE_URL") or _set(environ, "SUPABASE_JWT_SECRET")):
        raise ProviderConfigError(
            "AUTH_PROVIDER=supabase needs SUPABASE_URL (or, for an older project, SUPABASE_JWT_SECRET).")
    return SupabaseProvider.from_environ(environ)
