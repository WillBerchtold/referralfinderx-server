"""The one name people read for work ReferralFinderX did by itself, with nobody pressing a button: a closing
day that came, an office loaded from the clinic's own directory source, a change that source suggested.

Every answer that names who did something uses `SYSTEM_NAME` for the organization's system account
(`app/engine_user.py`, found by its reserved username, never by the display name its row holds). Text stored under
a name an earlier version used stays as it is in the database, and reads under this name (`shown_name`).

This module imports nothing of the app, so any module may import it.
"""
from __future__ import annotations

import re

SYSTEM_NAME = "ReferralFinderX (automatic)"
#: What earlier versions wrote for the same thing. Read, never shown.
EARLIER_SYSTEM_NAMES = ("ReferralFinderX data hygiene engine", "Data hygiene engine")
#: An earlier version signed a message a person had edited "<person> and Data hygiene engine".
SHARED_BY = " and "


def shown_name(name: str | None) -> str:
    """A stored name as people read it: an earlier name of the system, alone or after "<person> and ", becomes
    `SYSTEM_NAME`; anything else is returned as stored ("" for None)."""
    text = name or ""
    for earlier in EARLIER_SYSTEM_NAMES:
        if text == earlier:
            return SYSTEM_NAME
        if text.endswith(SHARED_BY + earlier):
            return text[: -len(earlier)] + SYSTEM_NAME
    return text


def _words(value: str) -> str:
    """Letters and digits only, in lower case, one space between words: how two names are compared."""
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


_RESERVED = tuple(_words(name) for name in (SYSTEM_NAME, *EARLIER_SYSTEM_NAMES))


def reserved(value: str) -> bool:
    """True when a person's display name would read as the system: `SYSTEM_NAME` or an earlier name, alone or after
    "<person> and ". Capitals, spacing and brackets make no difference."""
    words = _words(value)
    return any(words == name or words.endswith(SHARED_BY + name) for name in _RESERVED)
