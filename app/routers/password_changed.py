"""A person who sets their own password does it directly with the sign-in
service (from the web app), so the API is not told by that call, and every
other session the account has open would stay alive. The app calls this route
right after a successful change.

`POST /me/password-changed`, no body, any signed-in account that has cleared
the second factor (`require_verified_user`; a password-only session is 403
`mfa_required` while multi-factor is enforced):

0. Proof of a real change: the API asks the sign-in
   provider who the caller is (`caller_account`; for Supabase `GET
   {SUPABASE_URL}/auth/v1/user` with the caller's own bearer and the project
   `apikey`) and requires that account --
   the same subject as the token -- to have been updated within the last
   `PROOF_WINDOW`. Not proven: 403 `NOT_PROVEN`, no cut-off, one log line and
   the audit row `user.password_changed_refused`. The service unreachable (or
   answering 5xx): 503 `SERVICE_UNREACHABLE`, nothing changed, one log line. A
   stolen token alone therefore cannot mark itself kept or sign the real person
   out.
1. The API cut-off: `sessions_valid_from` is set to now and the CALLING session
   (the token's `session_id`) is kept in `sessions_kept_session`, in the same
   commit as the audit row. The account row is re-read under a row lock and the
   caller checked again on the locked row: a Master's
   sign-out-everywhere that committed while this request was in flight answers
   401 here, and one that commits after it waits for this commit and then
   clears the kept session (`app/models.py` writes the clear explicitly). Every
   other session -- older or newer than the calling one, and anything
   refreshed from it -- is refused on its next request (`app/auth.py`
   `_usable_account`); the caller stays signed in.
2. Then, best effort, the caller's other sessions are also ended at the sign-in
   provider (`end_session`, scope `others`; for Supabase
   `POST {SUPABASE_URL}/auth/v1/logout?scope=others`) with the caller's
   own bearer and the project `apikey`, which keeps the calling session. A
   failure never fails the
   request and logs one line, never the token or the key.

The three other-user revocations (`app/routers/users.py` sign-out-everywhere,
MFA reset, Master-issued reset) stay on the API cut-off alone: the sign-in
service has no admin call that ends another person's sessions.

A session the cut-off already refuses cannot reach this route (the signed-in
dependency answers 401 first), so it cannot be used to revive itself.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from .. import audit, auth, auth_provider
from ..auth import require_verified_user, token_session_id, token_signed_in_at
from ..db import get_db
from ..models import User

logger = logging.getLogger(__name__)

ROUTE = "/me/password-changed"
EVENT = "user.password_changed"
REFUSED_EVENT = "user.password_changed_refused"
SERVICE_TIMEOUT_SECONDS = 5
# How recent the sign-in service's `updated_at` must be for the change to count as proven. The app calls
# this route right after `updateUser` succeeds, so seconds is the normal case.
PROOF_WINDOW = timedelta(minutes=10)
# The sign-in service's clock and this API's may differ by a little; a stamp this far in the future still counts.
PROOF_CLOCK_SKEW = timedelta(minutes=1)

NOT_PROVEN = ("We could not confirm a recent password change on this account, so no other session was "
              "signed out.")
SERVICE_UNREACHABLE = ("The sign-in service could not be reached to confirm the password change. Other "
                       "sessions were not signed out; try again in a minute.")

# The three answers `prove_recent_change` gives.
PROVEN = "proven"
NOT_RECENT = "not_proven"
UNREACHABLE = "unreachable"


def _verified_claims(request: Request) -> dict | None:
    """The claims of the token this request was verified with (stashed by the provider's `claims_for`); None in
    dev mode, where no token is verified."""
    stashed = getattr(request.state, "verified_token", None)
    if isinstance(stashed, tuple) and len(stashed) == 2 and isinstance(stashed[1], dict):
        return stashed[1]
    return None


def _calling_session_id(request: Request) -> str | None:
    """The `session_id` of the token this request was verified with; None in dev mode. The provider's own
    reading of it when the signed-in dependency left one (an OpenID Connect token's `sid`, app/auth.py)."""
    stated = getattr(request.state, "session_id", None)
    if isinstance(stated, str) and stated:
        return stated
    claims = _verified_claims(request)
    if claims is None:
        return None
    value = token_session_id(claims)
    return value if isinstance(value, str) and value else None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def prove_recent_change(authorization: str | None, subject: str | None) -> str:
    """Ask the sign-in provider, as the caller, whether the caller's account changed within
    `PROOF_WINDOW`. PROVEN, NOT_RECENT or UNREACHABLE; never raises; the token and the key never reach
    a log line.

    With no sign-in service configured there is nothing to ask: the development sign-in (SQLite only,
    app/auth_provider/dev.py) proceeds, anything else is UNREACHABLE (fails closed)."""
    provider = auth_provider.current()
    try:
        body = provider.caller_account(authorization)
    except auth_provider.ProviderNotConfigured:
        return PROVEN if provider.is_development else UNREACHABLE
    except auth_provider.ProviderNoCredential:
        return NOT_RECENT
    except auth_provider.ProviderUnreachable as exc:
        logger.warning("password change: sign-in service unreachable for the proof (%s)", exc)
        return UNREACHABLE
    except auth_provider.ProviderRefused as exc:
        logger.warning("password change refused: the sign-in service did not confirm the caller (%s)", exc)
        return NOT_RECENT
    if not isinstance(body, dict) or (subject is not None and body.get("id") != subject):
        logger.warning("password change refused: the sign-in service answered for a different or no account")
        return NOT_RECENT
    updated = _parse_time(body.get("updated_at"))
    now = datetime.now(timezone.utc)
    if updated is None or not (now - PROOF_WINDOW <= updated <= now + PROOF_CLOCK_SKEW):
        logger.warning("password change refused: no password change on this account in the last %d minutes",
                       int(PROOF_WINDOW.total_seconds() // 60))
        return NOT_RECENT
    return PROVEN


def end_other_service_sessions(authorization: str | None) -> bool:
    """Best effort: end the caller's other sessions at the sign-in provider with the
    caller's own credential, keeping the calling one. Never raises; True when the
    provider accepted. The token and the key never reach a log line."""
    try:
        return auth_provider.current().end_session(authorization, "others")
    except auth_provider.ProviderError as exc:  # never fail the request on this
        logger.warning("password change: sign-in service did not end other sessions (%s)", exc)
        return False


def _locked_and_still_usable(db: Session, user: User, claims: dict | None) -> User:
    """The caller's row, re-read under a row lock, and the caller checked again on it: a cut-off that
    committed after the signed-in check but before this lock refuses the caller here (401), so this
    request can never write a kept session over it."""
    locked = (db.query(User).filter(User.id == user.id)
              .populate_existing().with_for_update().one())
    if claims is None:
        return auth._usable_account(locked, None)
    return auth._usable_account(locked, claims.get("iat"), token_signed_in_at(claims), token_session_id(claims))


# Mounted in app/main.py (`app.add_api_route`, POST, 204), beside GET and PATCH /me.
#
# `require_verified_user`, not `get_current_user`. A password-only (aal1) session could bump the account's
# `updated_at` with a harmless profile write at the sign-in service and then call this route, which would sign the
# real person out everywhere -- against the rule in app/user_sessions.py that a password alone can never do that.
# With multi-factor enforced, only a session that cleared the second factor gets here (403 `mfa_required`
# otherwise, nothing changed).
def password_changed(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
) -> Response:
    if auth_provider.current().uses_setup_links:
        # No passwords here (AUTH_PROVIDER=oidc): a plain answer, nothing changed.
        raise HTTPException(409, {"code": "no_passwords",
                                  "message": "This installation has no passwords; nothing was changed."})
    authorization = request.headers.get("authorization")
    claims = _verified_claims(request)
    # Asked before the row lock is taken, so no lock is ever held across a network call.
    proof = prove_recent_change(authorization, claims.get("sub") if claims else None)
    if proof == UNREACHABLE:
        raise HTTPException(503, SERVICE_UNREACHABLE)
    if proof != PROVEN:
        audit.record(db, user, REFUSED_EVENT, subject_id=user.id, username=user.username)
        db.commit()
        raise HTTPException(403, NOT_PROVEN)
    user = _locked_and_still_usable(db, user, claims)
    user.sessions_valid_from = datetime.now(timezone.utc)
    # After the cut-off: setting the cut-off clears any earlier kept session.
    user.sessions_kept_session = _calling_session_id(request)
    audit.record(db, user, EVENT, subject_id=user.id, username=user.username)
    db.commit()
    end_other_service_sessions(authorization)
    return Response(status_code=204)
