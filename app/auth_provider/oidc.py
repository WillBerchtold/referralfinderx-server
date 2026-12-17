"""The OpenID Connect provider: a clinic's own identity system signs people in
(Microsoft Entra ID first), and this API checks the access tokens it issues.
No Supabase, no passwords here. See docs/sign-in-with-microsoft-entra.md.

The browser signs in with the authorization code flow and PKCE, as a public
client with no secret, and sends the API an access token issued for this API.
The API accepts a token only when every one of these holds:

* signed by a key the issuer publishes (its discovery document's `jwks_uri`),
  with an algorithm on the allow-list (`OIDC_ALGORITHMS`, asymmetric only;
  `none` and every shared-secret algorithm are refused at startup and per
  token);
* `iss` equal to `OIDC_ISSUER`, character for character;
* `aud` equal to `OIDC_AUDIENCE` (the API), never the client's own id unless
  the installation says the two are the same registration;
* the scope `OIDC_SCOPE` in `scp` (or `scope`): a token with no user scope
  (an app-only token) is refused;
* the client (`azp`, or `client_id`) equal to `OIDC_CLIENT_ID`;
* `exp`, `iat` present and in range, `nbf` respected (required for Entra);
* `auth_time`, when the person last proved who they are at the identity
  system, present and not in the future (Entra sends it only when it is added
  as an optional claim to the API's access tokens; a token without it is
  refused with a sentence naming that setup step);
* not an ID token (no `nonce`, `at_hash` or `c_hash`);
* for Entra: `ver` 2.0, `tid` equal to the tenant in the issuer, an `oid`,
  `idtyp` (when sent) `user`, and no guest unless `OIDC_ALLOW_GUESTS=1`;
* the second step: `amr` naming multi-factor (`mfa`, or Entra's `ngcmfa`),
  unless `OIDC_SECOND_STEP=provider` says the identity system itself requires
  it for this app (Conditional Access in Entra).

A session here is the token's `sid` and `auth_time` together. Entra keeps one
`sid` for every token issued from one sign-in at the browser (refreshes and
later single sign-ons included), so `sid` alone would let a session ended here
(signed out, idle, 12 hours, signed in elsewhere) be refused for good. A new
`auth_time` (the person signed in again, or the app asked with
`prompt=login`) is a new session; a renewal keeps `auth_time`, so it never
revives an ended one.

Who a token is: the issuer's permanent identifier, never an address. For
Entra, the tenant and the object id (`entra:<tid>:<oid>`); for another issuer,
`oidc:<issuer hash>:<sub>`. An account is linked to that identifier only by a
single-use setup link (app/sign_in_links.py); an address alone never links or
opens an account.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
import jwt
from fastapi import HTTPException, status

from ..app_env import app_env
from .base import AAL_MULTI_FACTOR, AuthProvider, Identity, ProviderConfigError, ProviderError
from .supabase import SigningKeyCache

token_logger = logging.getLogger("app.auth")
logger = logging.getLogger(__name__)

KEY = "oidc"

# Asymmetric algorithms only. A shared-secret algorithm (HS256 and kin) would
# let anyone holding the public key forge a token; `none` is no signature.
ALLOWED_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
DEFAULT_ALGORITHMS = ("RS256",)

# Microsoft Entra's sign-in hosts (worldwide and the national clouds).
ENTRA_HOSTS = ("login.microsoftonline.com", "login.microsoftonline.us", "login.partner.microsoftonline.cn")
# Entra's shared endpoints: any tenant, or personal accounts. One clinic's
# installation names its own tenant, so these are refused at startup.
ENTRA_SHARED_TENANTS = ("common", "organizations", "consumers")
# The tenant personal Microsoft accounts sign in to.
ENTRA_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

SECOND_STEP_IN_TOKEN = "token"
SECOND_STEP_AT_PROVIDER = "provider"
# `amr` values that prove a second step (RFC 8176 `mfa`; Entra's `ngcmfa`).
# Entra's `wiaormfa` ("Windows or a second step") proves nothing and is not here.
MULTI_FACTOR_METHODS = ("mfa", "ngcmfa")

# Claims that only an ID token carries.
_ID_TOKEN_CLAIMS = ("nonce", "at_hash", "c_hash")

LEEWAY_SECONDS = 30
DISCOVERY_TIMEOUT_SECONDS = 10
DISCOVERY_TTL_SECONDS = 60 * 60
DISCOVERY_RETRY_SECONDS = 60

SETUP_LINK_HOURS_DEFAULT = 72
SETUP_LINK_HOURS_MAX = 7 * 24

# The refusal words. Fixed, never the library's message.
INVALID_TOKEN = "Invalid or expired token"
SECOND_STEP_REQUIRED = "second_step_required"
GUEST_REFUSED = "guest_account_refused"
UNREACHABLE = "sign_in_service_unreachable"
AUTH_TIME_MISSING = "auth_time_missing"
PASSWORDS_OFF = ("This installation signs in with your organization's account. There is no password here; "
                 "ask a Master for a new setup link.")
SECOND_STEP_AT_ORGANIZATION = ("Two-step sign-in is managed by your organization's sign-in system, not here. "
                               "Ask your organization's administrator.")


class _Refused(Exception):
    """One token check failed; `str(exc)` names which, for the server log only."""


def _set(environ, name: str) -> str:
    return (environ.get(name) or "").strip()


def _development(environ) -> bool:
    return app_env(environ) == "development"


def _local_host(host: str | None) -> bool:
    return (host or "").lower() in ("localhost", "127.0.0.1", "::1") or (host or "").lower().endswith(".localhost")


def _check_url(value: str, what: str, environ) -> None:
    """An https address; plain http only to this machine on a development
    machine (the local fake issuer)."""
    parts = urlsplit(value)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and _local_host(parts.hostname) and _development(environ):
        return
    raise ProviderConfigError(f"{what} must be an https address (plain http only to localhost, with "
                              "APP_ENV=development).")


def entra_tenant(issuer: str) -> str | None:
    """The tenant id an Entra issuer names, or None when the issuer is not Entra's."""
    parts = urlsplit(issuer)
    if (parts.hostname or "").lower() not in ENTRA_HOSTS:
        return None
    segments = [s for s in parts.path.split("/") if s]
    return segments[0].lower() if segments else ""


def subject_for(issuer: str, claims: dict) -> str:
    """The account link's permanent identifier."""
    tenant = entra_tenant(issuer)
    if tenant is not None:
        return f"entra:{tenant}:{claims['oid'].lower()}"
    issuer_key = hashlib.sha256(issuer.encode("utf-8")).hexdigest()[:16]
    return f"oidc:{issuer_key}:{claims['sub']}"


class OidcSettings:
    """The checked settings. Raises ProviderConfigError with one plain sentence."""

    def __init__(self, environ):
        self.issuer = _set(environ, "OIDC_ISSUER").rstrip("/")
        if not self.issuer:
            raise ProviderConfigError("AUTH_PROVIDER=oidc needs OIDC_ISSUER: your identity system's issuer address "
                                      "(for Entra, https://login.microsoftonline.com/<tenant id>/v2.0).")
        _check_url(self.issuer, "OIDC_ISSUER", environ)
        self.tenant = entra_tenant(self.issuer)
        if self.tenant is not None:
            path = urlsplit(self.issuer).path.rstrip("/")
            if self.tenant in ENTRA_SHARED_TENANTS:
                raise ProviderConfigError(
                    f"OIDC_ISSUER names Entra's shared '{self.tenant}' endpoint. Name your own tenant id "
                    "(https://login.microsoftonline.com/<tenant id>/v2.0), so only your organization signs in.")
            if not _GUID.match(self.tenant):
                raise ProviderConfigError("OIDC_ISSUER must name your Entra tenant by its id (a GUID), as "
                                          "https://login.microsoftonline.com/<tenant id>/v2.0.")
            if self.tenant == ENTRA_PERSONAL_TENANT:
                raise ProviderConfigError("OIDC_ISSUER names the tenant of personal Microsoft accounts. Name your "
                                          "organization's own tenant id.")
            if not path.endswith("/v2.0") or path.lower() != f"/{self.tenant}/v2.0":
                raise ProviderConfigError("OIDC_ISSUER for Entra must be the v2.0 issuer "
                                          "(https://login.microsoftonline.com/<tenant id>/v2.0).")
            # Entra writes the tenant id in small letters in every token and in its discovery document, and the
            # issuer is compared character for character: a tenant id pasted in capitals is written the same way.
            self.issuer = f"https://{urlsplit(self.issuer).hostname.lower()}/{self.tenant}/v2.0"
        self.client_id = _set(environ, "OIDC_CLIENT_ID")
        if not self.client_id:
            raise ProviderConfigError("AUTH_PROVIDER=oidc needs OIDC_CLIENT_ID: the web app's client id at your "
                                      "identity system.")
        self.audience = _set(environ, "OIDC_AUDIENCE")
        if not self.audience:
            raise ProviderConfigError("AUTH_PROVIDER=oidc needs OIDC_AUDIENCE: the audience of the API's access "
                                      "tokens (for Entra, the application (client) id of the registration that "
                                      "exposes the API).")
        self.scope = _set(environ, "OIDC_SCOPE")
        if not self.scope or " " in self.scope:
            raise ProviderConfigError("AUTH_PROVIDER=oidc needs OIDC_SCOPE: the one scope name the API's access "
                                      "tokens must carry (for example access_as_user).")
        # The full scope the browser asks for may be prefixed (api://<id>/access_as_user); the token's
        # `scp` carries the bare name.
        self.scope = self.scope.rsplit("/", 1)[-1]
        algorithms = _set(environ, "OIDC_ALGORITHMS")
        self.algorithms = tuple(a.strip() for a in algorithms.split(",") if a.strip()) if algorithms \
            else DEFAULT_ALGORITHMS
        weak = [a for a in self.algorithms if a not in ALLOWED_ALGORITHMS]
        if weak or not self.algorithms:
            raise ProviderConfigError(
                f"OIDC_ALGORITHMS may name only asymmetric algorithms ({', '.join(ALLOWED_ALGORITHMS)}); "
                f"refused: {', '.join(weak) or 'an empty list'}.")
        self.second_step = _set(environ, "OIDC_SECOND_STEP").lower()
        if self.second_step not in (SECOND_STEP_IN_TOKEN, SECOND_STEP_AT_PROVIDER):
            raise ProviderConfigError(
                "AUTH_PROVIDER=oidc needs OIDC_SECOND_STEP: 'token' (every access token must show a second step "
                "in its amr claim) or 'provider' (your identity system requires a second step for this app, for "
                "Entra a Conditional Access policy; see the docs).")
        default_claim = "preferred_username" if self.tenant is not None else "email"
        self.address_claim = _set(environ, "OIDC_EMAIL_CLAIM") or default_claim
        if self.address_claim not in ("email", "preferred_username", "upn"):
            raise ProviderConfigError("OIDC_EMAIL_CLAIM must be email, preferred_username or upn.")
        guests = _set(environ, "OIDC_ALLOW_GUESTS")
        if guests not in ("", "0", "1"):
            raise ProviderConfigError("OIDC_ALLOW_GUESTS must be 1 or 0.")
        self.allow_guests = guests == "1"
        hours = _set(environ, "OIDC_SETUP_LINK_HOURS")
        try:
            self.setup_link_hours = int(hours) if hours else SETUP_LINK_HOURS_DEFAULT
        except ValueError:
            raise ProviderConfigError("OIDC_SETUP_LINK_HOURS must be a whole number of hours.") from None
        if not 1 <= self.setup_link_hours <= SETUP_LINK_HOURS_MAX:
            raise ProviderConfigError(f"OIDC_SETUP_LINK_HOURS must be between 1 and {SETUP_LINK_HOURS_MAX}.")
        self.frontend_url = _set(environ, "FRONTEND_URL").rstrip("/")
        if not self.frontend_url:
            raise ProviderConfigError("AUTH_PROVIDER=oidc needs FRONTEND_URL: setup links open the web app there.")
        _check_url(self.frontend_url, "FRONTEND_URL", environ)
        self.development = _development(environ)


class Discovery:
    """The issuer's discovery document: checked once, kept an hour. Its
    `issuer` must equal the configured one exactly and its `jwks_uri` must be
    https (http only to this machine in development)."""

    def __init__(self, issuer: str, *, development: bool, fetch=None, clock=time.monotonic):
        self.issuer = issuer
        self.development = development
        self._fetch = fetch or self._get
        self._clock = clock
        self._lock = threading.Lock()
        self._doc: dict | None = None
        self._loaded_at = 0.0
        self._last_attempt: float | None = None

    def _get(self, url: str) -> dict:
        resp = httpx.get(url, timeout=DISCOVERY_TIMEOUT_SECONDS, follow_redirects=False)
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("not a JSON object")
        return body

    def document(self) -> dict:
        now = self._clock()
        doc = self._doc
        if doc is not None and now - self._loaded_at < DISCOVERY_TTL_SECONDS:
            return doc
        with self._lock:
            if self._doc is not None and now - self._loaded_at < DISCOVERY_TTL_SECONDS:
                return self._doc
            if self._last_attempt is not None and now - self._last_attempt < DISCOVERY_RETRY_SECONDS \
                    and self._doc is None:
                raise ProviderError("the identity system's discovery document is not available yet")
            self._last_attempt = now
            try:
                body = self._fetch(f"{self.issuer}/.well-known/openid-configuration")
                if body.get("issuer") != self.issuer:
                    raise ValueError("the discovery document names another issuer")
                jwks_uri = body.get("jwks_uri")
                parts = urlsplit(jwks_uri if isinstance(jwks_uri, str) else "")
                if not (parts.scheme == "https" or (parts.scheme == "http" and self.development
                                                     and _local_host(parts.hostname))):
                    raise ValueError("the discovery document's jwks_uri is not https")
            except Exception as exc:  # noqa: BLE001 -- any failure: keep the old document, or refuse
                if self._doc is not None:
                    logger.warning("discovery document not refreshed, keeping the earlier one (%s)",
                                   type(exc).__name__)
                    return self._doc
                logger.warning("discovery document not loaded (%s)", type(exc).__name__)
                raise ProviderError("the identity system's discovery document could not be read") from None
            self._doc, self._loaded_at = body, now
            return body

    def jwks(self) -> dict:
        doc = self.document()
        return self._fetch(doc["jwks_uri"])


class OidcIdentity(Identity):
    """An identity from a verified access token. Everything the API's own
    rules read is fixed here: the subject is the link key, the assurance level
    is the second step (only tokens that passed it reach this point), the
    session is the token's `sid` with its `auth_time`, and the sign-in time is
    its `auth_time` (when the person last proved who they are; a renewal does
    not move it)."""

    # The 12 hours count from when this API first saw the session, not from the token's own time: under single
    # sign-on `auth_time` can be days old on a session that starts now (app/user_sessions.py).
    session_clock_from_token = False

    def __init__(self, *, subject: str, email: str | None, claims: dict):
        super().__init__(subject=subject, email=email, claims=claims, aal=AAL_MULTI_FACTOR)

    @property
    def aal(self) -> str:
        return AAL_MULTI_FACTOR

    @property
    def methods(self) -> tuple[str, ...]:
        # `amr` here is a list of plain words (RFC 8176), not the shape the
        # outside-identity refusal reads; this provider IS the identity system.
        return ()

    @property
    def session_id(self) -> str | None:
        sid = self.claims.get("sid")
        auth_time = _auth_time(self.claims)
        if not (isinstance(sid, str) and sid) or auth_time is None:
            return None
        return f"oidc:{sid}:{auth_time}"

    @property
    def signed_in_at(self) -> datetime | None:
        auth_time = _auth_time(self.claims)
        return None if auth_time is None else datetime.fromtimestamp(auth_time, timezone.utc)

    @property
    def second_factor_at(self) -> datetime | None:
        return self.signed_in_at


def _auth_time(claims: dict) -> int | None:
    value = claims.get("auth_time")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _scopes(claims: dict) -> set[str]:
    value = claims.get("scp", claims.get("scope"))
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, list):
        return {v for v in value if isinstance(v, str)}
    return set()


class OidcProvider(AuthProvider):
    key = KEY
    name = "your organization's sign-in system"
    sends_mail = False
    verifies_tokens = True
    has_passwords = False
    binds_by_email = False
    uses_setup_links = True
    second_step_at_provider = True

    def __init__(self, settings: OidcSettings, *, discovery: Discovery | None = None, jwks=None):
        self.settings = settings
        self.discovery = discovery or Discovery(settings.issuer, development=settings.development)
        self.jwks = jwks or SigningKeyCache(fetch=self._fetch_keys)

    def _fetch_keys(self) -> dict:
        """The issuer's key set, through its discovery document. Every failure
        is the key cache's own error, so it keeps an older set or refuses."""
        try:
            return self.discovery.jwks()
        except Exception as exc:  # noqa: BLE001
            raise jwt.PyJWKClientError(f"the signing keys could not be read ({type(exc).__name__})") from None

    @classmethod
    def from_environ(cls, environ) -> "OidcProvider":
        return cls(OidcSettings(environ))

    # --- who is calling ----------------------------------------------------

    def _signing_key(self, token: str):
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise _Refused(f"unreadable header ({type(exc).__name__})") from None
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in self.settings.algorithms:
            raise _Refused(f"algorithm not allowed: {str(alg)[:16]!r}")
        typ = header.get("typ")
        if typ is not None and (not isinstance(typ, str) or typ.lower() not in ("jwt", "at+jwt",
                                                                              "application/at+jwt")):
            raise _Refused("not an access token type")
        if "crit" in header:
            raise _Refused("critical header extension")
        try:
            key = self.jwks.get_signing_key(header.get("kid"))
        except jwt.PyJWTError as exc:
            if getattr(self.jwks, "_keys", None) is None:
                token_logger.warning("Signing keys unavailable: %s", type(exc).__name__)
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNREACHABLE) from None
            raise _Refused("unknown signing key") from None
        # A key published for one algorithm is used for that one only. (PyJWT
        # itself refuses a key of the wrong type for the token's algorithm.)
        jwk_alg = (getattr(key, "_jwk_data", None) or {}).get("alg")
        if jwk_alg and jwk_alg != alg:
            raise _Refused("the key is published for another algorithm")
        return key, alg

    def _check_claims(self, claims: dict) -> None:
        s = self.settings
        for claim in _ID_TOKEN_CLAIMS:
            if claim in claims:
                raise _Refused("an ID token, not an access token")
        client = claims.get("azp", claims.get("client_id"))
        if s.tenant is not None:
            client = claims.get("azp")
        if client != s.client_id:
            raise _Refused("another client")
        if s.scope not in _scopes(claims):
            raise _Refused("the required scope is missing (or an app-only token)")
        if claims.get("idtyp") not in (None, "user"):
            raise _Refused("an app-only token")
        if not isinstance(claims.get("sub"), str) or not claims["sub"] or claims["sub"] == s.client_id:
            raise _Refused("no person in the token")
        if s.tenant is not None:
            if claims.get("ver") != "2.0":
                raise _Refused("not a v2.0 access token")
            tid = claims.get("tid")
            if not isinstance(tid, str) or tid.lower() != s.tenant:
                raise _Refused("another tenant")
            oid = claims.get("oid")
            if not isinstance(oid, str) or not _GUID.match(oid.lower()):
                raise _Refused("no object id")
            idp = claims.get("idp")
            guest = (isinstance(idp, str) and idp != claims.get("iss")) or claims.get("acct") == 1
            if guest and not s.allow_guests:
                raise _Guest()
        auth_time = _auth_time(claims)
        if auth_time is None:
            raise _NoAuthTime()
        if auth_time > time.time() + LEEWAY_SECONDS:
            raise _Refused("auth_time in the future")
        if s.second_step == SECOND_STEP_IN_TOKEN:
            amr = claims.get("amr")
            methods = {m for m in amr if isinstance(m, str)} if isinstance(amr, list) else set()
            if not methods & set(MULTI_FACTOR_METHODS):
                raise _NoSecondStep()

    def verify_token(self, token: str, *, log_refusal: bool = True) -> dict:
        s = self.settings
        try:
            key, alg = self._signing_key(token)
            required = ["exp", "iat", "sub", "iss", "aud"] + (["nbf"] if s.tenant is not None else [])
            claims = jwt.decode(token, key.key, algorithms=[alg], audience=s.audience, issuer=s.issuer,
                                leeway=LEEWAY_SECONDS,
                                options={"require": required, "verify_signature": True, "verify_exp": True,
                                         "verify_nbf": True, "verify_iat": True, "verify_aud": True,
                                         "verify_iss": True, "strict_aud": True})
            self._check_claims(claims)
            return claims
        except _NoSecondStep:
            if log_refusal:
                token_logger.warning("Refused a token: no second step in the token")
            raise HTTPException(status.HTTP_403_FORBIDDEN, SECOND_STEP_REQUIRED) from None
        except _NoAuthTime:
            if log_refusal:
                token_logger.warning("Refused a token: no auth_time claim")
            raise HTTPException(status.HTTP_403_FORBIDDEN, AUTH_TIME_MISSING) from None
        except _Guest:
            if log_refusal:
                token_logger.warning("Refused a token: a guest account")
            raise HTTPException(status.HTTP_403_FORBIDDEN, GUEST_REFUSED) from None
        except (_Refused, jwt.PyJWTError) as exc:
            if log_refusal:
                token_logger.warning("Refused a token: %s", exc if isinstance(exc, _Refused) else type(exc).__name__)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, INVALID_TOKEN) from None

    def claims_for(self, request, token: str) -> dict:
        state = getattr(request, "state", None)
        stashed = getattr(state, "verified_token", None)
        if isinstance(stashed, tuple) and len(stashed) == 2 and stashed[0] == token:
            return stashed[1]
        claims = self.verify_token(token)
        if state is not None:
            state.verified_token = (token, claims)
        return claims

    def identity_from_claims(self, claims: dict) -> OidcIdentity:
        address = claims.get(self.settings.address_claim)
        if self.settings.address_claim == "email" and claims.get("email_verified") is False:
            address = None
        email = address.strip().lower() if isinstance(address, str) and address.strip() else None
        return OidcIdentity(subject=subject_for(self.settings.issuer, claims), email=email, claims=claims)

    def _identify(self, request, *, authorization, dev_email, dev_aal) -> Identity:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
        return self.identity_from_claims(self.claims_for(request, authorization.split(" ", 1)[1].strip()))

    # --- the caller's own session at the provider --------------------------

    def end_session(self, authorization, scope="local"):
        return False  # the browser ends its own session at the identity system (its end_session_endpoint)

    # --- accounts: the users routes ----------------------------------------
    # People are added with a setup link (app/sign_in_links.py), issued by the
    # routes themselves once the account row exists. There is no account at
    # the identity system to create, reset or delete from here.

    def provision(self, auth_email, provisioning, *, db=None, frontend_url=""):
        if provisioning not in ("link", "email"):
            raise HTTPException(422, PASSWORDS_OFF)
        return None, None, None

    def invite_account(self, email, *, db=None):
        return None

    def move_sign_in_name(self, target, new_auth_email):
        return None

    def reset_factors(self, subject):
        raise HTTPException(409, SECOND_STEP_AT_ORGANIZATION)

    def issue_reset(self, target, *, auth_email, wants_link, frontend_url):
        raise HTTPException(422, PASSWORDS_OFF)

    def self_service_link(self, target, *, auth_email, frontend_url):
        raise ProviderError("there are no passwords to reset here")

    def subject_for_delete(self, target, *, auth_email):
        return None

    # --- accounts: the admin command ---------------------------------------

    def invite(self, email, *, redirect_to=None):
        return None  # the admin command prints a setup link instead

    def send_recovery(self, email, *, redirect_to=None):
        raise ProviderError("there are no passwords here; use `recover setup-link`")

    def recovery_link(self, email, *, redirect_to=None):
        raise ProviderError("there are no passwords here; use `recover setup-link`")

    def clear_factors(self, subject):
        raise ProviderError("two-step sign-in is managed by your organization's sign-in system")

    def factor_count(self, subject):
        return "managed by your organization's sign-in system"


class _NoSecondStep(Exception):
    pass


class _Guest(Exception):
    pass


class _NoAuthTime(Exception):
    pass
