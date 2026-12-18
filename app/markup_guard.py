"""The shared check that keeps text shaped like web-page code out of the
fields people type (stored cross-site scripting).

The sibling of `phi_guard.py`. It refuses at the door, before anything is
written, and never rewrites or escapes what it accepts. Stored rows are never
touched: an edit is checked only when the field's value actually changes, so a
legacy value resent unchanged still saves.

Two rules:

- **Name rule** -- names, web addresses, phone numbers, towns, codes: no `<`,
  no `>`, no control characters. A web address never holds a raw `<` or `>`
  (they are percent-encoded), and no person, office or town is named with one.
- **Text rule** -- free text: no *tag-shaped* text, meaning `<` followed
  directly by a letter, `/`, `!` or `?` (`<b`, `</p`, `<!--`, `<?xml`,
  `<script`, `<img`). "BP < 120", "<5 years", "a <= b", "x <3", "<<" and "->"
  all save.

A refusal names the field only, never the text: `MarkupRefused` carries the
field's fixed label, and app/main.py answers it with a 422 in the shape the
app already reads (`{"detail": [{"type": "markup_refused", "loc": [...],
"msg": ...}]}`), with no `input` key. Request bodies that are only ever
created (never edited) use the pydantic validators below instead, which raise
the same `markup_refused` type through FastAPI's own 422 (app/main.py strips
`input` from every one of those).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Optional

from pydantic_core import PydanticCustomError

NAME_MESSAGE = "Names, web addresses and phone numbers can't contain < or >."
TEXT_MESSAGE = "This can't contain text that looks like web page code, such as <b>. A < on its own is fine."
ERROR_TYPE = "markup_refused"

# `<` followed directly by an ASCII letter, `/`, `!` or `?`: the only ways an
# HTML parser opens a tag, a closing tag, a comment/doctype or a processing
# instruction. Anything else after a `<` is plain text to a browser.
_TAG_SHAPED = re.compile(r"<[A-Za-z/!?]")


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def name_refused(value: str) -> bool:
    """True when `value` breaks the name rule."""
    return "<" in value or ">" in value or _has_control(value)


def text_refused(value: str) -> bool:
    """True when `value` breaks the text rule."""
    return _TAG_SHAPED.search(value) is not None


class MarkupRefused(Exception):
    """A typed value that looks like web-page code. Carries the field's fixed
    label and the message only -- never the value."""

    def __init__(self, field: str, message: str):
        super().__init__(field)
        self.field = field
        self.message = message

    def __str__(self) -> str:  # never the text
        return f"markup refused in {self.field}"


def refusal_response(exc: MarkupRefused):
    """The FastAPI exception handler body for `MarkupRefused` (app/main.py).
    The same shape as FastAPI's own 422 and `phi_guard.refusal_response`, so
    the web app renders it; no `input`, nothing echoed."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=422,
        content={"detail": [{"type": ERROR_TYPE, "loc": ["body", exc.field], "msg": exc.message}]},
    )


# --- route-level checks ----------------------------------------------------------


def check_name(field: str, value: object) -> None:
    if isinstance(value, str) and name_refused(value):
        raise MarkupRefused(field, NAME_MESSAGE)


def check_text(field: str, value: object) -> None:
    if isinstance(value, str) and text_refused(value):
        raise MarkupRefused(field, TEXT_MESSAGE)


# --- a person's name: the engine's signature is reserved -------------------------

# The engine signs its ticket messages "Data hygiene engine", and a draft a
# person edits "<name> and Data hygiene engine" (`ticket_flow.ENGINE_NAME`,
# copied here because this module imports nothing of
# the app). A message whose author was deleted keeps only its name, so a person
# named either way would read as the engine. Case and spacing are ignored.
ENGINE_SIGNATURE = "Data hygiene engine"
RESERVED_NAME_MESSAGE = "That name is reserved for the data hygiene engine."
_ENGINE_KEY = ENGINE_SIGNATURE.casefold()
_ENGINE_SUFFIX_KEY = f" and {_ENGINE_KEY}"


def engine_signature_reserved(value: str) -> bool:
    """True when `value` is the engine's signature, or ends the way a shared one does."""
    key = " ".join(value.split()).casefold()
    return key == _ENGINE_KEY or key.endswith(_ENGINE_SUFFIX_KEY)


def check_person_name(field: str, value: object) -> None:
    """The name rule, then the engine's reserved signature: for a person's display name."""
    check_name(field, value)
    if isinstance(value, str) and engine_signature_reserved(value):
        raise MarkupRefused(field, RESERVED_NAME_MESSAGE)


# --- pydantic validators (create-only request bodies) ----------------------------


def name_value(value):
    """A pydantic field validator: the name rule, as a 422 `markup_refused`."""
    if isinstance(value, str) and name_refused(value):
        raise PydanticCustomError(ERROR_TYPE, NAME_MESSAGE)
    return value


def engine_signature_value(value):
    """A pydantic field validator: the engine's reserved signature, as a 422 `markup_refused`."""
    if isinstance(value, str) and engine_signature_reserved(value):
        raise PydanticCustomError(ERROR_TYPE, RESERVED_NAME_MESSAGE)
    return value


def person_name_value(value):
    """A pydantic field validator: `check_person_name`, as a 422 `markup_refused`."""
    return engine_signature_value(name_value(value))


def text_value(value):
    """A pydantic field validator: the text rule, as a 422 `markup_refused`."""
    if isinstance(value, str) and text_refused(value):
        raise PydanticCustomError(ERROR_TYPE, TEXT_MESSAGE)
    return value


# --- office fields ---------------------------------------------------------------

# Every office text column a direct edit, a create or a change request writes.
# `booking_delay` is free text on purpose: "<2 weeks" and "< 1 week" are real
# ways to write a wait. The three Status columns are an enum vocabulary and are
# checked as such elsewhere.
OFFICE_NAME_FIELDS = frozenset({
    "provider_name", "website", "specialty", "subspecialty", "location", "region",
    "phone", "fax", "address_line",
})
OFFICE_TEXT_FIELDS = frozenset({"notes", "booking_delay"})


def _office_rule(field: str):
    if field in OFFICE_NAME_FIELDS:
        return check_name
    if field in OFFICE_TEXT_FIELDS:
        return check_text
    return None


# `subspecialty` is a comma-separated list of tags in one cell. An edit that adds
# a tag to a cell whose older tag holds `<` or `>` must still save, so the cell
# is checked tag by tag and a tag every office already holds is skipped.
TAG_LIST_FIELD = "subspecialty"


def _tokens(value: object) -> list[str]:
    return value.split(",") if isinstance(value, str) else []


def _check_tag_tokens(rule, label: str, value: str, currents: list) -> None:
    # Compared with the plain spaces around a tag ignored ("A, B" holds "B");
    # checked as typed, so a tab or line break inside a tag is still refused.
    held = [{t.strip(" ") for t in _tokens(getattr(office, TAG_LIST_FIELD, None))} for office in currents]
    for token in _tokens(value):
        if held and all(token.strip(" ") in tags for tags in held):
            continue
        rule(label, token)


def check_office_fields(fields: Mapping[str, object], *, label_prefix: str = "",
                        current: Iterable[object] = ()) -> None:
    """Each office text field in `fields` against its rule. A value every
    office in `current` already holds is skipped (an old tab resending an
    unchanged legacy value); with no `current` (a new office) every value is
    checked. `label_prefix` turns `notes` into `payload.notes` for a change
    request."""
    currents = list(current)
    for key, value in fields.items():
        rule = _office_rule(key)
        if rule is None or not isinstance(value, str):
            continue
        if currents and all(getattr(office, key, None) == value for office in currents):
            continue
        if key == TAG_LIST_FIELD:
            _check_tag_tokens(rule, f"{label_prefix}{key}", value, currents)
            continue
        rule(f"{label_prefix}{key}", value)


def check_specialty_names(names: object, field: str = "specialties") -> None:
    """The `specialties` list: each name under the name rule."""
    if isinstance(names, list):
        for name in names:
            check_name(field, name)


def check_custom_values(custom: Optional[Mapping[str, object]],
                        current: Optional[Mapping[str, str]] = None) -> None:
    """Office custom-column values: the text rule. A value equal to the one
    the office already holds under that column is skipped."""
    if not custom:
        return
    current = current or {}
    for column, value in custom.items():
        if isinstance(value, str) and current.get(column) == value:
            continue
        check_text("custom", value)


def check_json_text(field: str, value: object, current: object = None) -> None:
    """Every string inside a JSON value (keys included) under the text rule:
    the saved-filter `filters` and the `/me` `ui_prefs`, which the app reads
    back and shows. A string the stored value (`current`) already holds is
    skipped, so a legacy value resent unchanged, or with one new entry beside
    it, still saves; a new string is checked."""
    already = set(_walk_strings(current)) if current else set()
    for text in _walk_strings(value):
        if text in already:
            continue
        check_text(field, text)


# --- change-request payloads -------------------------------------------------------

SITES_KEY = "locations"
SPECIALTIES_KEY = "specialties"
_SITE_NAME_FIELDS = ("location", "region", "address_line")
# Closure metadata (close_office): why, in a steward's words, and the date.
_CLOSURE_TEXT_FIELDS = frozenset({"reason"})
_CLOSURE_NAME_FIELDS = frozenset({"closed_on", "successor_office_id"})
# Payload keys whose values are machine-built structures, never a name: the
# data engine's provenance and the age ranges. Every string inside them is held to
# the text rule.
_STRUCTURED_KEYS = frozenset({"_provenance", "age_ranges", "age_ranges_cleared"})


def _walk_strings(value, depth: int = 0):
    """Every string in a JSON value, keys included (bounded depth: the door's
    own `phi_guard.MAX_WALK_DEPTH` has already refused anything deeper)."""
    if depth > 32:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                yield k
            yield from _walk_strings(v, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_strings(item, depth + 1)


def check_sites(sites: object, field: str = f"payload.{SITES_KEY}") -> None:
    """An add_offices site list: each site's town, region and street under the
    name rule; any other string in an entry under the text rule."""
    if not isinstance(sites, list):
        return
    for entry in sites:
        if not isinstance(entry, dict):
            for text in _walk_strings(entry):
                check_text(field, text)
            continue
        for key, value in entry.items():
            if key in _SITE_NAME_FIELDS:
                check_name(field, value)
            else:
                for text in _walk_strings(value):
                    check_text(field, text)


def check_payload_entry(key: str, value: object) -> None:
    """One change-request payload key and its value, by the rule for that key
    (see the module docstring). A refusal names the key only
    when it is one of the fixed field names; an insurance-plan name (a key the
    client typed) is reported as `payload`."""
    rule = _office_rule(key)
    if rule is not None:
        if isinstance(value, str):
            rule(f"payload.{key}", value)
        return
    if key in _CLOSURE_TEXT_FIELDS:
        check_text(f"payload.{key}", value)
        return
    if key in _CLOSURE_NAME_FIELDS:
        check_name(f"payload.{key}", value)
        return
    if key == SITES_KEY:
        check_sites(value)
        return
    if key == SPECIALTIES_KEY:
        check_specialty_names(value, f"payload.{SPECIALTIES_KEY}")
        return
    if key in _STRUCTURED_KEYS:
        for text in _walk_strings(value):
            check_text("payload", text)
        return
    # Anything else is an insurance-plan name mapped to a status: the name and
    # every string under it are names.
    check_name("payload", key)
    for text in _walk_strings(value):
        check_name("payload", text)


def check_payload(payload: Mapping[str, object]) -> None:
    """A whole change-request payload, at submission."""
    for key, value in payload.items():
        check_payload_entry(key, value)


def check_remap(remap: Mapping[str, object]) -> None:
    """An approval's corrections: each value by the rule of the field it
    writes. A site's own town or region (`locations.<i>.location`) is a name."""
    for key, value in remap.items():
        parts = key.split(".") if isinstance(key, str) else []
        if len(parts) == 3 and parts[0] == SITES_KEY and parts[2] in _SITE_NAME_FIELDS:
            check_name(f"payload.{SITES_KEY}", value)
            continue
        check_payload_entry(key, value)
