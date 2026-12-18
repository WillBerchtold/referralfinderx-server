"""
Auth: asks the configured sign-in provider (`app/auth_provider/`, chosen by
`AUTH_PROVIDER`) who a request is, maps that identity to a local User row with
a role (lite/staff/steward/owner), and applies this API's own rules: disabled
accounts, session revocation, the server's session limits, and the second
factor. The provider owns passwords, links and its own sessions; this layer
does authorization locally.

The provider is selected once, when this module is imported, and the API
refuses to start when the settings name none it can use (docs/auth-providers.md).
"""
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import func, update
from sqlalchemy.orm import Session

from . import auth_provider, user_sessions
from .auth_provider import (  # noqa: F401 -- re-exported: the routes and tests read them here
    AAL_MULTI_FACTOR,
    AAL_PASSWORD_ONLY,
    PROVIDER_SIGN_IN_REFUSED,
    SESSION_SIGNED_OUT,
    dev_mode_boot_refusal,
    token_session_id,
    token_signed_in_at,
    token_totp_at,
)
from .db import get_db
from .engine_user import is_engine_username
from .models import Role, User

logger = logging.getLogger(__name__)

# Whether a second factor is required to use the API. Off by default, and that
# default is the whole point: the capability ships first, everyone enrolls, and
# only then is this switched on. Turning it on before people have enrolled locks
# out the entire organization at once, including whoever would have to fix it.
#
# It is read from the environment rather than compiled in so the switch is one
# dashboard change on the API service, with no deploy of either repository --
# and so it can be switched back just as fast if enrollment turns out to be
# incomplete. GET /me reports it, which is how the client knows to show the
# enrollment screen without needing its own copy of the setting.
MFA_ENFORCED = os.environ.get("MFA_ENFORCED") == "1"

# Tolerance when comparing a token's issued-at against a revocation cutoff. See
# _usable_account -- the two values come from different machines' clocks, and
# without this a fast clock on whatever performed the revocation locks the
# account out of signing back in.
REVOCATION_LEEWAY = timedelta(seconds=60)
# How recent the password sign-in must be for a change that redirects account mail (the contact email, where
# recovery links go). A session older than this signs in again first.
RECENT_SIGN_IN = timedelta(minutes=10)
# A reserved sign-in address domain. A legacy `users` row is never claimed under it by the one-time email bind in
# `get_current_user`.
OPERATOR_EMAIL_DOMAIN = "@operators.referralfinderx.internal"

# Refuse to even boot rather than risk a header-trusting sign-in through config
# drift: AUTH_DEV_MODE=1 beside a real database or on a hosted service is a
# complete authentication bypass, whichever provider the settings name.
_dev_mode_refusal = dev_mode_boot_refusal(os.environ) if os.environ.get("AUTH_DEV_MODE") == "1" else None
if _dev_mode_refusal is not None:
    raise RuntimeError(
        f"AUTH_DEV_MODE=1 is set with {_dev_mode_refusal}. Refusing to start: "
        "this combination is a complete authentication bypass. AUTH_DEV_MODE must "
        "never be set outside local development."
    )

try:
    auth_provider.configure(os.environ)
except auth_provider.ProviderConfigError as exc:
    raise RuntimeError(f"Refusing to start: {exc}") from None


# Comparison order only -- never stored, so renumbering is free. `lite` sits
# below `staff`, so `require_role(Role.staff)` is a real check that a Lite
# account fails. Endpoints that only mean "signed in" say
# `require_role(Role.lite)` instead.
ROLE_RANK = {Role.lite: 0, Role.staff: 1, Role.steward: 2, Role.owner: 3}

def _header_str(value: object) -> str | None:
    """Normalizes a FastAPI `Header(...)`-declared parameter to `None` when
    absent. FastAPI's own dependency resolution always hands a real string or
    `None` here, but several existing tests (`tests/test_auth_hardening.py`)
    call `get_current_user` directly as a plain function, supplying only the
    keyword arguments they care about -- any parameter they omit keeps its
    declared default, which is the `Header(...)` sentinel object itself, not
    `None`. That object is truthy, so an unguarded `if x_header:` treats every
    such call as if the header were sent. This is the one place that
    difference is absorbed, for every header this module reads outside
    FastAPI's own call path."""
    return value if isinstance(value, str) and value else None


def _usable_account(user: User, issued_at: int | None, signed_in_at: datetime | None = None,
                    session_id: str | None = None) -> User:
    """Refuse a disabled account, or a session issued before it was revoked.

    Both checks are pure comparisons against columns on a row that has already
    been loaded to resolve the account's role, so neither costs a query and
    neither adds measurable latency to a request.

    The revocation check is what makes signing out mean something. The access
    token is a stateless JWT with an hour's life: signing out breaks the refresh
    chain, but the token already in the browser keeps working until it expires.
    Comparing its `iat` against the account's revocation mark ends that session
    on its very next request instead.

    `iat` alone is not enough: the API cannot
    break the Supabase refresh chain for someone else's account -- GoTrue has
    no admin route that ends a user's sessions -- and a refresh mints a new
    access token, with a new `iat`, from the same old session. So the token is
    also refused when its session was signed into before the cutoff:
    `signed_in_at` is the earliest `amr` timestamp (`token_signed_in_at`).
    GoTrue builds `amr` from the claims stored on the session itself, so a
    refresh carries the original sign-in time forward unchanged and cannot
    move it past the cutoff. Supabase issues no `auth_time` claim; the
    `session_id` claim is stable too, but it is an opaque id and the API has
    no list of which ids an account holds, so "every session older than this
    moment" cannot be expressed with it.
    """
    if user.disabled_at is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This account has been disabled")

    # An account with an expiry date stops working at its expiry minute, on
    # every route including /me, whatever the browser does. Null means the
    # account never expires. The refusal's code, `demo_expired`, is the one
    # the web app reads.
    expires_at = user.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= expires_at:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "demo_expired")

    cutoff = user.sessions_valid_from
    # The one session a person's own password change kept
    # (`sessions_kept_session`, written with the cut-off by POST
    # /me/password-changed and cleared by any later cut-off) is not refused by
    # it. Matched on the token's `session_id`, which a refresh carries forward
    # unchanged; a token without one is never spared.
    kept = getattr(user, "sessions_kept_session", None)
    if kept and session_id and session_id == kept:
        cutoff = None
    if cutoff is not None and issued_at is not None:
        # SQLite hands back naive datetimes even for timezone-aware columns, so
        # normalize before comparing or this raises instead of deciding.
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        # The two sides of this comparison come from different clocks: `iat` is
        # stamped by Supabase, the cutoff by whatever wrote it -- this API, or a
        # run of the server's admin command. If the writing clock runs even slightly
        # fast, a token issued *after* the revocation looks older than it and is
        # refused, and the account cannot sign in again until real time catches
        # up. That is a lockout with no error anyone can act on, and for a sole
        # Master it takes the organization with it.
        #
        # The leeway costs a token issued in the final seconds before a
        # revocation staying usable. That token was already good for up to an
        # hour, so the trade is a marginal loss of precision against a total
        # loss of access.
        issued = datetime.fromtimestamp(issued_at, timezone.utc)
        if any(ts + REVOCATION_LEEWAY < cutoff for ts in (issued, signed_in_at) if ts is not None):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, SESSION_SIGNED_OUT)
    return user


def _account(db: Session, *, subject: str | None = None, dev_email: str | None = None):
    """The `users` row or None: the lookup by subject (a real token) or by the dev email."""
    by = User.auth_subject == subject if dev_email is None else User.email == dev_email
    return db.query(User).filter(by).first()


def _full_sign_in(request: Request, db: Session, user: User) -> bool:
    """Whether this request is a finished sign-in,
    by `require_verified_user`'s own rule: the second factor cleared (aal2), or
    an account that is not asked for one (enforcement off).
    The aal1 `GET /me` an invite or setup link makes, before the password and
    the authenticator are done, is not one."""
    return _second_factor_done(request) or not MFA_ENFORCED


def _stamp_first_sign_in(db: Session, user: User, request: Request) -> User:
    """`users.first_signed_in_at`, set once, on the
    two clinic sign-in paths only (the verified token and the dev header), and
    only after the account checks have let it in, and only on a full
    sign-in (`_full_sign_in`: aal2, after the MFA check), never on the aal1
    request an invite link makes. One guarded UPDATE (`WHERE
    first_signed_in_at IS NULL`, so a race or a second request never moves it),
    run only while the loaded row reads null, so an account that has signed in
    before costs no statement. It runs on its own short transaction on the same
    database, never committing or expiring the request's session. A failed
    stamp is logged by its class only and the sign-in goes on."""
    if user.first_signed_in_at is not None:
        return user
    if not _full_sign_in(request, db, user):
        return user
    table = User.__table__
    try:
        with db.get_bind().begin() as conn:
            # The ignore below: the session is bound to an Engine, so get_bind() has begin().
            conn.execute(update(table).where(table.c.id == user.id, table.c.first_signed_in_at.is_(None))  # type: ignore[union-attr]
                         .values(first_signed_in_at=func.now()))
    except Exception as exc:  # noqa: BLE001 -- never fail a sign-in on the stamp
        logger.warning("first sign-in stamp not written (%s)", type(exc).__name__)
    return user


def _second_factor_done(request: Request) -> bool:
    """The request's second factor passed: the token's aal2."""
    return getattr(request.state, "aal", AAL_PASSWORD_ONLY) == AAL_MULTI_FACTOR


def get_current_user(
    request: Request,
    authorization: str = Header(default=None),
    x_dev_user_email: str = Header(default=None, alias="X-Dev-User-Email"),
    x_dev_aal: str = Header(default=None, alias="X-Dev-AAL"),
    db: Session = Depends(get_db),
) -> User:
    # The provider answers who this is (401 for no or a bad credential; 403
    # `provider_sign_in_refused` for an outside identity provider's sign-in,
    # before any account is looked up, so it can never reach the legacy
    # email bind below).
    identity = auth_provider.current().authenticate(
        request, authorization=_header_str(authorization),
        dev_email=_header_str(x_dev_user_email), dev_aal=_header_str(x_dev_aal))
    if identity.from_token:
        subject, auth_email = identity.subject, identity.email
        user = _account(db, subject=subject)
        if (user is None and auth_email and auth_provider.current().binds_by_email
                and not auth_email.lower().endswith(OPERATOR_EMAIL_DOMAIN)):
            # auth_email is the provider's actual identity for this account (real
            # or synthetic) -- not the optional contact `email` field, which
            # may be unset or differ. Legacy accounts pre-dating auth_subject
            # being captured at creation land here on first login.
            #
            # `auth_subject IS NULL` is what keeps this a one-time claim rather
            # than a rebinding. Without it, any login whose email matched an
            # account that already had a subject would reassign that account to
            # the new identity -- and because username logins use a synthetic
            # domain (users.referralfinderx.internal) that receives no
            # verification mail, an attacker who could register such an address
            # would inherit the matching account and its role. Self-signup is
            # disabled at the sign-in service, but that is a dashboard setting;
            # this filter is the part that lives in the code.
            #
            # The domain exclusion above is identity separation: an address
            # under the reserved operator domain is never claimable as a
            # legacy `users` row.
            user = (
                db.query(User)
                .filter(User.auth_email == auth_email, User.auth_subject.is_(None))
                .first()
            )
            if user:
                user.auth_subject = subject
                db.commit()
        if user is not None and is_engine_username(user.username):
            # Defense in depth: the data hygiene engine's account (app/engine_user.py)
            # never signs in, even if its disabled mark were cleared and a login attached.
            raise HTTPException(status.HTTP_403_FORBIDDEN, "engine_identity")
        if user is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No account provisioned for this login")
        # Stashed rather than returned, because this function's contract is "the
        # account", and every caller wants that. `require_verified_user` below
        # is the one that cares how strongly the account was authenticated, and
        # reading it here means the token is verified once per request rather
        # than twice.
        request.state.aal = identity.aal
        signed_in_at = identity.signed_in_at
        # The server's limits key on the token's `session_id` (sign-out, idle)
        # and its sign-in time (the 12 hours). A token without either could not
        # be signed out or timed out, so it is refused rather than let through
        # unlimited.
        if not identity.session_id or signed_in_at is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, SESSION_SIGNED_OUT)
        # The password sign-in's time, for the routes that need a recent one (PATCH /me's email).
        request.state.signed_in_at = signed_in_at
        # The session as the provider reads it, for sign-out (app/routers/sign_out.py).
        request.state.session_id = identity.session_id
        user = _usable_account(user, identity.issued_at, signed_in_at, identity.session_id)
        # One computer and one phone per person (app/user_sessions.py), ordered
        # by when the sign-in was finished (the second factor, else the
        # password), and the server's own limits -- Sign out, 12 hours from the
        # password sign-in, 60 minutes without a request (`CLINIC_SESSION_*`)
        # -- whatever the sign-in service is set to.
        # An OpenID Connect session's 12 hours and its order count from when this API first saw it: its token's
        # `auth_time` can be days old under single sign-on (`session_clock_from_token`).
        from_token = getattr(identity, "session_clock_from_token", True)
        user_sessions.check(db, request, user, identity.session_id,
                            (identity.second_factor_at or signed_in_at) if from_token else None,
                            lambda: _full_sign_in(request, db, user),
                            password_signed_in_at=signed_in_at if from_token else None)
        return _stamp_first_sign_in(db, user, request)

    user = _account(db, dev_email=identity.email)
    if user is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"No dev user seeded for {identity.email}")
    if is_engine_username(user.username):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "engine_identity")
    request.state.aal = identity.aal
    return _stamp_first_sign_in(db, _usable_account(user, None), request)


def require_verified_user(request: Request, user: User = Depends(get_current_user)) -> User:
    """The signed-in account, having actually cleared multi-factor.

    This is the dependency almost everything should use. `get_current_user` is
    deliberately weaker and is reserved for GET /me, which has to stay reachable
    at aal1 -- the client cannot render the enrollment screen if the call that
    tells it who it is refuses to answer. /me exposes the caller's own profile
    and nothing else, so allowing it before the second factor costs nothing.

    Enforced here rather than in the interface for the same reason the role
    checks are: a hidden button is not an access control. A session that stopped
    at a password is refused whatever the browser chooses to show.

    The detail string is machine-readable on purpose. The client has to tell
    "you need to finish signing in" apart from "your account cannot do this",
    and a prose message is not something it can branch on.
    """
    if not MFA_ENFORCED:
        return user
    if not _second_factor_done(request):
        # Marked on the request so the probe counter in app/main.py can tell
        # this refusal apart from the others it watches. This one is a signed-in
        # person being asked to finish signing in -- the ordinary state of every
        # account on the day enforcement is switched on, and every request from
        # an un-enrolled account until they enroll. Counting it would alert Master
        # about the rollout instead of about a probe.
        #
        # `request.state` is backed by the ASGI scope, which the middleware and
        # the endpoint share, so a flag set here is readable there.
        request.state.mfa_challenge = True
        raise HTTPException(status.HTTP_403_FORBIDDEN, "mfa_required")
    return user


def require_role(min_role: Role):
    """The comparison is the person's acting
    role -- their granted role capped by their teams' ceilings -- through
    `teams_access.role_at_least`, the one chokepoint. The refusal names the cause ("You act as Basic because your teams go up
    to Basic")."""
    from . import teams_access  # local: teams_access imports models only

    def dependency(user: User = Depends(require_verified_user), db: Session = Depends(get_db)) -> User:
        if not teams_access.role_at_least(db, user, min_role):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                teams_access.refusal_message(db, user, min_role),
            )
        return user
    return dependency
