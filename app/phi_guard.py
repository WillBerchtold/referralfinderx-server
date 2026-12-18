"""The shared server check: refuse patient-shaped text at the door, on every
write path, and back it up with an ORM-level guard that catches the paths no
route sees (scripts, snapshot restore, approval copying).

This module is pure except for the flush-listener registration at the bottom.
It never imports `app.db` -- `db.py` imports this module instead, at the
bottom, after the engine and session factory exist, so the listener attaches
to `sqlalchemy.orm.Session` at the class level and covers every Session in the
process (the app's own, the test suite's, and any script's `Session(engine)`).

Nothing here ever holds, logs, or returns the matched text or its sample --
only the field it was found in and which rule(s) matched. See `PhiRefused`.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Container, Iterator, Mapping, MutableMapping, Sequence
from urllib.parse import unquote_plus

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from . import phi

# A payload nested this many container levels deep is refused outright by
# check_value, before any string inside it is even looked at -- see
# PhiPayloadTooDeep. Real shapes (a change-request payload, an /events detail
# blob) are at most 3-4 deep; 20 is
# headroom, not a target.
MAX_WALK_DEPTH = 20

# --- what is guarded ----------------------------------------------------------

# table name -> the columns on it that may never hold patient-shaped text.
# Read by the ORM flush guard below, and by phi_sweep.py, which clears exactly
# these columns once a day.
GUARDED_COLUMNS: dict[str, tuple[str, ...]] = {
    "offices": ("notes",),
    "personal_notes": ("text",),
    "office_closures": ("reason", "notes"),
    "office_custom_values": ("value",),
    "change_requests": ("changes_summary", "rejection_reason", "payload"),
    "support_tickets": ("subject",),
    "ticket_messages": ("body",),
    # Internal notes are `ticket_messages.body`, already guarded above.
    "teams": ("name", "description"),
    "vendor_requests": ("owner_note",),
}

# Plain prose keys that also require a string shape at submission.
PAYLOAD_TEXT_KEYS: tuple[str, ...] = ("notes", "reason")

# --- which rules read which field --------------------------------------------
#
# Prose (a note, a message, a booking-delay line) is read with all five rules.
# Directory labels can include place names beginning with "Pt.".
# Web addresses can include insurance page fragments.
PROSE_RULES: tuple[str, ...] = phi.RULE_NAMES
NAME_RULES: tuple[str, ...] = phi.IDENTIFIER_RULES
WEB_ADDRESS_RULES: tuple[str, ...] = ("ssn", "dob", "mrn")

# Every office text column a direct edit, a create or a change request
# writes, and the rules it is read with at the door (`check_office_fields`,
# and `routers/change_requests.py`'s payload walk).
OFFICE_FIELD_RULES: dict[str, tuple[str, ...]] = {
    "notes": PROSE_RULES,
    "booking_delay": PROSE_RULES,
    "website": WEB_ADDRESS_RULES,
    "provider_name": NAME_RULES,
    "specialty": NAME_RULES,
    "subspecialty": NAME_RULES,
    "location": NAME_RULES,
    "region": NAME_RULES,
    "phone": NAME_RULES,
    "fax": NAME_RULES,
    "address_line": NAME_RULES,
}

# Per-field rules for change requests, shared by submission, approval,
# ORM writes and cleanup. Unknown fields and all keys use the prose rules.
PAYLOAD_RULES = {
    **OFFICE_FIELD_RULES, "reason": PROSE_RULES, "group_name": NAME_RULES,
    "group_website": WEB_ADDRESS_RULES, "specialties": NAME_RULES, "locations": PROSE_RULES,
}


def payload_rules(path: str) -> tuple[str, ...]:
    parts = path.removeprefix("change_requests.").split(".")
    if len(parts) == 2:
        return PAYLOAD_RULES.get(parts[1], PROSE_RULES)
    if len(parts) == 3 and parts[1] == "specialties" and parts[2].isdigit():
        return NAME_RULES
    if len(parts) == 4 and parts[1] == "locations" and parts[2].isdigit():
        return OFFICE_FIELD_RULES.get(parts[3], PROSE_RULES)
    return PROSE_RULES


# The daily sweep reports account identities and administrative records
# for manual correction. Changing a login also requires the sign-in service.
REPORT_ONLY = {
    ("users", "username"), ("users", "email"), ("users", "auth_email"),
    ("organizations", "slug"), ("organizations", "name"),
    ("admin_actions", "actor"), ("admin_actions", "reason"), ("admin_actions", "target_username"),
}

GUARDED_SHORT_COLUMNS: dict[str, dict[str, tuple[str, ...]]] = {
    "offices": {k: r for k, r in OFFICE_FIELD_RULES.items() if k != "notes"},
    "users": {"display_name": PROSE_RULES, "ui_prefs": PROSE_RULES, "username": NAME_RULES,
              "email": NAME_RULES, "auth_email": NAME_RULES},
    "saved_filters": {"name": NAME_RULES, "filters": NAME_RULES},
    "regions": {"name": NAME_RULES},
    "custom_columns": {"name": NAME_RULES},
    "insurance_plans": {"name": NAME_RULES},
    "specialties": {"name": NAME_RULES},
    "subspecialties": {"name": NAME_RULES},
    "tags": {"name": NAME_RULES},
    "support_tickets": {"tech_details": PROSE_RULES, "submitted_by_name": PROSE_RULES},
    "ticket_messages": {"author_name": PROSE_RULES},
    "ticket_events": {"actor_name": PROSE_RULES, "subject_user_name": PROSE_RULES},
    "organizations": {"slug": NAME_RULES, "name": NAME_RULES},
    "admin_actions": {"actor": PROSE_RULES, "reason": PROSE_RULES, "target_username": NAME_RULES},
}

# (table, column) -> the label a person reads, in an error, a notice or the
# review screen. Never used to build a query -- purely display.
FIELD_LABELS: dict[tuple[str, str], str] = {
    ("offices", "provider_name"): "Office name",
    ("offices", "website"): "Website",
    ("offices", "booking_delay"): "Booking delay",
    ("users", "display_name"): "Display name",
    ("users", "ui_prefs"): "Display preferences",
    ("saved_filters", "name"): "Saved filter name",
    ("saved_filters", "filters"): "Saved filter",
    ("regions", "name"): "Area name",
    ("custom_columns", "name"): "Custom column name",
    ("support_tickets", "tech_details"): "Ticket technical details",
    ("change_requests", "payload.provider_name"): "Office name",
    ("change_requests", "payload.website"): "Website",
    ("change_requests", "payload.booking_delay"): "Booking delay",
    ("offices", "notes"): "Office notes",
    ("personal_notes", "text"): "Personal note",
    ("office_closures", "reason"): "Closure reason",
    ("office_closures", "notes"): "Closure notes",
    ("office_custom_values", "value"): "Custom column value",
    ("change_requests", "changes_summary"): "Change summary",
    ("change_requests", "rejection_reason"): "Rejection reason",
    ("change_requests", "payload.notes"): "Office notes",
    ("change_requests", "payload.reason"): "Reason",
    ("support_tickets", "subject"): "Ticket subject",
    ("ticket_messages", "body"): "Ticket message",
    ("teams", "name"): "Team name",
    ("teams", "description"): "Team description",
    ("vendor_requests", "owner_note"): "ReferralFinderX note",
}

for _key in OFFICE_FIELD_RULES:
    FIELD_LABELS.setdefault(("offices", _key), _key.replace("_", " ").capitalize())
for _key in PAYLOAD_RULES:
    FIELD_LABELS.setdefault(("change_requests", f"payload.{_key}"),
                            FIELD_LABELS.get(("offices", _key), _key.replace("_", " ").capitalize()))
FIELD_LABELS.update({
    ("change_requests", "payload"): "Change request",
    ("insurance_plans", "name"): "Insurance plan name",
    ("specialties", "name"): "Specialty name",
    ("subspecialties", "name"): "Subspecialty name",
    ("tags", "name"): "Tag name",
    ("support_tickets", "submitted_by_name"): "Ticket author",
    ("ticket_messages", "author_name"): "Message author",
    ("ticket_events", "actor_name"): "Ticket activity author",
    ("ticket_events", "subject_user_name"): "Ticket activity account",
})

# The Office columns (models.py) that are NOT NULL. Read by every route that
# writes an office from a request body -- PATCH /offices/{id}, POST
# /offices, and change_requests.py's submit, remap and approval backstop --
# so the set exists once here rather than being redeclared at each call site.
#
# `provider_name` has no column default: an explicit null that reached the
# database would raise `IntegrityError` the moment anything wrote it -- a
# change-request approval or a direct PATCH.
# `website` and `address_line` both default to `""`, which rescues a fresh
# INSERT (SQLAlchemy substitutes the column default for an explicit `None`
# there) but not an UPDATE, which has no default to fall back to and writes
# NULL just the same -- so both still need the same refusal.
NOT_NULLABLE_OFFICE_FIELDS = frozenset({"provider_name", "website", "address_line"})

# The rest of STATIC_FIELDS (change_requests.py) / OfficeUpdate (schemas.py):
# every other office column a direct edit or a change request can write.
# Every one of them is nullable at the database level, but "nullable" splits
# into two different meanings once an explicit `null` actually reaches a
# route. Stored as a literal database NULL, it would break every reader that
# expects a `str` there -- `OfficeOut`, `serialize_office`, the CSV export,
# the history diff -- not just for the one row, but for the whole listing it
# appears in.
#
# A TEXT column (String/Text: `specialty`, `location`, ...) has an obvious
# "empty" value it already uses everywhere else -- `""` -- so an explicit
# null here is read as "clear this field", the same as typing nothing.
NULLABLE_TEXT_OFFICE_FIELDS = frozenset({
    "specialty", "subspecialty", "location", "region", "phone", "fax",
    "booking_delay", "notes",
})

# A Status `Enum` column (`new_patients`, `pedi`, `spanish`) has no such
# built-in empty value -- `unknown` is itself a real, distinct Status a
# caller can send on purpose, not "no value" -- so there is no safe rewrite
# for a null here. It gets the same 400 a NOT NULL column does.
NULLABLE_NON_TEXT_OFFICE_FIELDS = frozenset({"new_patients", "pedi", "spanish"})


def first_explicit_null(fields: Mapping[str, object]) -> str | None:
    """The first key of `NOT_NULLABLE_OFFICE_FIELDS` that `fields` maps to
    an explicit `None`, or `None` if there isn't one. Returns the key
    rather than raising, so each call site raises its own 400 in its own
    words -- see `routers/offices.py` and `routers/change_requests.py`,
    which share this one check instead of each declaring the set and the
    loop again."""
    for key in NOT_NULLABLE_OFFICE_FIELDS:
        if key in fields and fields[key] is None:
            return key
    return None


def normalize_office_nulls(fields: MutableMapping[str, object]) -> str | None:
    """The one place every office-writing route resolves an explicit
    `null` in `fields` (an `OfficeUpdate`/`OfficeCreate.model_dump(
    exclude_unset=True)`, or the `STATIC_FIELDS` subset of a change-request
    payload or remap dict) -- called, unmodified, from PATCH
    /offices/{id}, POST /offices, change-request submit, approve-with-remap
    and the approval backstop, rather than each redeclaring which columns
    tolerate a null and which don't: one shared check, not a copy per route.

    Mutates `fields` in place: a `NULLABLE_TEXT_OFFICE_FIELDS` key mapped to
    `None` is rewritten to `""` -- exactly what every reader of that column
    already treats an absent value as (`OfficeOut`, the CSV export, the
    history diff, `phi_sweep`'s own clear action) -- so a caller's later
    `setattr`/dict-update/`Office(**fields)` needs no change of its own to
    pick up "clear this field". Every other key and value in `fields` is
    left untouched, including a key this function does not recognize (an
    insurance-plan name, a closure field) -- callers still run whatever
    other checks apply to those.

    Returns the first key that cannot be null at all, so the caller can
    raise its own 400 in its own words (the same split `first_explicit_null`
    already used): a `NOT_NULLABLE_OFFICE_FIELDS` member, checked first via
    `first_explicit_null`, or, failing that, a
    `NULLABLE_NON_TEXT_OFFICE_FIELDS` member -- a Status enum with no empty
    value of its own. `None` when `fields` held no such null."""
    bad = first_explicit_null(fields)
    if bad is not None:
        return bad
    for key in NULLABLE_NON_TEXT_OFFICE_FIELDS:
        if key in fields and fields[key] is None:
            return key
    for key in NULLABLE_TEXT_OFFICE_FIELDS:
        if key in fields and fields[key] is None:
            fields[key] = ""
    return None



# The offices table carries three check constraints (ck_offices_website_url,
# ck_offices_postal_code, ck_offices_provider_name), so a value that breaks
# one would reach the database and answer 500. The same rules, checked first,
# so the answer is a 400 in plain words. Each regex is the constraint's own,
# case and all.
_OFFICE_SHAPES = (
    ("website", re.compile(r"https?://"), "match",
     "website must start with http:// or https://"),
    ("postal_code", re.compile(r"[0-9]{5}(-[0-9]{4})?"), "fullmatch",
     "postal_code must be a five-digit ZIP or ZIP+4 (12345 or 12345-6789)"),
)


def office_shape_problem(fields: Mapping[str, object]) -> str | None:
    """The plain-words refusal for the first office field in `fields` that
    the table's check constraints would refuse, or None. Run after
    `normalize_office_nulls` (a null is that function's to answer); a key
    that is absent or not a string is left to the callers' own checks."""
    for key, rule, how, words in _OFFICE_SHAPES:
        value = fields.get(key)
        if isinstance(value, str) and value != "" and getattr(rule, how)(value) is None:
            return words
    name = fields.get("provider_name")
    if isinstance(name, str) and (name == "" or name != name.strip(" ")):
        return "provider_name cannot be empty or start or end with a space"
    return None


# --- the refusal ---------------------------------------------------------------

def _top_level(field: str) -> str:
    """The first, fixed segment of a `check_value` path -- source code chose
    it (`"payload"`, `"packet"`, `"custom"`, ...), never a client. Everything
    after the first `.` was built by joining dict keys and list indices a
    client controls completely, so it is never safe to repeat back:
    `phi_refused`'s `loc` and `str(PhiRefused)` carry no client-built path,
    the same discipline `main._mask_dynamic_loc` applies to a validation
    422's `loc`."""
    return field.split(".", 1)[0]


class PhiRefused(Exception):
    """Raised the moment patient-shaped text is found, before anything is
    written. Carries the field it was found in and which rules matched --
    never the text, never the sample.

    `others` names any additional fields a batched `check_fields` call also
    refused, so a caller that wants to mention "and 2 other fields" can.
    """

    def __init__(self, field: str, rules: Sequence[str], labels: Sequence[str],
                 others: Sequence[str] = ()):
        self.field = field
        self.rules: tuple[str, ...] = tuple(rules)
        self.labels: tuple[str, ...] = tuple(labels)
        self.others: tuple[str, ...] = tuple(others)
        super().__init__(str(self))

    def __str__(self) -> str:  # never the text, and never the client-built path
        # `self.field` can be a dotted path check_value built by joining a
        # client's own dict keys (`payload.Synthetic DOB.01/01/1900`) --
        # exactly the same shape a submitted value would be, and `str()` of
        # this exception reaches script tracebacks and log lines a plain
        # value never would. Only the fixed top-level
        # field this walk started from is ever safe to repeat here.
        return f"{_top_level(self.field)}: {', '.join(self.rules)}"


class PhiPayloadTooDeep(Exception):
    """Raised by `check_value` the moment a walk passes MAX_WALK_DEPTH,
    before any deeper string is looked at. Carries only the top-level field
    name the walk started from -- never the path that went too deep, which
    could itself be built from attacker-chosen keys. Never a recursion
    error or a 500: the walk in `check_value` is iterative, so this is a
    deliberate bound, not a crash."""

    def __init__(self, field: str):
        self.field = field
        super().__init__(field)


class InvalidText(Exception):
    """Raised by `check_text` (and so by `check_value`, `check_fields`, and
    the ORM flush guard) the moment a string cannot be stored or served at
    all, before `phi.detect` ever looks at it -- a lone UTF-16 surrogate
    code point with no partner, the shape a JSON `\\ud800`-style escape with
    no matching low surrogate produces. Python happily holds one in a
    `str`, but it is not valid Unicode text: it cannot be encoded as UTF-8.
    SQLite's driver silently accepts it; Postgres' psycopg2 raises
    `UnicodeEncodeError` deep in the driver the moment it tries to encode the
    value for the wire -- before any SQL is even sent, so the `DBAPIError`
    middleware (`main.db_error_guard`) would never see it and the request
    would answer an uncaught 500. So a lone surrogate in any free-text field
    answers 400 at the door, never a driver error. Carries only the
    top-level field name, the same discipline `PhiRefused` keeps -- never
    the text."""

    def __init__(self, field: str):
        # Masked the same way `PhiPayloadTooDeep` and `PhiRefused.__str__`
        # are: `check_text`'s `field` argument is `check_value`'s walked
        # `path` when called from inside a walk, which can be built from a
        # client's own dict keys past the first segment. Only the fixed
        # top-level field this walk started from is ever safe to carry --
        # here or in the 400 body `main._invalid_text_handler` builds from
        # it.
        self.field = _top_level(field)
        super().__init__(self.field)


class TextTooLong(Exception):
    """Raised by `check_text` (and so by `check_value`, `check_fields`, and
    the ORM flush guard) the moment a string is longer than
    `phi.MAX_INPUT_CODEPOINTS`. `phi.detect` itself never scans anything past
    that ceiling: it answers one `too_long` finding instead, because a value
    the heuristic never read must not be stored as if it had been judged
    clean (a padded synthetic SSN in `payload.notes`, say, or in a custom
    column value).

    The ceiling is checked here, in `check_text`, before `phi.detect` is
    ever called -- the same way `app/phi_sweep.py`'s own `_bounded_findings`
    checks it for the daily sweep, and the way `phi.detect`'s own docstring
    names both as the two callers meant to check it themselves. Carries only the
    top-level field name, the same discipline `PhiRefused`/`InvalidText`
    keep -- never the text, never its length. `str()` names the shape
    ("... is too long") without either, so a caller or a log line that
    prints the exception still leaks nothing."""

    def __init__(self, field: str):
        self.field = _top_level(field)
        super().__init__(f"{self.field} is too long")


def _has_lone_surrogate(value: str) -> bool:
    """Whether `value` contains a UTF-16 surrogate code point (U+D800 to
    U+DFFF) on its own. A valid Python `str` built from a well-formed
    surrogate *pair* never leaves one of these behind -- the pair combines
    into a single astral code point once parsed -- so this only ever fires
    on an actual lone surrogate, which is exactly the shape a driver cannot
    encode."""
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


# A NUL byte (U+0000) is the other value a Postgres driver refuses to
# encode. It has no check here, on purpose: the request-level
# `reject_null_bytes` middleware (app/main.py) sits in front of every route
# and refuses a NUL byte before FastAPI ever parses the body into the strings
# this module sees. A field-shaped check here would duplicate that, at a
# point in the request that is already too late to be the first refusal.


def field_findings(value: str, rules=None):
    """Read URL parameters in both their stored and decoded forms."""
    findings = phi.detect(value, rules)
    if rules == WEB_ADDRESS_RULES and not findings:
        decoded = unquote_plus(value).replace("=", " ")
        if decoded != value:
            return phi.detect(decoded, rules)
    return findings


def check_text(field: str, value: object, *, rules: Container[str] | None = None) -> None:
    """Refuse `value` if it looks like patient identifiers, if it cannot be
    stored or served at all (see `InvalidText`), or if it is longer than
    `phi.MAX_INPUT_CODEPOINTS` (see `TextTooLong`). A no-op for anything
    that isn't a non-trivial string -- `None`, an int, a short string --
    exactly the values `phi.detect` already treats as nothing to scan (see
    `phi.MIN_SCAN_CHARS`); the lone-surrogate and too-long checks both run
    first and are not subject to that floor, since either defect is already
    the whole story regardless of how short or long the rest of the string
    is.

    The length check runs before `phi.detect` is ever called --
    `phi.detect` never scans past its own ceiling, so the door answers a
    named "too long" refusal itself. See `TextTooLong`.

    `rules` names the rules to read the value with (`NAME_RULES`,
    `WEB_ADDRESS_RULES`, ...); left as None, all five."""
    if not isinstance(value, str):
        return
    if _has_lone_surrogate(value):
        raise InvalidText(field)
    if len(value) > phi.MAX_INPUT_CODEPOINTS:
        raise TextTooLong(field)
    findings = field_findings(value, rules)
    if not findings:
        return
    raise PhiRefused(field, [f.rule for f in findings], [f.label for f in findings])


def check_fields(values: Mapping[str, object]) -> None:
    """Refuse the first field in `values` that looks like patient identifiers,
    naming every other refused field on `PhiRefused.others`.

    Every explicit call site in this application calls this (or `check_text`
    for a single field) before any database work.
    """
    first: PhiRefused | None = None
    other_fields: list[str] = []
    for field, value in values.items():
        try:
            check_text(field, value)
        except PhiRefused as exc:
            if first is None:
                first = exc
            else:
                other_fields.append(exc.field)
    if first is not None:
        raise PhiRefused(first.field, first.rules, first.labels, tuple(other_fields))


def check_value(
    field: str, value: object, *, exclude: Container[str] = frozenset(),
    judge: Callable[[str], bool | tuple[str, ...]] | None = None,
    rules: Container[str] | None = None,
    key_rules: Container[str] | None = None,
) -> None:
    """Check every string and dict key in a nested value.

    Depth, length and encoding checks apply regardless of field rules.
    Exact strings in `exclude` are already stored values. The optional
    `judge` selects the rules for a leaf by its dotted path. True uses
    the supplied rules, False skips detection and a tuple selects a subset.
    Keys use `key_rules` when given, else the supplied rules (all five by
    default). A key in an office's insurance or custom map, or in a
    change-request payload, is a plan or column name, so those callers pass
    `NAME_RULES`: a plan the catalog accepted is never refused as a key.

    Change requests use `payload_rules` for office fields, sites and
    specialty lists. Response locations mask user-supplied path segments.
    """
    stack: list[tuple[str, object, int]] = [(field, value, 0)]
    while stack:
        path, val, depth = stack.pop()
        if depth > MAX_WALK_DEPTH:
            raise PhiPayloadTooDeep(field)
        if isinstance(val, str):
            if _has_lone_surrogate(val):
                raise InvalidText(path)
            if len(val) > phi.MAX_INPUT_CODEPOINTS:
                raise TextTooLong(path)
            if val in exclude:
                continue
            verdict = True if judge is None else judge(path)
            if verdict:
                check_text(path, val, rules=rules if verdict is True else verdict)
        elif isinstance(val, dict):
            for k, v in val.items():
                if isinstance(k, str):
                    if _has_lone_surrogate(k):
                        raise InvalidText(path)
                    if k not in exclude:
                        check_text(path, k, rules=rules if key_rules is None else key_rules)
                stack.append((f"{path}.{k}", v, depth + 1))
        elif isinstance(val, (list, tuple)):
            for i, item in enumerate(val):
                stack.append((f"{path}.{i}", item, depth + 1))
        # everything else (int, float, bool, None, ...) -- nothing to scan


def check_office_fields(fields: Mapping[str, object], *, current: object | None = None) -> None:
    """Each office text field in `fields` (an `OfficeCreate`/`OfficeUpdate`
    dump) under its own rules (`OFFICE_FIELD_RULES`); `specialties`, a list
    of names, under the name rules. On an edit (`current`, the office as
    stored), a value the office already holds passes, so a client that
    resends an unchanged field is not refused for text it did not type. Runs
    before anything is written."""
    for key, rules in OFFICE_FIELD_RULES.items():
        value = fields.get(key)
        if not isinstance(value, str):
            continue
        if current is not None and getattr(current, key, None) == value:
            continue
        check_text(key, value, rules=rules)
    names = fields.get("specialties")
    if isinstance(names, list):
        for name in names:
            check_text("specialties", name, rules=NAME_RULES)


def safe_label(value: str | None, rules=NAME_RULES) -> str:
    """Keep a stored match out of notices and report labels."""
    if not value or len(value) > phi.MAX_INPUT_CODEPOINTS or phi.detect(value, rules):
        return ""
    return value


def name_value(value: object, info) -> object:
    """A pydantic field validator: `check_text` under `NAME_RULES`, naming
    the model's own field. A refusal is the usual 422 `phi_refused`; the
    value is returned unchanged."""
    check_text(info.field_name, value, rules=NAME_RULES)
    return value


def prose_value(value: object, info) -> object:
    """Check a typed string or JSON tree including its keys."""
    check_value(info.field_name, value)
    return value


def name_tree_value(value: object, info) -> object:
    """A pydantic field validator for a JSON tree of directory labels (a saved
    filter: search words, office names, plan names), keys and leaves under
    `NAME_RULES`. Those words are the directory's own vocabulary, and an
    office name may start with a patient marker."""
    check_value(info.field_name, value, rules=NAME_RULES)
    return value


def iter_strings(value: object) -> Iterator[str]:
    """Every string `value` contains -- every dict key and every leaf string
    value, at any depth, in no particular order. No path, no depth cap:
    built for collecting the small set of text already sitting on a stored
    row (for `check_value`'s `exclude`, bounded by that row's own ceilings),
    not for judging an untrusted shape a client just sent -- see
    `check_value` for that.
    """
    stack: list[object] = [value]
    while stack:
        val = stack.pop()
        if isinstance(val, str):
            yield val
        elif isinstance(val, dict):
            for k, v in val.items():
                if isinstance(k, str):
                    yield k
                stack.append(v)
        elif isinstance(val, (list, tuple)):
            stack.extend(val)


_STRIP_PREFIX = "Looks like "


def _short(label: str) -> str:
    return label[len(_STRIP_PREFIX):] if label.startswith(_STRIP_PREFIX) else label


def refusal_message(labels: Sequence[str]) -> str:
    """"Not saved. This looks like a Social Security number. Remove patient
    identifiers and try again." Built from the labels alone -- never the
    sample, never the field's own text."""
    parts = [_short(l) for l in labels]
    if len(parts) == 1:
        joined = parts[0]
    else:
        joined = ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"Not saved. This looks like {joined}. Remove patient identifiers and try again."


# Matches `main._MASKED_LOC_SEGMENT` -- the two are independent constants
# (this module never imports `main`, which imports this one) but must read
# identically, since both mask the same `loc` shape for the same reason.
_MASKED_LOC_SEGMENT = "*"


def _masked_loc_field(field: str) -> str:
    """`field` for `loc`, with every client-built segment past the fixed
    top-level one collapsed to `*` -- the same flat masking
    `main._mask_dynamic_loc` gives a validation 422's `loc` past its own
    fixed prefix. `check_value` reports a match three levels into `payload`
    as `payload.locations.0.location`; echoing that back would put a
    client's own dict keys (`payload.Synthetic DOB.01/01/1900`) in the
    response body it was refused for."""
    top, sep, _rest = field.partition(".")
    return f"{top}.{_MASKED_LOC_SEGMENT}" if sep else top


def refusal_response(request, exc: PhiRefused):
    """The FastAPI exception handler for `PhiRefused`. Mirrors FastAPI's own
    422 validation shape (`detail: [{type, loc, msg}, ...]`) so the web app
    renders it the same way, with no change of its own.
    Carries no `input`, no `sample`, no offsets -- only the field, the rule
    names and the message built from the labels. `loc` never carries a
    client-built path past the fixed top-level field -- see
    `_masked_loc_field`."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=422,
        content={
            "detail": [{
                "type": "phi_refused",
                "loc": ["body", _masked_loc_field(exc.field)],
                "msg": refusal_message(exc.labels),
                "rules": list(exc.rules),
            }]
        },
    )


# --- the backstop: an ORM flush guard ------------------------------------------
#
# Registered once, at class level, on `sqlalchemy.orm.Session` itself rather
# than on any one `sessionmaker` -- so it covers the app's own SessionLocal,
# the test suite's own sessionmaker, and any code that opens `Session(engine)`
# directly (the admin command, snapshot restore, approval copying). See
# app/db.py, which imports this module for exactly that effect.
#
def _check_payload_column(table: str, value: object, old: object = None) -> None:
    """Check new keys and changed subtrees independently of untouched siblings."""
    root = f"{table}.payload"
    if not isinstance(value, dict):
        check_value(root, value, key_rules=NAME_RULES)
        return
    previous = old if isinstance(old, dict) else {}
    for key, item in value.items():
        if key in previous and previous[key] == item:
            continue
        check_text(root, key, rules=NAME_RULES)
        # Only fixed field names can appear in exception attributes.
        field = key if key in PAYLOAD_RULES else "other"
        check_value(f"{root}.{field}", item, judge=payload_rules, key_rules=NAME_RULES)


def _check_short(table: str, column: str, value: object, rules: tuple[str, ...]) -> None:
    """One GUARDED_SHORT_COLUMNS value: a string under its rules, a JSON
    value string by string (`check_value`)."""
    check_value(f"{table}.{column}", value, rules=rules)


def _check_new(obj) -> None:
    table = getattr(type(obj), "__tablename__", None)
    for column, rules in GUARDED_SHORT_COLUMNS.get(table, {}).items():
        _check_short(table, column, getattr(obj, column, None), rules)
    columns = GUARDED_COLUMNS.get(table)
    if not columns:
        return
    for column in columns:
        value = getattr(obj, column, None)
        if column == "payload":
            _check_payload_column(table, value)
            continue
        check_text(f"{table}.{column}", value)


def _committed_column_value(session, obj, column: str) -> object:
    """The value `column` holds in the database right now, for the row
    `obj` maps to -- read with a fresh `SELECT` on this same flush's own
    connection, rather than through SQLAlchemy's own attribute history.

    That history is not usable here: every real writer of a guarded JSON
    column in this codebase pairs a plain reassignment with
    `sqlalchemy.orm.attributes.flag_modified` (`app/phi_sweep.py`,
    `app/routers/change_requests.py`) -- `flag_modified` exists precisely
    for a value SQLAlchemy cannot reliably diff on its own (an in-place
    container mutation), and it does that by discarding the attribute's
    recorded "old" value the moment it is called, so `history.deleted` is
    empty for exactly the callers this needs to check (confirmed
    empirically: `get_history(obj, "payload", passive=PASSIVE_OFF)` still
    returns `deleted=()` after a plain `obj.payload = new; flag_modified(...)`,
    even though the prior value was already loaded into memory).

    A direct `SELECT` sidesteps that: `before_flush` runs before this
    flush's own UPDATE is emitted, so a read on the session's own
    connection sees exactly what the row held going into this write --
    including a value this same transaction already flushed earlier and
    has not yet committed, since it is read on that same connection."""
    identity = inspect(obj).identity
    if not identity:
        return None
    table = type(obj).__table__
    pk_columns = list(table.primary_key.columns)
    where = [col == val for col, val in zip(pk_columns, identity)]
    row = session.connection().execute(select(table.c[column]).where(*where)).first()
    return row[0] if row is not None else None


def _check_dirty(session, obj) -> None:
    table = getattr(type(obj), "__tablename__", None)
    state = inspect(obj)
    for column, rules in GUARDED_SHORT_COLUMNS.get(table, {}).items():
        attr_state = state.attrs.get(column)
        if attr_state is None or not attr_state.history.has_changes():
            continue
        _check_short(table, column, getattr(obj, column, None), rules)
    columns = GUARDED_COLUMNS.get(table)
    if not columns:
        return
    for column in columns:
        attr_state = state.attrs.get(column)
        if attr_state is None or not attr_state.history.has_changes():
            continue
        value = getattr(obj, column, None)
        if column == "payload":
            old = _committed_column_value(session, obj, column)
            _check_payload_column(table, value, old)
            continue
        check_text(f"{table}.{column}", value)


def _guard(session, flush_context, instances) -> None:
    """`before_flush`: runs before any SQL for this flush is emitted, so a
    refusal here leaves nothing behind -- no partial insert, no partial
    update.

    `session.new` (about-to-be-inserted rows) is checked in full. `session.
    dirty` (already-persisted rows being updated) is checked only on the
    columns whose *history actually changed* -- a status flip on a row that
    already holds a stored match must still save; the daily sweep is what
    clears that row, not this guard."""
    for obj in list(session.new):
        _check_new(obj)
    for obj in list(session.dirty):
        _check_dirty(session, obj)


event.listen(Session, "before_flush", _guard)
