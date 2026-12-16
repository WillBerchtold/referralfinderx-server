"""The development provider: local work on a throwaway SQLite database only.

The API trusts an `X-Dev-User-Email` header in place of a signed token (and an
optional `X-Dev-AAL` header for the assurance level, default `aal2`). There is
no password, mailbox, session or second factor at a sign-in service, so the
account calls below do nothing, or hand back a placeholder.

That is a complete authentication bypass anywhere but a developer's own
machine, so the provider refuses to be selected unless every one of these
holds (`dev_mode_boot_refusal`, `app/auth_provider/select.py`):

* `AUTH_DEV_MODE=1` is set as well (two switches, never one by accident);
* `APP_ENV=development` says, explicitly, that this is a development machine
  (unset, or any other value, refuses: a copied start command on a server
  fails closed);
* `DATABASE_URL` is SQLite, and so is `MASTER_READ_URL` when it is set;
* no sign-in service is configured (`SUPABASE_URL`, `SUPABASE_JWT_SECRET`,
  `SUPABASE_SERVICE_ROLE_KEY`).

It does not also check that the caller is on this machine: a development
setup in a container or a virtual machine reaches the API from another
address, and the checks above already keep it off a server.
"""
from __future__ import annotations

from fastapi import HTTPException, status

from ..app_env import app_env

from .base import AuthProvider, Identity, ProviderError
from .passwords import temporary_password

DEV_LINK = "(dev mode -- no real Supabase project) recovery link for {}"


DEVELOPMENT = "development"


def dev_mode_boot_refusal(environ) -> str | None:
    """Why the development provider must not run in `environ`, or None when it
    may. The real database is not only DATABASE_URL: a non-SQLite
    MASTER_READ_URL (a shared directory's read connection) would serve reads
    behind header-only auth. And it needs `APP_ENV=development` said outright:
    an unset APP_ENV is what a server gets when someone forgets it, and dev
    mode (which also turns /docs on) never belongs there."""
    if not environ.get("DATABASE_URL", "sqlite").startswith("sqlite"):
        return "a non-SQLite DATABASE_URL"
    master = (environ.get("MASTER_READ_URL") or "").strip()
    if master and not master.startswith("sqlite"):
        return "a non-SQLite MASTER_READ_URL"
    env = app_env(environ)
    if env != DEVELOPMENT:
        shown = f"APP_ENV={env[:32]}" if env else "APP_ENV unset"
        return f"{shown} (the development sign-in needs APP_ENV=development)"
    return None


class DevProvider(AuthProvider):
    key = "dev"
    name = "the development sign-in"
    is_development = True
    has_passwords = False

    # --- who is calling ----------------------------------------------------

    def _identify(self, request, *, authorization, dev_email, dev_aal) -> Identity:
        if not dev_email:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication not configured")
        # No real token and therefore no real assurance level. Defaults to the
        # passing value so local work is not gated on a second factor no local
        # project issues; the header overrides it so the enforcement path can
        # be exercised.
        return Identity(subject=None, email=dev_email, aal=dev_aal)

    # --- accounts: the users routes ----------------------------------------

    def provision(self, auth_email, provisioning, *, db=None, frontend_url=""):
        if provisioning == "link":
            return None, None, DEV_LINK.format(auth_email)
        return None, temporary_password(), None

    def invite_account(self, email, *, db=None):
        return None  # the API signs this person in by the X-Dev-User-Email header

    def move_sign_in_name(self, target, new_auth_email):
        return None

    def reset_factors(self, subject):
        return 0

    def issue_reset(self, target, *, auth_email, wants_link, frontend_url):
        if wants_link:
            return DEV_LINK.format(target.username), None
        return None, temporary_password()

    def self_service_link(self, target, *, auth_email, frontend_url):
        return DEV_LINK.format(target.username)

    def subject_for_delete(self, target, *, auth_email):
        return None

    # --- accounts: the admin command ---------------------------------------

    def invite(self, email, *, redirect_to=None):
        return None

    def send_recovery(self, email, *, redirect_to=None):
        raise ProviderError("the development sign-in has no password to reset")

    def recovery_link(self, email, *, redirect_to=None):
        raise ProviderError("the development sign-in has no recovery link")

    def clear_factors(self, subject):
        return 0

    def factor_count(self, subject):
        return "none (development sign-in)"
