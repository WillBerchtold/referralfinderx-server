"""Self-service password reset: POST /auth/forgot-password.

A Master can issue a reset from the Users page
(`POST /users/{id}/reset-password`). This is the public door beside it: a
person who is locked out types their username or email, passes the Turnstile
check, and -- if and only if the account is eligible and has a real mailbox --
receives the same one-time recovery link the Master's "email" reset sends,
through the same mailer.

Security properties, each with the code that holds it:

- **One answer.** Every accepted request gets 202 and the same sentence
  (NEUTRAL_MESSAGE), whether the account exists, is disabled, has no email,
  is a protected login, is cooling down, or was sent a link. The only other
  answers depend on the request alone, never on an account: 422 for a
  malformed body, 400 `captcha_failed` for a refused Turnstile token, 503
  `reset_unavailable` when the Turnstile secret is not configured, and 429
  from the per-IP bucket in app/main.py.
- **Timing carries nothing either.** The route does no account work at all:
  it checks the token, schedules `process_request` as a background task and
  answers. The lookup, the checks, Supabase's generate_link call and the mail
  all run after the response has gone, so a found account and a missing one
  answer in the same time (the Turnstile round trip, identical for both).
- **Who never gets a link:** the per-clinic support identity, disabled
  accounts, accounts not yet linked to Supabase, any row carrying an
  operator identity, and anything typed in the operators' or the synthetic
  sign-in domain.
- **Only a real mailbox.** The link goes to the account's contact `email`
  and nowhere else. An account with no contact email -- the username-only
  accounts whose sign-in identity is `{username}@users.referralfinderx.internal`
  -- has no mailbox, so nothing is sent; the log says so (by account id), and
  the sign-in screen tells such people to ask a Master.
- **Bounded three ways** besides the per-IP bucket (5 a minute, main.py):
  one link per account per ACCOUNT_COOLDOWN (15 minutes), ACCOUNT_DAILY_MAX
  (3) links per account per rolling day -- both read from the audit rows, so
  they survive a restart -- and DAILY_CAP links in total per UTC day, in
  memory.
- **The link is never logged or recorded.** The audit row
  `user.password_reset_requested` (actor = the account itself) records that a
  link was issued, never the link.
- **Two-step sign-in still applies.** The link only opens a password-only
  (aal1) session. The client asks an enrolled account for its code before it
  may choose a new password (the web app), Supabase itself refuses a password
  change from an aal1 session on an account with a verified factor, and with
  MFA_ENFORCED the API refuses every aal1 request (`require_verified_user`).
"""
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from .. import audit, auth_provider, emailer, turnstile
from ..auth import OPERATOR_EMAIL_DOMAIN
from ..db import get_db
from ..models import Organization, UsageEvent, User
from ..schemas import ForgotPasswordIn, ForgotPasswordOut
from . import users as users_router

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

PATH = "/auth/forgot-password"
EVENT = "user.password_reset_requested"
NEUTRAL_MESSAGE = "If that account exists, we've emailed a reset link."
PASSWORDS_OFF = ("This installation signs in with your organization's account, so there is no password to reset "
                 "here. Ask a Master for a new setup link.")

ACCOUNT_COOLDOWN = timedelta(minutes=15)
ACCOUNT_DAILY_MAX = 3
_ACCOUNT_WINDOW = timedelta(hours=24)


def _daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("SELF_SERVICE_RESET_DAILY_CAP", "100")))
    except ValueError:
        return 100


# The whole-service ceiling, per UTC day, on links actually sent. In memory:
# it resets on the date and on every restart.
_cap_day = ""
_cap_sent = 0
# One request is decided at a time, so two requests for the same account in
# the same instant cannot both read "no recent link" and both send. Held only
# around database work (see _decide_and_reserve), never a network call.
_decide_lock = threading.Lock()


def _cap_left() -> bool:
    global _cap_day, _cap_sent
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if today != _cap_day:
        _cap_day, _cap_sent = today, 0
    return _cap_sent < _daily_cap()


def _cap_spent() -> None:
    global _cap_sent
    _cap_sent += 1


def _reset_state_for_tests() -> None:
    global _cap_day, _cap_sent
    _cap_day, _cap_sent = "", 0


def _aware(value: datetime | None) -> datetime | None:
    """created_at comes back naive from SQLite and aware from PostgreSQL;
    both are UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _has_mailbox(email: str | None) -> bool:
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    if email.endswith(f"@{users_router.AUTH_EMAIL_DOMAIN}") or email.endswith(OPERATOR_EMAIL_DOMAIN):
        return False
    return True


def _find_account(db: Session, identifier: str) -> User | None:
    """Exactly one account by username or contact email (both are stored
    lowercase), or None. Two matches -- impossible under the unique indexes,
    but cheap to refuse -- is None, never a guess."""
    if "@" in identifier:
        # An address an account signs in with names THAT account, before any contact-email
        # match -- so a contact email set to someone else's sign-in address can never draw their recovery link
        # into another account. A contact-email match is used only when no account signs in with the address.
        rows = db.query(User).filter(func.lower(User.auth_email) == identifier).limit(2).all()
        if not rows:
            rows = db.query(User).filter(User.email == identifier).limit(2).all()
    else:
        rows = db.query(User).filter(User.username == identifier).limit(2).all()
    return rows[0] if len(rows) == 1 else None


def _ineligible(db: Session, target: User) -> str | None:
    """Why this account never gets a self-service link, or None. The same
    refusals the Master's reset route makes (routers/users.py), plus a
    disabled account."""
    if target.disabled_at is not None:
        return "disabled"
    if not target.auth_subject:
        return "not_linked"
    if not _has_mailbox(target.email):
        return "no_mailbox"
    return None


def _throttled(db: Session, target: User, now: datetime) -> str | None:
    """Per-account limits, read from this account's own audit rows."""
    recent = (
        db.query(UsageEvent.created_at)
        .filter(UsageEvent.user_id == target.id, UsageEvent.event_type == EVENT)
        .order_by(UsageEvent.id.desc())
        .limit(ACCOUNT_DAILY_MAX + 1)
        .all()
    )
    stamps = [s for s in (_aware(row[0]) for row in recent) if s is not None]
    if any(now - s < ACCOUNT_COOLDOWN for s in stamps):
        return "cooldown"
    if sum(1 for s in stamps if now - s < _ACCOUNT_WINDOW) >= ACCOUNT_DAILY_MAX:
        return "account_daily_max"
    return None


def _issue_link(target: User) -> str:
    """The same link the Master's "email" reset mints. Raises on failure."""
    auth_email = target.auth_email or users_router._synthetic_auth_email(target.username)
    return auth_provider.current().self_service_link(target, auth_email=auth_email,
                                                     frontend_url=users_router.FRONTEND_URL)


def _development() -> bool:
    """The development sign-in (local SQLite only): no bot check is required."""
    return auth_provider.current().is_development


def _decide_and_reserve(db: Session, identifier: str) -> tuple[User | None, str]:
    """Everything that decides whether a link goes out, and -- when one
    will -- its audit row, committed. Runs under `_decide_lock`, so two
    requests for one account cannot both read "no recent link". Makes no
    network call: the lock is never held across Supabase or the mailer, so a
    burst of requests cannot pile up threads waiting on it."""
    identifier = (identifier or "").strip().lower()
    if not identifier:
        return None, "empty"
    if identifier.endswith(OPERATOR_EMAIL_DOMAIN) or identifier.endswith(f"@{users_router.AUTH_EMAIL_DOMAIN}"):
        return None, "reserved_domain"
    target = _find_account(db, identifier)
    if target is None:
        return None, "no_account"
    why = _ineligible(db, target)
    if why is not None:
        return None, f"{why} user={target.id}"
    why = _throttled(db, target, datetime.now(timezone.utc))
    if why is not None:
        return None, f"{why} user={target.id}"
    if not _cap_left():
        logger.error("Self-service reset refused: daily cap of %d reached", _daily_cap())
        return None, f"daily_cap user={target.id}"
    # The row is also what the cooldown reads, so it is written now, before
    # the lock is released. The credential itself is never recorded.
    audit.record(db, target, EVENT, subject_id=target.id, username=target.username,
                 method="self_service_email")
    db.commit()
    _cap_spent()
    return target, "reserved"


def _withdraw(db: Session, target: User) -> None:
    """Undo a reservation whose link could not be minted, so the record
    never claims a link that does not exist (the Master's reset records only
    after issuing, for the same reason)."""
    global _cap_sent
    row = (db.query(UsageEvent)
           .filter(UsageEvent.user_id == target.id, UsageEvent.event_type == EVENT)
           .order_by(UsageEvent.id.desc()).first())
    if row is not None:
        db.delete(row)
        db.commit()
    with _decide_lock:
        _cap_sent = max(0, _cap_sent - 1)


def handle_request(db: Session, identifier: str) -> str:
    """Decide and, when everything allows it, send. Returns an outcome code
    for the log -- never the identifier, never the link."""
    with _decide_lock:
        target, outcome = _decide_and_reserve(db, identifier)
    if target is None:
        return outcome
    try:
        link = _issue_link(target)
    except Exception as exc:  # HTTPException from the Supabase helper, or config
        _withdraw(db, target)
        # The exception's type only: its text can carry Supabase's own error
        # message, which never reaches the log.
        return f"link_failed user={target.id} ({type(exc).__name__})"

    org = db.get(Organization, target.org_id) if target.org_id else None
    sent = emailer.send_setup_email(
        target.email, link, kind="recovery", self_service=True,
        username=target.username, org_name=(org.name if org is not None else "") or "",
    )
    return f"{'sent' if sent else 'mail_failed'} user={target.id}"


def process_request(bind, identifier: str) -> None:
    """The background half of the route: its own session, on the same
    engine the request's session used (so tests' overridden database is the
    one read). Never raises -- the caller has already answered."""
    db = sessionmaker(bind=bind)()
    try:
        outcome = handle_request(db, identifier)
    except Exception as exc:
        db.rollback()
        outcome = f"error ({type(exc).__name__})"
    finally:
        db.close()
    logger.info("Self-service reset request: %s", outcome)


def _frontend_host() -> str | None:
    """The hostname of FRONTEND_URL -- the app the recovery link itself points at (`users.FRONTEND_URL`) --
    or None when it is unset or unreadable."""
    from urllib.parse import urlparse  # local: keeps this module's import block as it was

    try:
        return urlparse(users_router.FRONTEND_URL or "").hostname or None
    except ValueError:
        return None


@router.post(PATH, response_model=ForgotPasswordOut, status_code=202)
async def forgot_password(
    body: ForgotPasswordIn, request: Request, background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Public by necessity (the person cannot sign in). See the module
    docstring for the contract; the short form is: one answer, no account
    work before it, the link only to a real mailbox."""
    if auth_provider.current().uses_setup_links:
        # No passwords here (AUTH_PROVIDER=oidc): one plain answer, no account work.
        raise HTTPException(409, {"code": "no_passwords", "message": PASSWORDS_OFF})
    if not body.identifier.strip():
        raise HTTPException(422, "Type a username or email")
    if turnstile.configured():
        # Lazy: app.main imports this module, and the limiter's client key
        # (right-hand X-Forwarded-For) lives there.
        from ..main import _client_key
        # The token must have been solved on the app's own hostname (FRONTEND_URL's); a token solved on any
        # other site the key allows is refused.
        # Off dev mode, no hostname to compare is no bot check: refused like a missing secret, nothing sent.
        expected_host = _frontend_host()
        if expected_host is None and not _development():
            raise HTTPException(503, "reset_unavailable")
        if not await turnstile.verify(body.captcha_token, _client_key(request), expected_hostname=expected_host):
            raise HTTPException(400, "captcha_failed")
    elif not _development():
        # Fail closed: without the secret there is no bot check, and this
        # route sends mail. Nothing is looked up or sent.
        raise HTTPException(503, "reset_unavailable")
    background.add_task(process_request, db.get_bind(), body.identifier)
    return {"message": NEUTRAL_MESSAGE}
