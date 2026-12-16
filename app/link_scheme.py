"""The one check that keeps a stored web address an http or https link.

A website, portal or source URL the API stores may be rendered by the app as an `<a href>`. A value whose scheme is
`javascript:`, `data:`, `vbscript:`, `file:` or any other non-web scheme must never be stored, whoever posts it: a
clinic, a steward, the data engine, an import. The app's own framework replacing such an `href` is the last line, not
the only one.

The rule reads the value as a browser's URL parser does: control characters and spaces at either end are dropped, and
tab, line feed and carriage return are dropped anywhere (`" java\\tscript:x"` is `javascript:x`). A scheme is then
the leading `name:`; when one is present it must be `http` or `https`, in any case. A value with no scheme (a bare
host such as `example.org/x`, or `example.org:8080`, a host and a port) is not judged here: each path keeps its own
rule for those. The empty string always passes.

Three ways to apply it, one rule underneath (`refused`):

- `check(field, value)`: a route-level 422 whose detail names the field, never the value, in the same words as
  `lead_keys.clean_url` (the change-request and office paths' existing 422).
- `pydantic_value`: a pydantic field validator for request bodies, a 422 `url_scheme_refused` through FastAPI.
- `cleaned(value)`: "" for a refused value, for a path that already turns a bad cell into "" (a clinic list).

`LINK_NAME` is the field-name pattern the schema guard (tests/test_website_scheme.py) uses to find every request
field that may hold a link; a new one fails CI unless it carries `pydantic_value` or is listed there as route-checked.
"""
from __future__ import annotations

import re

from fastapi import HTTPException
from pydantic_core import PydanticCustomError

ALLOWED_SCHEMES = frozenset({"http", "https"})
ERROR_TYPE = "url_scheme_refused"
MESSAGE = "must be a web address starting with http:// or https://"

# Field names that may hold a link a page renders: website, *_url, url, *link*, href, portal.
LINK_NAME = re.compile(r"(?:^|_)(?:website|url|href|portal)(?:_|$)|link", re.IGNORECASE)

_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_INNER_WHITESPACE = re.compile(r"[\t\n\r]")


def _as_parsed(value: str) -> str:
    """The value as a browser's URL parser reads it: C0 controls and spaces stripped at both ends, tab, LF and CR
    removed anywhere."""
    return _INNER_WHITESPACE.sub("", value.strip("".join(chr(c) for c in range(0x21))))


def scheme_of(value: str) -> str | None:
    """The scheme the value names, lower case, or None when it names none. `example.org:8080` (a dotted host, or
    `localhost`, then a port) names none."""
    m = _SCHEME.match(_as_parsed(value))
    if m is None:
        return None
    name, rest = m.group(1), _as_parsed(value)[m.end():]
    if rest[:1].isdigit() and ("." in name or name.lower() == "localhost"):
        return None
    return name.lower()


def refused(value: object) -> bool:
    """True when `value` is text naming a scheme other than http or https. Never raises; non-text is not judged."""
    if not isinstance(value, str) or not value:
        return False
    scheme = scheme_of(value)
    return scheme is not None and scheme not in ALLOWED_SCHEMES


def check(field: str, value: object) -> None:
    """A 422 naming `field` (never the value) when `value` is refused."""
    if refused(value):
        raise HTTPException(422, f"{field} {MESSAGE}")


def cleaned(value: str) -> str:
    """`value`, or "" when it is refused."""
    return "" if refused(value) else value


def pydantic_value(value):
    """A pydantic field validator: the rule, as a 422 `url_scheme_refused`."""
    if refused(value):
        raise PydanticCustomError(ERROR_TYPE, "This " + MESSAGE + ".")
    return value
