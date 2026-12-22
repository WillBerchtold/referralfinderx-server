"""What every admin command shares: refusals, the database connection, and
the checks on the names and reasons an administrator types."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .. import phi_guard

#: Exit codes. 0: done (or a dry run that would succeed). 1: something failed
#: part way; the message says what stands. 2: refused before anything changed.
OK, FAILED, REFUSED = 0, 1, 2


class Refused(Exception):
    """Refused before anything changed. `str(exc)` is one plain sentence."""


class Failed(Exception):
    """Something failed part way. `str(exc)` says what changed and what did not."""


def database_url(environ) -> str:
    url = (environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise Refused("DATABASE_URL is not set. Point it at the database this command should use.")
    return url


def open_engine(url: str) -> Engine:
    """An engine of the command's own, on `url`. Bound parameters never reach
    a log line or a traceback (they may hold an address or a reason)."""
    if url.startswith("sqlite"):
        return create_engine(url, hide_parameters=True, connect_args={"check_same_thread": False})
    return create_engine(url, hide_parameters=True, pool_pre_ping=True, connect_args={"connect_timeout": 10})


def db_now(db: Session) -> datetime:
    """The database's clock on Postgres (what a token's issue time is compared
    with), the process's clock on SQLite."""
    if db.get_bind().dialect.name == "postgresql":
        return db.execute(select(func.now())).scalar_one()
    return datetime.now(timezone.utc)


MAX_ACTOR = 80
MAX_REASON = 500
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
USERNAME_RE = re.compile(r"^[a-z0-9._-]{1,64}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
# The sign-in service's address for an account with no mailbox: never mailed.
SYNTHETIC_EMAIL_DOMAIN = "@users.referralfinderx.internal"


def _screen(field: str, value: str, what: str) -> None:
    try:
        phi_guard.check_text(field, value)
    except (phi_guard.PhiRefused, phi_guard.InvalidText, phi_guard.TextTooLong):
        raise Refused(f"The {what} looks like it could hold patient details. Write it without them.") from None


def _plain_name(name: str) -> bool:
    """A letter, then letters of any language, spaces and . ' - (up to 80). Not an address, not a number, nothing a
    person could hide a secret or a patient in."""
    return 0 < len(name) <= MAX_ACTOR and name[0].isalpha() and all(
        c.isalpha() or c in " .'’-" or unicodedata.category(c) in ("Mn", "Mc") for c in name)


def check_actor(actor: str | None) -> str:
    actor = unicodedata.normalize("NFC", " ".join((actor or "").split()))
    if not _plain_name(actor):
        raise Refused("--actor must be your plain name (letters, spaces, . ' -; up to 80 characters).")
    _screen("admin.actor", actor, "name given with --actor")
    return actor


def check_reason(reason: str | None) -> str:
    reason = " ".join((reason or "").split())
    if not reason:
        raise Refused("--reason is required: say who asked for this and why, in a few words.")
    if len(reason) > MAX_REASON:
        raise Refused(f"--reason is longer than {MAX_REASON} characters.")
    _screen("admin.reason", reason, "reason")
    return reason


def check_slug(slug: str | None) -> str:
    slug = (slug or "").strip()
    if not SLUG_RE.match(slug):
        raise Refused("--org must be a short name of lowercase letters, digits and dashes, like eastside-health.")
    return slug


MAX_ORG_NAME = 120


def check_org_name(name: str | None, option: str) -> str:
    name = " ".join((name or "").split())
    if not name or len(name) > MAX_ORG_NAME:
        raise Refused(f"{option} is required, up to {MAX_ORG_NAME} characters.")
    _screen("admin.org_name", name, "clinic name")
    return name


def mailable(address: str | None) -> bool:
    """Whether the sign-in service can mail `address` (a real mailbox)."""
    address = (address or "").strip().lower()
    return bool(address) and EMAIL_RE.match(address) is not None and not address.endswith(SYNTHETIC_EMAIL_DOMAIN)
