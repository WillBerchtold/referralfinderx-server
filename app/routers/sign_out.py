"""Sign out ends the session on the server (OWASP ASVS V3.3.1).

Forgetting the session in the browser alone (the sign-in service's `scope: 'local'`) would leave the access token
accepted until it expires. The app calls this route when someone presses Sign out, before it clears its own copy.

`POST /me/sign-out`, no body, any signed-in clinic account (a person who has typed the password but not yet the
code included).

1. The caller's own session -- the token's `session_id`, which a refresh keeps -- is ended in `user_sessions`
   (`end_reason = 'signed_out'`; app/user_sessions.py `sign_out`). Every later request with that session's token,
   refreshed or not, answers 401 {code: signed_out, message}. The person's other sessions are not touched.
   The write failing answers 503 `NOT_ENDED`, so the app never reports a sign-out that did not happen.
2. Then, best effort, the same session is ended at the sign-in provider (`end_session`, scope `local`; for
   Supabase `POST {SUPABASE_URL}/auth/v1/logout?scope=local` with the caller's own bearer, which revokes that
   session's refresh token). A failure never fails
   the request and logs one line, never the token or the key.

Dev mode has no session id: nothing to end on the server, 204.

`POST /me/sign-out-everywhere`, no body, any signed-in clinic account, ends every session of the
calling account, this one included:

1. The account's cut-off (`sessions_valid_from`) moves to now and `user.signed_out_everywhere` is recorded, in one
   commit: every token issued before it answers 401 on its next request (auth.py). The write failing answers 503
   `NOT_ENDED_EVERYWHERE`, so the app never reports a sign-out that did not happen.
2. Every live `user_sessions` row of the account ends with `signed_out` (app/user_sessions.py
   `sign_out_everywhere`), so a token inside the cut-off's leeway is refused too.
3. Then, best effort, the sign-in service ends every session of the account (`scope=global`, the caller's own
   bearer).

A Master signing someone else out is `POST /users/{id}/sign-out-everywhere`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from sqlalchemy.exc import SQLAlchemyError

from .. import audit, auth_provider, engine_user, user_sessions
from ..auth import get_current_user, require_verified_user
from ..db import get_db
from ..models import User
from .password_changed import _calling_session_id

logger = logging.getLogger(__name__)

ROUTE = "/me/sign-out"
ROUTE_EVERYWHERE = "/me/sign-out-everywhere"
SERVICE_TIMEOUT_SECONDS = 5
NOT_ENDED = "We could not sign this session out on the server. Please try again in a minute."
NOT_ENDED_EVERYWHERE = "We could not sign you out everywhere. Your devices are still signed in. Please try again in a minute."


def end_service_session(authorization: str | None, scope: str = "local") -> bool:
    """Best effort: end the calling session (`local`) or every session of the account (`global`) at the sign-in
    provider with the caller's own credential. Never raises; True when the provider accepted. The token and the key
    never reach a log line."""
    try:
        return auth_provider.current().end_session(authorization, "global" if scope == "global" else "local")
    except auth_provider.ProviderError as exc:  # never fail the sign-out on this
        logger.warning("sign-out: sign-in service did not end the session (%s)", exc)
        return False


# Mounted in app/main.py (`app.add_api_route`, POST, 204), beside GET and PATCH /me.
def sign_out(
    request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> Response:
    session_id = _calling_session_id(request)
    if session_id is not None and not user_sessions.sign_out(db, request, user, session_id):
        raise HTTPException(503, NOT_ENDED)
    end_service_session(request.headers.get("authorization"))
    return Response(status_code=204)


# Mounted in app/main.py (`app.add_api_route`, POST, 204), beside POST /me/sign-out.
# The second factor is required here (`require_verified_user`), unlike POST /me/sign-out:
# ending every device's session is a write on the whole account, so a password alone must not repeat it.
def sign_out_everywhere(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
) -> Response:
    if engine_user.is_engine_account(user):
        raise HTTPException(403, "engine_identity")
    try:
        user.sessions_valid_from = datetime.now(timezone.utc)
        audit.record(db, user, "user.signed_out_everywhere", subject_id=user.id, username=user.username)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, NOT_ENDED_EVERYWHERE)
    user_sessions.sign_out_everywhere(db, user)
    end_service_session(request.headers.get("authorization"), scope="global")
    return Response(status_code=204)
