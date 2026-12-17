"""The sign-in provider interface: what every provider gives the API.

A provider owns three jobs, and only these:

1. **Who is calling.** `authenticate` turns a request's credentials into an
   `Identity` (subject, sign-in address, assurance level, sign-in methods,
   session id, times). The API then finds the local account and applies its
   own rules (roles, disabled accounts, revocation, sessions, second factor);
   none of those live in a provider.
2. **The caller's own session at the provider.** Ending it on sign-out
   (`end_session`) and asking who the caller is (`caller_account`, used to
   confirm a password change).
3. **Accounts.** What the users routes and the admin command ask of the
   sign-in service: create an account, issue a setup or recovery link or a
   temporary password, move a sign-in name, clear second factors, look an
   account up, delete it.

Tokens a sign-in service issued after an outside identity provider vouched
for the person (Supabase's `oauth`, `id_token`, `sso/saml` sign-in methods)
are refused here, once, for every provider (`refuse_outside_identity`): such
a token never names a rule for linking that identity to an account. The
OpenID Connect provider (`oidc.py`) is the identity system itself, checked
directly, and links an identity to an account only through a single-use
setup link (app/sign_in_links.py).
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status

# The assurance levels a token can carry: a password only, or a password and
# a second factor.
AAL_PASSWORD_ONLY = "aal1"
AAL_MULTI_FACTOR = "aal2"

# The refusal a token gets when its session was signed out, or when its
# sign-in time cannot be read.
SESSION_SIGNED_OUT = "This session was signed out. Please sign in again."

# Sign-in methods that mean an outside identity provider vouched for the
# person (`amr` entries, in any position).
OUTSIDE_IDENTITY_METHODS = ("oauth", "id_token", "sso/saml")
PROVIDER_SIGN_IN_REFUSED = "provider_sign_in_refused"


class ProviderError(Exception):
    """The provider refused, or could not be reached. `str(exc)` is safe to
    show an administrator: it never holds a secret, a token or a link."""


class ProviderUnreachable(ProviderError):
    """The provider could not be reached, or answered with a server error."""


class ProviderRefused(ProviderError):
    """The provider answered, and said no."""


class ProviderNoCredential(ProviderRefused):
    """The call needs the caller's own credential, and the request carried none."""


class ProviderNotConfigured(ProviderError):
    """This provider has no service to ask for this (no address configured)."""


class ProviderConfigError(Exception):
    """The settings name no usable provider. `str(exc)` is one plain sentence
    saying what to set."""


# ---------------------------------------------------------------------------
# Reading the sign-in times a token carries.
# ---------------------------------------------------------------------------


def _amr_time(value, refusal: str) -> datetime:
    """One `amr` timestamp as a datetime. Whole Unix seconds; a signed token
    carrying anything else (a string, null, a boolean, a value past the
    calendar's end) is refused with `refusal` (401) -- never read as "no
    time", which would quietly skip the revocation check on it, and never
    left to raise TypeError/OverflowError into a 500."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, refusal)
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, refusal) from None


def token_signed_in_at(claims: dict, refusal: str = SESSION_SIGNED_OUT) -> datetime | None:
    """The earliest `amr` timestamp -- the password sign-in that started the
    session. A later code, a later-enrolled factor, or a password change
    inside the session cannot move it.

    Every timestamp is checked, not only the earliest: a malformed one
    anywhere in `amr` refuses the token with `refusal` (the same 401 as a
    revoked session)."""
    entries = [e for e in (claims.get("amr") or []) if isinstance(e, dict) and "timestamp" in e]
    if not entries:
        return None
    return min(_amr_time(e["timestamp"], refusal) for e in entries)


def token_totp_at(claims: dict) -> datetime | None:
    """The most recent `totp` entry's timestamp -- the code that opened or
    last extended a session."""
    entries = [
        e for e in (claims.get("amr") or [])
        if isinstance(e, dict) and e.get("method") == "totp" and "timestamp" in e
    ]
    if not entries:
        return None
    return max(_amr_time(e["timestamp"], "signed_out") for e in entries)


def token_session_id(claims: dict) -> str | None:
    return claims.get("session_id")


class Identity:
    """Who a request is, as the provider vouches for it.

    From a verified token (`claims` set), every field is read from the claims
    when asked, so a malformed sign-in time refuses the request only at the
    point the API reads it (after the account lookup, as before). From the
    development header (`claims` None), only the address and the assurance
    level are known."""

    def __init__(self, *, subject: str | None, email: str | None, claims: dict | None = None,
                 aal: str | None = None):
        self.subject = subject
        self.email = email
        self.claims = claims
        self._aal = aal

    @property
    def from_token(self) -> bool:
        return self.claims is not None

    @property
    def aal(self) -> str:
        if self.claims is not None:
            return self.claims.get("aal", AAL_PASSWORD_ONLY)
        return self._aal or AAL_MULTI_FACTOR

    @property
    def methods(self) -> tuple[str, ...]:
        """The sign-in methods the token names (`amr`), in order."""
        if self.claims is None:
            return ()
        return tuple(e.get("method") for e in (self.claims.get("amr") or [])
                     if isinstance(e, dict) and isinstance(e.get("method"), str))

    # Whether the session's 12 hours (app/user_sessions.py) may count from the token's own sign-in time. True here
    # (Supabase's `amr` time, which a refresh carries forward); an OpenID Connect token's `auth_time` can be days
    # old under single sign-on, so that provider counts from when this API first saw the session.
    session_clock_from_token = True

    @property
    def session_id(self) -> str | None:
        return token_session_id(self.claims) if self.claims is not None else None

    @property
    def signed_in_at(self) -> datetime | None:
        """The password sign-in's time; raises 401 on a malformed one."""
        return token_signed_in_at(self.claims) if self.claims is not None else None

    @property
    def second_factor_at(self) -> datetime | None:
        return token_totp_at(self.claims) if self.claims is not None else None

    @property
    def issued_at(self) -> int | None:
        return self.claims.get("iat") if self.claims is not None else None

    @property
    def expires_at(self) -> int | None:
        return self.claims.get("exp") if self.claims is not None else None


def refuse_outside_identity(identity: Identity) -> None:
    """403 `provider_sign_in_refused` for a sign-in an outside identity
    provider vouched for. The one place this rule lives; every provider's
    `authenticate` passes through it."""
    if any(method in OUTSIDE_IDENTITY_METHODS for method in identity.methods):
        raise HTTPException(status.HTTP_403_FORBIDDEN, PROVIDER_SIGN_IN_REFUSED)


class AuthProvider:
    """The interface. A new provider subclasses this and implements the
    methods below; `app/auth_provider/select.py` gives it a name for the
    `AUTH_PROVIDER` setting.

    Methods used by the API's routes raise `fastapi.HTTPException` with fixed
    words a person can read (never the service's own text); methods used by
    the admin command raise `ProviderError`."""

    #: The value of `AUTH_PROVIDER` that selects this provider.
    key = ""
    #: How the admin command names it in a sentence.
    name = "provider"
    #: Whether the provider mails people itself (invites, password recovery).
    sends_mail = False
    #: Whether requests carry a signed token this provider verifies.
    verifies_tokens = False
    #: Local development only: no password, mailbox or second factor exists.
    is_development = False
    #: Whether the provider keeps passwords the admin command can reset.
    has_passwords = True
    #: Whether a first sign-in may claim a legacy account by its sign-in
    #: address (the one-time bind in app/auth.py). Never for an outside
    #: identity system: there, only a setup link links an account.
    binds_by_email = True
    #: Whether people are added and recovered with single-use setup links
    #: (app/sign_in_links.py) instead of passwords.
    uses_setup_links = False
    #: Whether the second step is the identity system's own, checked on the
    #: token by the provider (the app's authenticator screens do not appear).
    second_step_at_provider = False

    # --- who is calling ----------------------------------------------------

    def authenticate(self, request, *, authorization: str | None, dev_email: str | None = None,
                     dev_aal: str | None = None) -> Identity:
        """The caller's identity, or an HTTPException (401 for no or a bad
        credential, 403 for an outside identity provider's sign-in)."""
        identity = self._identify(request, authorization=authorization, dev_email=dev_email, dev_aal=dev_aal)
        refuse_outside_identity(identity)
        return identity

    def _identify(self, request, *, authorization, dev_email, dev_aal) -> Identity:
        raise NotImplementedError

    def verify_token(self, token: str, *, log_refusal: bool = True) -> dict:
        """The token's verified claims; HTTPException 401 when refused."""
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")

    # --- the caller's own session at the provider --------------------------

    def end_session(self, authorization: str | None, scope: str = "local") -> bool:
        """End the calling session (`local`), the caller's other sessions
        (`others`) or all of them (`global`) at the provider, with the caller's
        own credential. False when there is nothing to end there; True when the
        provider accepted; raises ProviderError when it did not."""
        return False

    def caller_account(self, authorization: str | None) -> dict | None:
        """The provider's record of the caller (asked as the caller), or None
        when the answer is not an object. Raises ProviderNotConfigured (no
        service to ask, checked first), ProviderNoCredential, ProviderUnreachable
        or ProviderRefused."""
        raise ProviderNotConfigured("no sign-in service is configured")

    # --- accounts: the users routes ----------------------------------------

    def provision(self, auth_email: str, provisioning: str, *, db=None,
                  frontend_url: str = "") -> tuple[str | None, str | None, str | None]:
        """Create the sign-in account for a new person: (subject, temporary
        password, setup link); one of the last two is set, per
        `provisioning` ("password" or "link")."""
        raise NotImplementedError

    def invite_account(self, email: str, *, db=None) -> str | None:
        """Create the account and have the provider mail its invite; the new
        subject when known."""
        raise NotImplementedError

    def release_unclaimed(self, db, subject: str | None) -> None:
        """After a refused insert: remove the account this request created,
        unless a local row claims it. Never raises."""

    def move_sign_in_name(self, target, new_auth_email: str) -> str | None:
        """Point `target`'s sign-in account at `new_auth_email` before the
        local rename; the subject to keep on the row, or None for no change."""
        raise NotImplementedError

    def reset_factors(self, subject: str) -> int:
        """Remove every enrolled second factor; how many were removed."""
        raise NotImplementedError

    def issue_reset(self, target, *, auth_email: str, wants_link: bool,
                    frontend_url: str) -> tuple[str | None, str | None]:
        """A Master's reset for `target`: (setup link, temporary password)."""
        raise NotImplementedError

    def self_service_link(self, target, *, auth_email: str, frontend_url: str) -> str:
        """The link a forgot-password request mails. Raises on failure."""
        raise NotImplementedError

    def subject_for_delete(self, target, *, auth_email: str) -> str | None:
        """The sign-in account to remove after `target`'s row is deleted."""
        return None

    def delete_account(self, subject: str) -> bool:
        """Remove one sign-in account; True when it is gone. Never raises."""
        return True

    # --- accounts: the admin command ---------------------------------------

    def invite(self, email: str, *, redirect_to: str | None = None) -> str | None:
        raise NotImplementedError

    def send_recovery(self, email: str, *, redirect_to: str | None = None) -> None:
        raise NotImplementedError

    def recovery_link(self, email: str, *, redirect_to: str | None = None) -> str:
        raise NotImplementedError

    def clear_factors(self, subject: str | None) -> int:
        raise NotImplementedError

    def factor_count(self, subject: str | None) -> str:
        raise NotImplementedError
