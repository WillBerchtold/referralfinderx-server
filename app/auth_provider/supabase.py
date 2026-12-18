"""The Supabase provider: Supabase Auth signs people in; this API verifies its
signed tokens and calls its admin API for account work.

Token verification, checked in this order:

1. `SUPABASE_URL` set -> the project's public signing keys (JWKS, ES256 or
   RS256), Supabase's default for new projects; no shared secret involved.
2. `SUPABASE_JWT_SECRET` set -> the legacy shared secret (HS256), for older
   projects that have not moved off it.

Every token must name the audience `authenticated`, the issuer
`{SUPABASE_URL}/auth/v1` (when the URL is set), and carry `exp`, `sub` and
`iat`.

Account work needs `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` (the
service-role key; it never leaves the server). The users routes' calls are
here; the admin command's calls go through `app/supabase_admin.py`, which
reads its settings fresh from the environment on every call.
"""
from __future__ import annotations

import logging
import threading
import time

import httpx
import jwt
from fastapi import HTTPException, status

from .. import supabase_admin
from .base import (
    AuthProvider,
    Identity,
    ProviderError,
    ProviderNoCredential,
    ProviderNotConfigured,
    ProviderRefused,
    ProviderUnreachable,
)
from .passwords import temporary_password

# Token refusals keep the `app.auth` logger name, so log filters written for it keep working.
token_logger = logging.getLogger("app.auth")
logger = logging.getLogger(__name__)

SERVICE_TIMEOUT_SECONDS = 5

# --- signing keys ------------------------------------------------------------
#
# PyJWKClient's own cache keeps the key set for five minutes and refetches it
# whenever a token names a key id it does not hold -- so a forged `kid` costs
# one HTTPS round trip to Supabase per request, and every five minutes a real
# request waits for one too. This cache keeps the set for an hour and refetches
# only when a token names a key it has not seen, at most once a minute across
# all key ids, and at most once per ten minutes for the same unknown id.
#
# Thread safe, no startup hook. The price of the long life: a revoked signing
# key stays trusted here for up to 1 h (JWKS_TTL_SECONDS) until the set is
# refetched -- restart the service to drop it at once. A new key is picked up
# on the first token that uses it. While no set has ever loaded, a failed fetch
# is retried at most once a minute too; requests in between get an immediate
# 401.
JWKS_TTL_SECONDS = 60 * 60
JWKS_MIN_REFETCH_SECONDS = 60
JWKS_UNKNOWN_KID_RETRY_SECONDS = 10 * 60
JWKS_FETCH_TIMEOUT_SECONDS = 10
_UNKNOWN_KIDS_KEPT = 256


class SigningKeyCache:
    """The project's public signing keys, by key id. `fetch` returns the JWKS
    document as a dict (tests pass a fake); `clock` is monotonic seconds."""

    def __init__(self, uri: str | None = None, *, fetch=None, clock=time.monotonic,
                 ttl: float = JWKS_TTL_SECONDS, min_refetch: float = JWKS_MIN_REFETCH_SECONDS,
                 unknown_kid_retry: float = JWKS_UNKNOWN_KID_RETRY_SECONDS):
        if fetch is None:
            fetch = jwt.PyJWKClient(uri, cache_jwk_set=False, timeout=JWKS_FETCH_TIMEOUT_SECONDS).fetch_data
        self._fetch = fetch
        self._clock = clock
        self._ttl = ttl
        self._min_refetch = min_refetch
        self._unknown_kid_retry = unknown_kid_retry
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] | None = None
        self._loaded_at = 0.0
        self._last_attempt: float | None = None
        # Key ids a fetch made after they were first seen did not contain,
        # with when: a forged id repeated never refetches inside the window.
        self._unknown: dict[str, float] = {}
        self.fetches = 0

    def _expired(self, now: float) -> bool:
        return self._keys is None or now - self._loaded_at >= self._ttl

    def _may_fetch(self, now: float) -> bool:
        return self._last_attempt is None or now - self._last_attempt >= self._min_refetch

    def _load(self, now: float) -> bool:
        """Fetch the set (caller holds the lock). False when the fetch failed
        and an older set is still being served; raises when there is none."""
        self._last_attempt = now
        self.fetches += 1
        try:
            data = self._fetch()
            if not isinstance(data, dict):
                raise jwt.PyJWKClientError("The JWKS endpoint did not return a JSON object")
            keys = {k.key_id: k for k in jwt.PyJWKSet.from_dict(data).keys
                    if k.public_key_use in ("sig", None) and k.key_id}
            if not keys:
                raise jwt.PyJWKClientError("The JWKS endpoint did not contain any signing keys")
        except (jwt.PyJWTError, ValueError) as exc:
            if self._keys is None:
                raise jwt.PyJWKClientError(f"Could not load the signing keys: {exc}") from exc
            token_logger.warning("Signing keys not refreshed, still serving the earlier set: %s", exc)
            return False
        self._keys = keys
        self._loaded_at = now
        self._unknown = {}
        return True

    def get_signing_key(self, kid: str | None) -> jwt.PyJWK:
        if not kid:
            raise jwt.PyJWKClientError("The token names no signing key")
        keys = self._keys
        if keys is not None and kid in keys and not self._expired(self._clock()):
            return keys[kid]  # the common case: no lock, no fetch
        with self._lock:
            now = self._clock()
            if self._keys is None and not self._may_fetch(now):
                # No set has ever loaded and the last try failed under a minute
                # ago (Supabase unreachable at a cold start): refuse at once
                # rather than queue every request behind another slow fetch.
                raise jwt.PyJWKClientError("The signing keys are not available yet")
            if self._keys is None or (self._expired(now) and self._may_fetch(now)):
                self._load(now)
            if kid in self._keys:
                return self._keys[kid]
            seen = self._unknown.get(kid)
            if (seen is None or now - seen >= self._unknown_kid_retry) and self._may_fetch(now):
                fetched = self._load(now)
                if kid in self._keys:
                    return self._keys[kid]
                if fetched:
                    if len(self._unknown) >= _UNKNOWN_KIDS_KEPT:
                        self._unknown.clear()
                    self._unknown[kid] = now
        raise jwt.PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        return self.get_signing_key(jwt.get_unverified_header(token).get("kid"))


# Claims a token must carry to be considered at all. `exp` so a token always
# expires; `sub` because the account is looked up by it (its absence used to
# surface as a KeyError, HTTP 500); `iat` because per-session revocation
# compares against it, so a token without one could not be revoked. Supabase
# issues all three. Each absence is an ordinary PyJWTError, answered 401.
_REQUIRED_CLAIMS = ["exp", "sub", "iat"]

_UNSET = object()

# What a caller is told when the sign-in service fails. Fixed words, never the
# service's own text or an exception's; the status and the exception's type go
# to the server log (`_log_failure`).
SIGN_IN_SERVICE_FAILED = "The sign-in service could not complete that just now. Nothing was changed; try again."
# The answer when the sign-in name is held by an identity this request may not take over.
IDENTITY_HELD = "identity_conflict"
NOT_CONFIGURED = "Supabase admin credentials are not configured on the server"


def _error_detail(resp: httpx.Response) -> str:
    """The sign-in service's own words for a refusal, for branching only
    ("already exists"). Never put in an answer -- an upstream proxy's HTML
    page or an internal message would reach the clinic Master -- and never
    logged. A body that is not a JSON object reads as no words."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return ""
    for key in ("msg", "message", "error_description"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _json_object(resp: httpx.Response) -> dict:
    """A success body when it is a JSON object, else {}. A list, a string or a
    body that is not JSON would raise on `.get` -- a generic 500 -- so each
    caller meets a missing field instead and answers as it does for one."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _id_in(body: dict, nested: str, field: str = "id"):
    """`field` flattened at the top level or nested under `nested`, depending
    on the GoTrue version; only strings count, and a nested value that is not
    an object counts as absent."""
    value = body.get(field)
    if not (isinstance(value, str) and value):
        inner = body.get(nested)
        value = inner.get(field) if isinstance(inner, dict) else None
    return value if isinstance(value, str) and value else None


def _log_failure(step: str, resp: httpx.Response | None = None, exc: Exception | None = None) -> None:
    """One server log line for a failed admin call: the step (a fixed word),
    the HTTP status or the exception's type. Never a body, an address, a token
    or the key."""
    if exc is not None:
        logger.warning("supabase admin %s failed: %s", step, type(exc).__name__)
    else:
        logger.warning("supabase admin %s failed: status=%s", step, getattr(resp, "status_code", None))


def _failed(step: str, resp: httpx.Response | None = None, exc: Exception | None = None) -> HTTPException:
    _log_failure(step, resp, exc)
    return HTTPException(502, SIGN_IN_SERVICE_FAILED)


class SupabaseProvider(AuthProvider):
    key = "supabase"
    name = "Supabase"
    sends_mail = True
    verifies_tokens = True

    def __init__(self, url: str | None = None, *, jwt_secret: str | None = None, service_key: str | None = None,
                 issuer=_UNSET, jwks=_UNSET):
        self.url = (url or "").rstrip("/")
        self.jwt_secret = jwt_secret or None
        self.service_key = service_key or None
        # The `iss` every token must name. None in shared-secret mode with no
        # URL, where there is nothing to compare against (PyJWT then skips it).
        self.issuer = (f"{self.url}/auth/v1" if self.url else None) if issuer is _UNSET else issuer
        if jwks is _UNSET:
            jwks = SigningKeyCache(f"{self.url}/auth/v1/.well-known/jwks.json") if self.url else None
        self.jwks = jwks

    @classmethod
    def from_environ(cls, environ) -> SupabaseProvider:
        return cls((environ.get("SUPABASE_URL") or "").strip(),
                   jwt_secret=environ.get("SUPABASE_JWT_SECRET") or None,
                   service_key=environ.get("SUPABASE_SERVICE_ROLE_KEY") or None)

    # --- who is calling ----------------------------------------------------

    def verify_token(self, token: str, *, log_refusal: bool = True) -> dict:
        """The one token verifier. `log_refusal=False` is for the rate limiter
        (app/main.py `rate_limit`), which checks the token only to choose whose
        budget to count: the route checks it again and logs the refusal there,
        so one bad token is still one log line."""
        try:
            if self.jwks is not None:
                signing_key = self.jwks.get_signing_key_from_jwt(token)
                return jwt.decode(
                    token,
                    signing_key.key,
                    algorithms=["ES256", "RS256"],
                    audience="authenticated",
                    issuer=self.issuer,
                    options={"require": _REQUIRED_CLAIMS},
                )
            if not self.jwt_secret:
                raise jwt.InvalidTokenError("no verification key is configured")
            return jwt.decode(
                token,
                self.jwt_secret,
                algorithms=["HS256"],
                audience="authenticated",
                issuer=self.issuer,
                options={"require": _REQUIRED_CLAIMS},
            )
        except jwt.PyJWTError as exc:
            # The caller is told that the token was refused and nothing else.
            # PyJWT's message names the specific check that failed and, for the
            # issuer and audience checks, the value this deployment expected --
            # a free description of the auth configuration handed to whoever
            # presents a malformed token. Logged rather than discarded, because
            # the same message is the first thing worth reading when a real
            # sign-in stops working (clock skew, a rotated key). `warning`: an
            # expired token is an ordinary event, not a fault.
            if log_refusal:
                token_logger.warning("Refused a token: %s", exc)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")

    def claims_for(self, request, token: str) -> dict:
        """The verified claims for `token`, checked once per request.

        The rate limiter verifies a bearer before the route runs and, when the
        check passes, leaves `(token, claims)` on `request.state.verified_token`.
        Used only when it is the very same token string; otherwise this
        verifies here, and a refusal logs here. A check made here is stashed
        the same way; a refusal stashes nothing (it raises)."""
        state = getattr(request, "state", None)
        stashed = getattr(state, "verified_token", None)
        if isinstance(stashed, tuple) and len(stashed) == 2 and stashed[0] == token:
            return stashed[1]
        claims = self.verify_token(token)
        if state is not None:
            state.verified_token = (token, claims)
        return claims

    def _identify(self, request, *, authorization, dev_email, dev_aal) -> Identity:
        # The development header is never a way past a configured verifier.
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
        claims = self.claims_for(request, authorization.split(" ", 1)[1])
        return Identity(subject=claims["sub"], email=claims.get("email"), claims=claims)

    # --- the caller's own session ------------------------------------------

    def service_headers(self, authorization: str) -> dict:
        """Headers for a call the API makes to the sign-in service AS the
        caller (`/auth/v1/user`, `/auth/v1/logout`): the caller's bearer, plus
        the project `apikey` the service's gateway requires on every call. The
        key is the service-role key, sent only to this project's own URL and
        never into a log line. The bearer decides whose session the call acts
        on."""
        headers = {"Authorization": authorization}
        if self.service_key:
            headers["apikey"] = self.service_key
        return headers

    def end_session(self, authorization: str | None, scope: str = "local") -> bool:
        if not (self.url and authorization):
            return False
        scope = scope if scope in ("global", "others") else "local"
        try:
            resp = httpx.post(
                f"{self.url}/auth/v1/logout?scope={scope}",
                headers=self.service_headers(authorization),
                timeout=SERVICE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 -- reported to the caller as a failure, never a crash
            raise ProviderUnreachable(type(exc).__name__) from None
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int) and status_code >= 400:
            raise ProviderRefused(f"status {status_code}")
        return True

    def caller_account(self, authorization: str | None) -> dict | None:
        if not self.url:
            raise ProviderNotConfigured("no sign-in service is configured")
        if not authorization:
            raise ProviderNoCredential("no credential to ask with")
        try:
            resp = httpx.get(
                f"{self.url}/auth/v1/user",
                headers=self.service_headers(authorization),
                timeout=SERVICE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnreachable(type(exc).__name__) from None
        status_code = getattr(resp, "status_code", None)
        if not isinstance(status_code, int) or status_code >= 500:
            raise ProviderUnreachable(f"status {status_code}")
        if status_code >= 400:
            raise ProviderRefused(f"status {status_code}")
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            return None
        return body if isinstance(body, dict) else None

    # --- accounts: the users routes ----------------------------------------

    def _admin_ready(self) -> bool:
        return bool(self.url and self.service_key)

    def _require_admin(self) -> None:
        if not self._admin_ready():
            raise HTTPException(503, NOT_CONFIGURED)

    def _admin_headers(self) -> dict:
        return {"apikey": self.service_key, "Authorization": f"Bearer {self.service_key}"}

    def _users_url(self, subject: str = "") -> str:
        return f"{self.url}/auth/v1/admin/users" + (f"/{subject}" if subject else "")

    def _delete_quietly(self, subject: str) -> None:
        """Best-effort removal of one account; never raises."""
        try:
            httpx.delete(self._users_url(subject), headers=self._admin_headers(), timeout=10)
        except httpx.HTTPError:
            pass

    def release_unclaimed(self, db, subject: str | None) -> None:
        """After a refused insert: remove the account the request provisioned,
        unless some row still claims it. A pre-existing account that belongs to
        another person is never touched."""
        if not subject or not self._admin_ready():
            return
        if _subject_claimed(db, subject):
            return
        self._delete_quietly(subject)

    def delete_account(self, subject: str) -> bool:
        """Remove one account and say truthfully whether it is gone: True on
        success or 404 (already gone). Never raises. A failure is logged as an
        error -- the account it leaves behind is what a later `POST /users`
        must never adopt -- naming only the subject id."""
        try:
            resp = httpx.delete(self._users_url(subject), headers=self._admin_headers(), timeout=10)
        except httpx.HTTPError as exc:
            logger.error("supabase account delete failed (left behind): subject=%s %s", subject,
                         type(exc).__name__)
            return False
        if resp.status_code in (200, 204, 404):
            return True
        logger.error("supabase account delete failed (left behind): subject=%s status=%s", subject,
                     resp.status_code)
        return False

    def _clear_leftover_identity(self, db, auth_email: str) -> None:
        """The sign-in service already holds an identity for `auth_email`. It
        is never adopted -- adopting it bound the new account to the old
        person's still-valid refresh token, possibly in another clinic. A
        leftover no local row claims (an earlier delete that failed) is
        deleted, which ends every session it had, so the caller can create a
        fresh one; one a row claims is refused (403 identity_conflict), and so
        is one that cannot be resolved or deleted (502). Without a session to
        check claims against, refused."""
        if db is None:
            logger.warning("supabase identity already exists; not adopted (no claim check possible)")
            raise HTTPException(403, IDENTITY_HELD)
        subject = self.find_subject(auth_email)
        if not subject:
            logger.warning("supabase identity already exists but could not be resolved; not adopted")
            raise HTTPException(502, SIGN_IN_SERVICE_FAILED)
        if _subject_claimed(db, subject):
            logger.warning("supabase identity already exists and is claimed; not adopted: subject=%s", subject)
            raise HTTPException(403, IDENTITY_HELD)
        if not self.delete_account(subject):
            raise HTTPException(502, SIGN_IN_SERVICE_FAILED)
        logger.warning("supabase leftover identity removed before a new account: subject=%s", subject)

    def reset_factors(self, subject: str) -> int:
        """Remove every enrolled second factor from an account.

        The break-glass path: Supabase's TOTP issues no recovery codes, so a
        person whose authenticator is on a lost, wiped or replaced phone has no
        way back in on their own -- and if that person is the only Master, nor
        has the organization. Returns the number of factors removed."""
        self._require_admin()
        resp = httpx.get(self._users_url(subject), headers=self._admin_headers(), timeout=10)
        if resp.status_code != 200:
            raise _failed("read_account", resp)
        # A body that is not an account object, or factors that are not a
        # list, is a read that failed -- never "no factors removed", which
        # would tell the Master the reset worked.
        try:
            account = resp.json()
        except ValueError:
            account = None
        factors = account.get("factors") if isinstance(account, dict) else None
        if not isinstance(account, dict) or not isinstance(factors, (list, type(None))):
            raise _failed("read_account", resp)
        removed = 0
        for factor in factors or []:
            factor_id = factor.get("id") if isinstance(factor, dict) else None
            if not factor_id:
                continue
            deleted = httpx.delete(f"{self._users_url(subject)}/factors/{factor_id}",
                                   headers=self._admin_headers(), timeout=10)
            if deleted.status_code not in (200, 204):
                raise _failed("remove_factor", deleted)
            removed += 1
        return removed

    def invite_account(self, email: str, *, db=None, _retried: bool = False) -> str | None:
        """Create the account and send Supabase's built-in invite mail in one
        call. An account that already exists is never adopted: a leftover no
        local row claims is deleted and the invite sent afresh (once); one a
        row claims, or one that cannot be cleared, is refused. Returns the new
        account's id when the answer carries one, so the local row binds to it
        at once instead of at the first sign-in."""
        self._require_admin()
        try:
            resp = httpx.post(f"{self.url}/auth/v1/invite", headers=self._admin_headers(),
                              json={"email": email}, timeout=10)
        except httpx.HTTPError as exc:
            raise _failed("invite", exc=exc)
        if resp.status_code >= 400:
            detail = _error_detail(resp)
            if resp.status_code in (400, 422) and "already" in detail.lower() and not _retried:
                self._clear_leftover_identity(db, email)
                return self.invite_account(email, db=db, _retried=True)
            raise _failed("invite", resp)
        # Flattened or nested under "user", depending on the GoTrue version. A
        # body that is not an object carries no id: the row binds on first
        # sign-in, as when the id is absent.
        return _id_in(_json_object(resp), "user")

    def set_password(self, subject: str) -> str:
        """Set (or reset) a linked account's password directly and force a
        change at the next sign-in. Returns the new temporary password."""
        temp_password = temporary_password()
        try:
            resp = httpx.put(self._users_url(subject), headers=self._admin_headers(),
                             json={"password": temp_password, "user_metadata": {"must_change_password": True}},
                             timeout=10)
        except httpx.HTTPError as exc:
            raise _failed("set_password", exc=exc)
        if resp.status_code >= 400:
            raise _failed("set_password", resp)
        return temp_password

    def _rebind_auth_email(self, subject: str, new_auth_email: str) -> None:
        """Point an existing account at a new synthetic address. Confirmed on
        the spot, as at creation: there is no mailbox behind the address, so an
        unconfirmed identity would strand the person between two names, and a
        confirmed one sends no mail."""
        try:
            resp = httpx.put(self._users_url(subject), headers=self._admin_headers(),
                             json={"email": new_auth_email, "email_confirm": True}, timeout=10)
        except httpx.HTTPError as exc:
            raise _failed("move_sign_in_name", exc=exc)
        if resp.status_code >= 400:
            raise _failed("move_sign_in_name", resp)

    def move_sign_in_name(self, target, new_auth_email: str) -> str | None:
        self._require_admin()
        # The subject is captured at creation, but accounts predating local
        # provisioning may not have one -- resolve it by the address they hold
        # today rather than refusing outright.
        subject = target.auth_subject or self.find_subject(target.auth_email)
        if not subject:
            raise HTTPException(
                502,
                "Couldn't find that account in Supabase to move its sign-in name. Renaming it "
                "would leave them unable to sign in, so nothing was changed.",
            )
        self._rebind_auth_email(subject, new_auth_email)
        return subject

    def setup_link(self, auth_email: str, frontend_url: str) -> str:
        """A one-time setup link through the admin API -- this call alone never
        sends mail; it returns the link for the caller to deliver.

        The link is the app's own URL carrying the one-time `hashed_token`,
        not Supabase's `action_link`. The action_link routes through Supabase's
        /verify endpoint, which redirects back with live session tokens in the
        URL fragment -- a format a PKCE-configured client refuses, and which
        put real tokens in the address bar and history even when it worked.
        The hashed token is single-use, not a session, exchanged by the client
        via verifyOtp. Carried in the fragment, not the query string, so it
        never appears in server or CDN logs. The `type` must stay one the
        client passes through to verifyOtp ("recovery" or "invite")."""
        if not frontend_url:
            raise HTTPException(
                500, "FRONTEND_URL is not configured on the server -- required to generate setup links",
            )
        try:
            resp = httpx.post(f"{self.url}/auth/v1/admin/generate_link", headers=self._admin_headers(),
                              json={"type": "recovery", "email": auth_email, "redirect_to": frontend_url},
                              timeout=10)
        except httpx.HTTPError as exc:
            raise _failed("generate_link", exc=exc)
        if resp.status_code >= 400:
            raise _failed("generate_link", resp)
        # Flattened or nested under "properties", depending on the GoTrue version.
        hashed_token = _id_in(_json_object(resp), "properties", "hashed_token")
        if not hashed_token:
            raise HTTPException(502, "Supabase didn't return a usable link token")
        return f"{frontend_url}/#setup_token={hashed_token}&type=recovery"

    def find_subject(self, auth_email: str) -> str | None:
        """An existing account's id by address, through the admin
        generate_link endpoint (which alone never sends mail)."""
        try:
            resp = httpx.post(f"{self.url}/auth/v1/admin/generate_link", headers=self._admin_headers(),
                              json={"type": "recovery", "email": auth_email}, timeout=10)
        except httpx.HTTPError:
            return None
        if resp.status_code >= 400:
            return None
        # Flattened at the top level or nested under "user", depending on the GoTrue version.
        return _id_in(_json_object(resp), "user")

    def _create_account(self, auth_email: str, initial_password: str, *, db=None,
                        _retried: bool = False) -> str:
        """Create the account; its subject. An account that already exists is
        never adopted (it used to be: the new row was bound to the old
        identity, so a deleted person's still-valid refresh token signed in to
        the new account). A leftover no row claims is deleted (ending its
        sessions) and the account created afresh, once; one a row claims, or
        one that cannot be cleared, is refused."""
        try:
            resp = httpx.post(
                self._users_url(),
                headers=self._admin_headers(),
                json={
                    "email": auth_email,
                    "password": initial_password,
                    "email_confirm": True,
                    "user_metadata": {"must_change_password": True},
                },
                timeout=10,
            )
        except httpx.HTTPError as exc:
            raise _failed("create_account", exc=exc)
        if resp.status_code >= 400:
            detail = _error_detail(resp)
            if resp.status_code in (400, 422) and "already" in detail.lower() and not _retried:
                self._clear_leftover_identity(db, auth_email)
                return self._create_account(auth_email, initial_password, db=db, _retried=True)
            raise _failed("create_account", resp)
        body = resp.json()
        subject = body.get("id") if isinstance(body, dict) else None
        if not subject:
            raise _failed("create_account", resp)
        return subject

    def provision(self, auth_email: str, provisioning: str, *, db=None, frontend_url: str = ""):
        self._require_admin()
        temp_password = temporary_password()
        subject = self._create_account(auth_email, temp_password, db=db)
        if provisioning == "link":
            return subject, None, self.setup_link(auth_email, frontend_url)
        return subject, temp_password, None

    def issue_reset(self, target, *, auth_email: str, wants_link: bool, frontend_url: str):
        self._require_admin()
        if wants_link:
            return self.setup_link(auth_email, frontend_url), None
        return None, self.set_password(target.auth_subject)

    def self_service_link(self, target, *, auth_email: str, frontend_url: str) -> str:
        if not self._admin_ready():
            raise RuntimeError("Supabase admin credentials are not configured")
        return self.setup_link(auth_email, frontend_url)

    def subject_for_delete(self, target, *, auth_email: str) -> str | None:
        if not self._admin_ready():
            return None
        return target.auth_subject or self.find_subject(auth_email)

    # --- accounts: the admin command ---------------------------------------
    #
    # Through app/supabase_admin.py, which reads SUPABASE_URL and
    # SUPABASE_SERVICE_ROLE_KEY fresh from the environment on every call.

    def _call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except supabase_admin.SupabaseAdminError as exc:
            raise ProviderError(str(exc)) from None

    def invite(self, email, *, redirect_to=None):
        return self._call(supabase_admin.invite_user, email, redirect_to=redirect_to)

    def send_recovery(self, email, *, redirect_to=None):
        self._call(supabase_admin.send_recovery, email, redirect_to=redirect_to)

    def recovery_link(self, email, *, redirect_to=None):
        return self._call(supabase_admin.recovery_link, email, redirect_to=redirect_to)

    def clear_factors(self, subject):
        if not subject:
            raise ProviderError("the account has not signed in yet, so it has no second factor to clear")
        return self._call(supabase_admin.clear_factors, subject)

    def factor_count(self, subject):
        if not subject:
            return "none (not signed in yet)"
        try:
            return str(len(supabase_admin.get_user(subject).get("factors") or []))
        except supabase_admin.SupabaseAdminError:
            return "unknown (could not read the sign-in service)"


def _subject_claimed(db, subject: str) -> bool:
    """Whether a local account holds this sign-in identity."""
    from ..models import User

    return db.query(User.id).filter(User.auth_subject == subject).first() is not None
