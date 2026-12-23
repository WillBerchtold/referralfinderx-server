"""The organization's system account: the one that signs what ReferralFinderX does by itself.

A closing day the hourly pass applies, the offices a directory source adds, the changes that source suggests and a
setting changed with an admin command are all signed by it, and people read it as "ReferralFinderX (automatic)"
(`shown_name`). It can never sign in: no auth subject, no email, disabled from birth, role `lite`. It is kept out of
every roster by `clinic_people.clinic_people`, which skips the reserved username prefix.

The username keeps the prefix it has always had, `data-hygiene-engine-`: it is stored, nobody reads it, and it is
what tells the account from a person. The display name on the row is not trusted for that, and an account made by an
earlier version still holds an earlier name, so every answer that names an account goes through `shown_name`.

`get_or_create` makes an organization's account the first time something needs it.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Role, User
from .system_name import SYSTEM_NAME

ENGINE_USERNAME_PREFIX = "data-hygiene-engine-"


def engine_username(org_id: str) -> str:
    """`data-hygiene-engine-` plus the organization's whole id with the hyphens removed
    (deterministic, so two racing callers compute the same name, and two organizations never share
    one; `users.username` is globally unique)."""
    return f"{ENGINE_USERNAME_PREFIX}{str(org_id).replace('-', '')}"


def is_engine_username(username: str) -> bool:
    return bool(username) and username.startswith(ENGINE_USERNAME_PREFIX)


def is_non_person(user) -> bool:
    """A non-person account: an organization's engine account. Its requests credit no one and withdraw nothing."""
    return user is not None and is_engine_account(user)


def is_engine_account(user) -> bool:
    """Whether `user` is an organization's engine account: the reserved username prefix. Every
    user route that acts on another user refuses it (403 `engine_identity`), and the sign-in
    dependency refuses it too."""
    return user is not None and is_engine_username(getattr(user, "username", "") or "")


def account_name(username: str | None, display_name: str | None) -> str:
    """The name to show for an account: the display name, else the username, and `SYSTEM_NAME` for an organization's
    system account whatever its row holds."""
    if is_engine_username(username or ""):
        return SYSTEM_NAME
    return display_name or username or ""


def shown_name(user) -> str:
    """`account_name` for a `User` row."""
    return account_name(user.username, user.display_name)


def engine_user_id(db: Session, org_id: str) -> str | None:
    """The organization's engine user id, or None when it has none yet."""
    row = db.query(User.id).filter(User.username == engine_username(org_id), User.org_id == org_id).first()
    return row[0] if row else None


def engine_ids(db: Session, org_id: str) -> set[str]:
    """The engine user's id for this organization as a set (empty when none), for a reader
    that asks "was this written by the engine"."""
    found = engine_user_id(db, org_id)
    return {found} if found else set()


def get_or_create(db: Session, org_id: str) -> str:
    """The organization's engine user id; the first call creates the row. No commit."""
    found = engine_user_id(db, org_id)
    if found:
        return found
    row = User(
        org_id=org_id, username=engine_username(org_id), display_name=SYSTEM_NAME,
        role=Role.lite, email=None, auth_email=None, auth_subject=None,
        analytics_excluded=True, disabled_at=datetime.now(timezone.utc),
    )
    db.add(row)
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        found = engine_user_id(db, org_id)
        if found:
            return found
        raise
    return row.id
