"""The Supabase Auth calls the server's admin command makes (`python -m app.admin`).

Five calls, no more: invite a new person (Supabase sends the invite mail),
start Supabase's own password recovery (Supabase sends the recovery mail),
make a one-time recovery link (for `--show-link-once`), read an account, and
clear its second factors.

Two rules make this module safe to run against a stub in every test:

1. **The target project is read fresh from the environment on every call,
   never cached.** `_config()` reads `SUPABASE_URL` and
   `SUPABASE_SERVICE_ROLE_KEY` with `os.environ.get` each time it runs;
   nothing here is a module-level constant captured at import. A test that
   never sets those two variables can never reach a real project by accident.
2. **Every network call funnels through one function, `_request`.** A test
   replaces that one function (or `httpx.request` underneath it) to stub the
   whole client.

No function here logs or returns a password, and no error message carries
the service key, a token or a link: only the reason text Supabase returned.
The API's own routes make their account calls in
app/auth_provider/supabase.py; this module is the admin command's, reached
through the same provider's admin-command methods.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_TIMEOUT = 10


class SupabaseAdminError(Exception):
    """An admin call could not be made, or Supabase answered with an error.
    Never carries a password, a token, a link or a key."""


class SupabaseAdminNotConfigured(SupabaseAdminError):
    """`SUPABASE_URL` or `SUPABASE_SERVICE_ROLE_KEY` is not set in the
    environment at the moment of the call. There is no default project."""


def _config() -> tuple[str, str]:
    """`(url, key)`, read fresh from the environment every call (rule 1)."""
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        raise SupabaseAdminNotConfigured(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must both be set in the "
            "environment. This module never falls back to a default project."
        )
    return url, key


def _headers(key: str) -> dict:
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def _error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return str(body.get("msg") or body.get("message") or body.get("error_description")
               or f"HTTP {resp.status_code}")


def _request(method: str, path: str, *, json: dict | None = None,
             timeout: float | httpx.Timeout = DEFAULT_TIMEOUT) -> httpx.Response:
    """The one place every call reaches the network (rule 2)."""
    url, key = _config()
    try:
        return httpx.request(method, f"{url}{path}", headers=_headers(key), json=json, timeout=timeout)
    except httpx.HTTPError as exc:
        raise SupabaseAdminError(f"Could not reach Supabase ({type(exc).__name__})") from exc


def _id_of(body: Any) -> str | None:
    """The account id in an answer: flattened, or nested under "user",
    depending on the GoTrue version."""
    if not isinstance(body, dict):
        return None
    nested = body.get("user") if isinstance(body.get("user"), dict) else {}
    found = body.get("id") or nested.get("id")
    return str(found) if found else None


def invite_user(email: str, *, redirect_to: str | None = None) -> str | None:
    """Create the person's Supabase account and have Supabase send its invite
    mail, in one call. Returns the new account's id when Supabase gives it;
    otherwise the local row binds to the account at its first sign-in."""
    payload: dict[str, Any] = {"email": email}
    if redirect_to:
        payload["redirect_to"] = redirect_to
    resp = _request("POST", "/auth/v1/invite", json=payload)
    if resp.status_code >= 400:
        raise SupabaseAdminError(f"Could not invite that address: {_error_detail(resp)}")
    try:
        return _id_of(resp.json())
    except ValueError:
        return None


def send_recovery(email: str, *, redirect_to: str | None = None) -> None:
    """Start Supabase's own password recovery for `email`: Supabase mails the
    person a one-time link. Nothing secret passes through this process."""
    payload: dict[str, Any] = {"email": email}
    if redirect_to:
        payload["redirect_to"] = redirect_to
    resp = _request("POST", "/auth/v1/recover", json=payload)
    if resp.status_code >= 400:
        raise SupabaseAdminError(f"Could not start the password recovery: {_error_detail(resp)}")


def recovery_link(email: str, *, redirect_to: str | None = None) -> str:
    """A one-time recovery link for `email` (the admin `generate_link`
    endpoint). Sends no mail; the caller shows it once and keeps no copy.

    The link is the app's own address (`redirect_to`, the FRONTEND_URL)
    carrying the single-use `hashed_token` in the fragment, the same shape
    as the in-app setup link (`SupabaseProvider.setup_link`). Supabase's
    `action_link` is never returned: its /verify redirect hands back live
    session tokens in the address bar."""
    if not redirect_to:
        raise SupabaseAdminError("FRONTEND_URL is not set, so there is no app address for the recovery link")
    payload: dict[str, Any] = {"type": "recovery", "email": email, "redirect_to": redirect_to}
    resp = _request("POST", "/auth/v1/admin/generate_link", json=payload)
    if resp.status_code >= 400:
        raise SupabaseAdminError(f"Could not generate the recovery link: {_error_detail(resp)}")
    try:
        body = resp.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    # Flattened or nested under "properties", depending on the GoTrue version.
    props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
    hashed_token = body.get("hashed_token") or props.get("hashed_token")
    if not isinstance(hashed_token, str) or not hashed_token:
        raise SupabaseAdminError("Supabase did not return a usable recovery link")
    return f"{redirect_to.rstrip('/')}/#setup_token={hashed_token}&type=recovery"


def get_user(auth_subject: str) -> dict[str, Any]:
    """The account's own record, including its `factors` list."""
    resp = _request("GET", f"/auth/v1/admin/users/{auth_subject}")
    if resp.status_code != 200:
        raise SupabaseAdminError(f"Could not read that account from Supabase: {_error_detail(resp)}")
    return resp.json()


def clear_factors(auth_subject: str) -> int:
    """Remove every enrolled second factor from an account; return how many
    were removed. Supabase's TOTP issues no recovery codes, so this is the way
    back in for someone whose authenticator is gone."""
    user = get_user(auth_subject)
    removed = 0
    for factor in user.get("factors") or []:
        factor_id = factor.get("id")
        if not factor_id:
            continue
        resp = _request("DELETE", f"/auth/v1/admin/users/{auth_subject}/factors/{factor_id}")
        if resp.status_code not in (200, 204):
            raise SupabaseAdminError(f"Could not remove a second factor: {_error_detail(resp)}")
        removed += 1
    return removed
