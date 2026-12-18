"""Single-use setup links: the one way an account is linked to a person's
identity at the clinic's own identity system (`AUTH_PROVIDER=oidc`).

A Master adds a person with their work address; the API keeps the account
with no identity linked and issues a setup link. The person opens it, signs
in at the identity system (with its second step), and the web app sends the
link's code with the new access token to `POST /auth/oidc/link`. The link
works when, and only when:

* the code is one this API issued, not used, not expired, and not replaced
  by a newer link for the same account;
* the account is enabled (not disabled, not past an expiry, not the data
  engine's account);
* the token's address (its `OIDC_EMAIL_CLAIM`) equals the address the account
  was added with, ignoring case;
* the identity is not already linked to another account (one identity, one
  account; the unique `users.auth_subject` holds it in the database too).

Then, in one transaction: the link is marked used by one conditional update
(two people racing one link: one winner), the account's link becomes the
identity's permanent identifier, a relink to another identity ends every
session of the old one, and `user.sign_in_link_added` is recorded. A refusal
changes nothing (the link stays usable for the right person) and is recorded
as `user.sign_in_link_refused` with a fixed reason code, whenever the link
names an account. Neither row ever holds the code, the token, the address or
the identifier.

A setup link is never issued for a made-up address: an account created on a
Supabase installation may sign in under `<username>@users.referralfinderx.internal`,
which no identity system holds. A Master's new setup link (or `recover
setup-link --email`) replaces it with the person's work address first
(`check_address`).

After that, the account is found by the identifier alone: a changed address
at the identity system changes nothing here, and a matching address never
links or opens an account. Only a Master's new setup link (or the server's
`recover setup-link`) changes an account's link.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import audit, engine_user, user_sessions
from .mail_address import checked_address
from .models import SignInSetupLink, User

logger = logging.getLogger(__name__)

PATH = "/sign-in/link"
PROVIDER = "oidc"

# One answer for every link that cannot be used, so the route never says
# which of "unknown", "used", "expired" or "replaced" it was.
LINK_NOT_VALID = "link_not_valid"
LINK_NOT_VALID_MESSAGE = ("This setup link has been used, has expired or was replaced by a newer one. "
                          "Ask a Master for a new link.")
ADDRESS_MISMATCH = "link_address_mismatch"
IDENTITY_HELD = "identity_already_linked"
ACCOUNT_OFF = "account_not_available"
MADE_UP_ADDRESS = "made_up_address"
# The domain of the made-up sign-in addresses a Supabase installation gives accounts that sign in with a username.
MADE_UP_DOMAIN = "users.referralfinderx.internal"
MADE_UP_MESSAGE = ("This account's sign-in address is a made-up one (from when this installation signed in with "
                   "usernames), and nobody can sign in with it. Enter the person's work address with the new setup "
                   "link.")
NOT_AN_ADDRESS = "Enter one plain work address, like name@example.org."
ADDRESS_IN_USE = "That work address is already used by another account."


def is_made_up(address: str | None) -> bool:
    return (address or "").strip().lower().endswith(f"@{MADE_UP_DOMAIN}")


def check_address(db: Session, target: User, address: str | None) -> tuple[str | None, str | None]:
    """A new sign-in address for `target`: (the address, None) when it can be used, else (None, the sentence
    why). Refused: not one plain address, a made-up one, or one any other account holds as its sign-in or contact
    address (both columns are unique)."""
    checked = checked_address(address)
    if checked is None:
        return None, NOT_AN_ADDRESS
    if is_made_up(checked):
        return None, MADE_UP_MESSAGE
    clash = db.query(User.id).filter(or_(func.lower(User.auth_email) == checked, func.lower(User.email) == checked),
                                     User.id != target.id).first()
    if clash is not None:
        return None, ADDRESS_IN_USE
    return checked, None


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def issue(db: Session, target: User, *, issued_by: User | None, frontend_url: str, hours: int) -> str:
    """A new setup link for `target`, and the end of every older unused one.
    Does not commit: the caller's commit makes it one change with its audit
    row. The code is in the returned link only; the database keeps its hash."""
    if not target.auth_email:
        raise HTTPException(422, "This account has no work address to link. Add one first.")
    if is_made_up(target.auth_email):
        raise HTTPException(422, {"code": MADE_UP_ADDRESS, "message": MADE_UP_MESSAGE})
    now = datetime.now(timezone.utc)
    t = SignInSetupLink.__table__
    db.execute(update(t).where(t.c.user_id == target.id, t.c.used_at.is_(None), t.c.expires_at > now)
               .values(expires_at=now))
    code = secrets.token_urlsafe(32)
    db.add(SignInSetupLink(user_id=target.id, org_id=target.org_id, code_hash=_hash(code),
                           address=target.auth_email.strip().lower(),
                           issued_by_id=issued_by.id if issued_by is not None else None,
                           created_at=now, expires_at=now + timedelta(hours=hours)))
    db.flush()
    # In the fragment: never sent to a server, never in an access log or a Referer.
    return f"{frontend_url.rstrip('/')}{PATH}#code={code}"


def _refuse(db: Session, target: User | None, reason: str, status: int, detail) -> HTTPException:
    """Record the refusal against the account the link names (its own short
    commit, after the request's changes were rolled back) and build the answer."""
    db.rollback()
    if target is not None:
        try:
            audit.record(db, target, "user.sign_in_link_refused", subject_id=target.id, username=target.username,
                         provider=PROVIDER, reason=reason)
            db.commit()
        except Exception as exc:  # noqa: BLE001 -- the refusal stands either way
            db.rollback()
            logger.warning("sign-in link refusal not recorded (%s)", type(exc).__name__)
    logger.info("sign-in link refused: %s", reason)
    return HTTPException(status, detail)


def redeem(db: Session, code: str, identity) -> User:
    """Link the account `code` names to `identity` (a verified provider
    identity). Returns the account; raises HTTPException otherwise."""
    not_valid = {"code": LINK_NOT_VALID, "message": LINK_NOT_VALID_MESSAGE}
    if not isinstance(code, str) or not 20 <= len(code) <= 128:
        raise _refuse(db, None, "unknown", 400, not_valid)
    link = db.query(SignInSetupLink).filter(SignInSetupLink.code_hash == _hash(code)).first()
    if link is None:
        raise _refuse(db, None, "unknown", 400, not_valid)
    target = db.get(User, link.user_id)
    now = datetime.now(timezone.utc)
    if link.used_at is not None:
        raise _refuse(db, target, "used", 400, not_valid)
    if _aware(link.expires_at) <= now:
        raise _refuse(db, target, "expired", 400, not_valid)
    expires = _aware(target.expires_at)
    if (target.disabled_at is not None or (expires is not None and expires <= now)
            or engine_user.is_engine_account(target)):
        raise _refuse(db, target, "account_disabled", 403,
                      {"code": ACCOUNT_OFF, "message": "This account is not available. Ask a Master."})
    address = (identity.email or "").strip().lower()
    if not address or address != link.address.strip().lower():
        raise _refuse(db, target, "address_mismatch", 403, {
            "code": ADDRESS_MISMATCH,
            "message": "You signed in with a different account than the one this link was made for. Sign out of "
                       "your organization's account and open the link again, or ask a Master."})
    subject = identity.subject
    holder = db.query(User.id).filter(User.auth_subject == subject, User.id != target.id).first()
    if holder is not None:
        raise _refuse(db, target, "identity_held", 409, {
            "code": IDENTITY_HELD,
            "message": "Your organization's account is already linked to another account here. Ask a Master."})

    t = SignInSetupLink.__table__
    won = db.execute(update(t).where(t.c.id == link.id, t.c.used_at.is_(None), t.c.expires_at > now)
                     .values(used_at=now)).rowcount  # type: ignore[attr-defined]  # an UPDATE's CursorResult
    if won != 1:
        raise _refuse(db, target, "used", 400, not_valid)
    previous = target.auth_subject
    relinked = previous is not None and previous != subject
    # The old identity can no longer reach the account (it is found by this link alone), and its recorded sessions
    # end below. No cut-off here: it would refuse the very sign-in that used the link.
    target.auth_subject = subject
    audit.record(db, target, "user.sign_in_link_added", subject_id=target.id, username=target.username,
                 provider=PROVIDER, relinked=relinked)
    try:
        db.commit()
    except IntegrityError:
        raise _refuse(db, target, "identity_held", 409, {
            "code": IDENTITY_HELD,
            "message": "Your organization's account is already linked to another account here. Ask a Master."}) \
            from None
    if relinked:
        user_sessions.sign_out_everywhere(db, target)
    db.refresh(target)
    return target
