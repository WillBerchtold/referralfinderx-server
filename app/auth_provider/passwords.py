"""The one-time passwords a Master reads out or pastes to someone."""
from __future__ import annotations

import secrets
import string

# Excludes visually ambiguous characters (l/I/O/0/1) -- these get read aloud
# or typed by hand during hand-off, unlike a normal invite link.
TEMP_PASSWORD_ALPHABET = "".join(c for c in string.ascii_letters + string.digits if c not in "lIO01")


def temporary_password(length: int = 12) -> str:
    """A one-time password a Master reads out or pastes to someone.

    Two constraints that are easy to break from outside this file:

    - The default length must stay >= the sign-in service's minimum password
      length (Supabase: Authentication -> Sign In / Providers -> Email),
      currently 12. The admin API applies that minimum when setting a
      password, so a shorter value here makes account creation fail rather
      than produce a weak password. It is exactly at the limit, not under it.
    - If the service is ever set to demand character classes, this needs
      rewriting to guarantee one of each. Characters are drawn uniformly from
      a 57-character alphabet, so roughly one generated password in six
      contains no digit at all -- which would fail a digits requirement
      intermittently, and only for some new users.
    """
    return "".join(secrets.choice(TEMP_PASSWORD_ALPHABET) for _ in range(length))
