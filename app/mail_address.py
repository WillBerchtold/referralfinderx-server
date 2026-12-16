"""One plain email address, checked strictly.

The rule every route that takes an address from outside holds it to, in one
place:

* one addr-spec, ASCII, at most 254 characters, exactly one ``@``;
* the local part an RFC 5322 dot-atom of at most 64 characters (runs of atext
  joined by single dots), so no whitespace, no control character, no CR/LF and
  none of ``,;<>()"[]\\``;
* a domain of two or more labels of letters, digits and hyphens.

Matched with ``fullmatch``, never ``match`` + ``$`` (in Python ``$`` also
matches before a trailing newline). A value like ``a@b.example.org, c@d.example.org``
or ``"Name" <a@b.example.org>`` is refused, so it can never become a second
recipient of a reply.
"""
from __future__ import annotations

import re
from typing import Any

_ATEXT = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]"
_LOCAL_RE = re.compile(rf"{_ATEXT}+(?:\.{_ATEXT}+)*")
_LOCAL_MAX = 64
_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
MAX_ADDRESS_CHARS = 254


def checked_address(value: Any) -> str | None:
    """The one address, trimmed and lowercased, or None when `value` is not
    exactly one plain address."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_ADDRESS_CHARS or not value.isascii() or value.count("@") != 1:
        return None
    local, domain = value.split("@")
    if len(local) > _LOCAL_MAX or not _LOCAL_RE.fullmatch(local):
        return None
    labels = domain.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.fullmatch(label) for label in labels):
        return None
    return value.lower()
