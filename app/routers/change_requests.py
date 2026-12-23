from datetime import date as _date
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from .. import (  # link_scheme: the one website rule
    age_filter,
    ages,
    audit,
    clinic_tags,
    engine_user,
    geo_write,
    link_scheme,
    markup_guard,
    normalize_office,
    office_rename,  # a copied office keeps the shared directory's name
    phi_guard,
    reserved_read,
    scheduled_closures,
    specialty_links,
    teams_access,  # noqa: F401  (unused here; kept so the router loads the same modules as before)
    touch,
)
from .. import snapshots as snapshot_store  # the clinic's list lock
from ..auth import require_role
from ..db import get_db
from ..lead_keys import (
    LEAD_KEYS,
    check_same_group_office,
    validate_changed_lead_keys,
    validate_lead_keys,
)
from ..lead_keys import URL_MAX as LEAD_URL_MAX
from ..models import (
    UNREVIEWED_CHANGE_TYPES,
    AgeRange,
    ChangeRequest,
    Office,
    OfficeClosure,
    Role,
    Status,
    User,
)
from ..new_values import new_values_in, page_known, pending_value_index
from ..notifications import create_notification
from ..phone import canonicalise_fields
from ..schemas import (
    MAX_ADDRESS_LINE,
    MAX_BOOKING_DELAY,
    MAX_BULK_OFFICES,
    MAX_CLOSURE_REASON,
    MAX_FAX,
    MAX_LOCATION,
    MAX_OFFICE_NOTES,
    MAX_PHONE,
    MAX_PROVIDER_NAME,
    MAX_REGION,
    MAX_SPECIALTY,
    MAX_SUBSPECIALTY,
    MAX_WEBSITE,
    ChangeRequestCreate,
    ChangeRequestOut,
    RejectIn,
)
from ..system_name import SYSTEM_NAME
from ..unique_clash import lock_rows
from .offices import _apply_insurance_and_custom


class RemapApproveIn(BaseModel):
    """The request body `/change-requests/{id}/approve` accepts.

    `remap` is typed `dict[str, Any]` rather than `dict[str, str]`: with the
    narrower type, pydantic refuses a non-string correction (a list, a dict)
    with its own generic 422 before the route body runs, instead of the plain
    400 `_reject_non_string_fields` gives `notes`/`reason` elsewhere in this
    file. The route validates every value below -- the same discipline
    `ChangeRequestCreate.payload` gets.
    """
    remap: dict[str, Any] = {}
    # Per checked field, `"verified"` (use the checked value) or `"typed"` (keep
    # what the clinic typed). Never a value: the server copies the stored checked value itself,
    # and anything else a client sends beside it is ignored. Shape is checked by the route (400),
    # not by pydantic (422). Missing = a plain approve.
    take: Any = {}

router = APIRouter(prefix="/change-requests", tags=["change-requests"])

STATIC_FIELDS = {
    "provider_name", "specialty", "subspecialty", "location", "region",
    "phone", "fax", "new_patients", "pedi", "spanish", "booking_delay", "notes", "website",
    # The street, filled by the harvest. A field, not a plan.
    "address_line",
}

# Where an `add_offices` request keeps its per-site list. It lives inside the
# payload rather than in a column of its own so this needs no migration, which
# means every scan that reads "any key that isn't a static field is an insurance
# plan name" has to know to skip it -- otherwise the site list is validated as a
# plan Status and reported to the steward as a new insurance plan called
# "locations".
SITES_KEY = "locations"

# Where a harvest fill keeps its provenance -- who collected the value, who
# checked it, which file held it, who applied it. In the payload for the same
# reason as SITES_KEY (no migration), and skipped for the same reason: it is
# not a field the office has.
PROVENANCE_KEY = "_provenance"

# Payload keys that are not insurance-plan names. The two age keys are never
# read as a plan: not at submit, not at approval, not in history, not as a
# new value. `specialties` is the same -- a non-plan key everywhere (never an
# insurance plan, never validated as a Status).
#
# The three lead keys (`LEAD_KEYS`, app/lead_keys.py) are reserved the same way and
# nowhere else: never in STATIC_FIELDS, so approve never writes one to an office.
RESERVED_PAYLOAD_KEYS = STATIC_FIELDS | {SITES_KEY, normalize_office.SPECIALTIES_KEY} | set(
    age_filter.AGE_PAYLOAD_KEYS) | LEAD_KEYS | set(geo_write.GEO_KEYS)
# `town` ('town:<geoid>') and `place` ('place:<geoid>:<key>') are the typed town a request files its
# office by, at the top of the payload or in each add_offices site. Never an insurance plan, never an office column:
# approval resolves them through app/geo_write.py (town_id, place_alias_id, location text).

# The STATIC_FIELDS whose Office column (models.py) is NOT NULL. An explicit
# null for one of these must never reach `setattr(office, ...)`: stored on a
# Pending row, it would fail as an `IntegrityError` the moment approval wrote
# it, and answer a generic 500.
#
# The same set `phi_guard.NOT_NULLABLE_OFFICE_FIELDS` declares -- aliased
# rather than redeclared, so the office-writing routes in offices.py and the
# door here can never drift apart on which columns these are: one shared
# check does it, not a copy per route. Kept here mostly for readers of this
# file; every call site resolves a null through
# `phi_guard.normalize_office_nulls`, which also covers the other eleven
# STATIC_FIELDS keys -- a nullable TEXT column's null becomes "" there, since
# a literal database NULL would fail the next reader with a 500 (see
# NULLABLE_TEXT_OFFICE_FIELDS and NULLABLE_NON_TEXT_OFFICE_FIELDS in
# phi_guard.py).
NOT_NULLABLE_STATIC_FIELDS = phi_guard.NOT_NULLABLE_OFFICE_FIELDS

# Every STATIC_FIELDS key is a plain string column on Office (or, for
# STATUS_STATIC_FIELDS, a Status enum whose members are themselves strings --
# see models.py), plus "reason" (closure metadata and PAYLOAD_TEXT_KEYS, never
# a static office field). A non-null, non-string value for any of these -- an
# integer `location`, say -- would otherwise reach storage and crash later,
# deep inside `new_values_in`, the first time anything listed the queue (an
# AttributeError on `.strip()`, a 500 on a route the submitter never
# touched). Checked by shape, before either `phi_guard` check or
# `_validate_payload_statuses` runs, so a bad type never reaches a walk or a
# status-vocabulary check that assumes a string either
# (`_validate_payload_statuses`'s `value not in valid` raises `TypeError` on
# an unhashable list/dict otherwise).
_TEXT_TYPE_CHECKED_KEYS = STATIC_FIELDS | set(phi_guard.PAYLOAD_TEXT_KEYS)


def _reject_non_string_fields(fields: dict, allowed_keys: frozenset | set) -> None:
    """400, naming only the key, for any non-null value among `allowed_keys`
    present in `fields` that is not a string.

    An explicit null is not this function's concern: every call site below
    runs `phi_guard.normalize_office_nulls(fields)` first, which has already
    rewritten a null on any `NULLABLE_TEXT_OFFICE_FIELDS` key to `""` and
    raised its own 400 for a null on a `NOT_NULLABLE_OFFICE_FIELDS` or
    `NULLABLE_NON_TEXT_OFFICE_FIELDS` key -- the one shared check
    `routers/offices.py`'s direct-edit routes use too. So by the time this
    runs, `fields` holds no null on any STATIC_FIELDS key; a null on some other
    allowed key (`reason`, closure metadata) is not this function's business
    and is skipped -- that column defaults to "" and accepts one downstream.

    Shared by submit (the full payload) and by approve (its rebuilt
    `static_updates`, so a null or a non-string value an older Pending row
    holds is still caught, and a steward's remap gets the same shape check as
    a submitted payload)."""
    for key in allowed_keys:
        if key not in fields:
            continue
        value = fields[key]
        if value is None:
            continue
        if not isinstance(value, str):
            raise HTTPException(400, f"{key} must be text")


_judge_payload_value = phi_guard.payload_rules


# The two lifecycle change types. Their payload is closure metadata rather than
# a map of office fields, so they bypass the insurance-status validation that
# every other type needs -- a payload key of "reason" is not a plan name.
LIFECYCLE_TYPES = {"close_office", "reopen_office"}

CLOSURE_FIELDS = {"closed_on", "reason", "notes", "successor_office_id"}


def _is_site_leaf_field(field: str) -> bool:
    """Whether `field` is one remap entry's own dotted path to a single
    site's town or region -- `"locations.<i>.location"` or
    `"locations.<i>.region"` -- the shape `new_values_in` reports a site
    field under. Module level (not nested in `approve_change_request`) so
    `_remap_field_label` below can share it without duplicating the split."""
    parts = field.split(".")
    return len(parts) == 3 and parts[0] == SITES_KEY and parts[2] in ("location", "region", *geo_write.GEO_KEYS)


# The remap keys safe to repeat back in a 400: a closed, hardcoded
# vocabulary, exactly like `_reject_non_string_fields`'s `allowed_keys` --
# never a name a client typed. Everything else reaching
# `_reject_non_string_remap_values` (an insurance-plan name, or a stray key
# that is not even in the request's own payload and will simply be dropped a
# few lines below) is exactly as attacker-controlled as a submitted value,
# so it is never named in an error (no typed value or key is ever named --
# the same discipline this file's other validators keep).
_SAFE_REMAP_FIELD_NAMES = STATIC_FIELDS | set(phi_guard.PAYLOAD_TEXT_KEYS) | CLOSURE_FIELDS | set(geo_write.GEO_KEYS)


def _remap_field_label(field: str) -> str:
    if field in _SAFE_REMAP_FIELD_NAMES:
        return field
    if _is_site_leaf_field(field):
        return f"{SITES_KEY}.<i>.{field.rsplit('.', 1)[-1]}"
    return "one correction in this request"


def _reject_non_string_remap_values(remap: dict) -> None:
    """400, naming the key only when it comes from a fixed, safe vocabulary
    (`_remap_field_label`), for any non-null `remap` value that is not
    text. Applied to every remap key but `SITES_KEY` itself -- a static
    office field, a site's own town or region
    (`locations.<i>.location`/`.region`), an insurance-plan status, and a
    closure field are each a single scalar the submit door would itself
    refuse a container for, and `_validate_sites`/
    `_validate_payload_statuses`/`_validate_closure_payload` below all
    assume a string once this has run. `SITES_KEY` alone (a wholesale
    replacement of the whole site list) is a list of site dicts by design;
    each entry is validated by `_validate_sites` after the swap.

    An explicit null is handled before this ever runs -- the caller calls
    `phi_guard.normalize_office_nulls(remap)` first, the same shared
    function `routers/offices.py` and this file's submit and approval-
    backstop sites all call, so a null on a `NOT_NULLABLE_OFFICE_FIELDS` or
    `NULLABLE_NON_TEXT_OFFICE_FIELDS` key is already refused and a null on a
    `NULLABLE_TEXT_OFFICE_FIELDS` key is already `""` by the time this
    function sees `remap`. A null on some other key (a closure field, an
    insurance-plan name) is left alone here.

    Why a shape check and not `phi_guard.check_fields`: that calls
    `check_text` on each value -- a silent no-op on anything that is not
    already a `str` -- so a list or dict here
    (`{"locations.0.location": ["<match>"]}`, `{"Ashcombe Health": ["declined"]}`)
    would never be looked at, and would be written straight into
    `change_requests.payload` and, through a `str()` on read, into an
    office's `location`/`region` column and a `location_mappings` row every
    user in the org is served -- unjudged."""
    for field, value in remap.items():
        if field == SITES_KEY:
            continue
        if value is None:
            continue
        if not isinstance(value, str):
            raise HTTPException(400, f"{_remap_field_label(field)} must be text")


# A direct PATCH or POST /offices refuses an over-length `notes` (or any
# other STATIC_FIELDS text field) with pydantic's own `Field(max_length=...)`
# on `OfficeUpdate` -- but approve-with-remap writes a corrected value
# straight onto the office or closure row, so it needs the same ceiling:
# without it, a 4,001-character `notes` remap would be approved and written
# when the same string PATCHed directly answers 422.
#
# One map from a remappable field's name to the schema ceiling the field it
# writes already has (`OfficeUpdate`'s own `Field(max_length=...)` for the
# eleven STATIC_FIELDS text columns, plus `address_line` and the closure
# `reason` -- see `MAX_ADDRESS_LINE`/`MAX_CLOSURE_REASON` in schemas.py),
# rather than a length check duplicated at every remap call site or a
# second, drifting copy of every `MAX_*` constant. `notes` covers both
# `offices.notes` (every change type but the two lifecycle ones) and
# `office_closures.notes` (close_office/reopen_office) -- the same ceiling
# either way, since neither has a stricter one of its own. A field this map
# does not name (an insurance-plan status, `closed_on`,
# `successor_office_id`) is not a free-text column and is left alone here;
# each of those has its own narrower validator elsewhere in this file.
REMAP_FIELD_MAX_LENGTH: dict[str, int] = {
    "provider_name": MAX_PROVIDER_NAME,
    "specialty": MAX_SPECIALTY,
    "subspecialty": MAX_SUBSPECIALTY,
    "location": MAX_LOCATION,
    "region": MAX_REGION,
    "phone": MAX_PHONE,
    "fax": MAX_FAX,
    "booking_delay": MAX_BOOKING_DELAY,
    "notes": MAX_OFFICE_NOTES,
    "website": MAX_WEBSITE,
    "address_line": MAX_ADDRESS_LINE,
    "reason": MAX_CLOSURE_REASON,
}


def _remap_field_max_length(field: str) -> Optional[int]:
    """The ceiling `field` (a `remap` key) is bound to, or `None` for a
    field this map does not cover. A site's own town or region
    (`locations.<i>.location`/`.region`) reads its leaf name's own entry --
    `location`/`region` -- the same ceiling `_validate_sites` would want a
    submitted site held to, since `REMAP_FIELD_MAX_LENGTH` already has both
    names for the flat STATIC_FIELDS case."""
    if field in REMAP_FIELD_MAX_LENGTH:
        return REMAP_FIELD_MAX_LENGTH[field]
    if _is_site_leaf_field(field):
        return REMAP_FIELD_MAX_LENGTH.get(field.rsplit(".", 1)[-1])
    return None


def _reject_oversized_remap_values(remap: dict) -> None:
    """400, naming only the key (via `_remap_field_label`, the same
    vocabulary `_reject_non_string_remap_values` already uses -- never the
    value, never its length), for any `remap` string longer than the
    ceiling the field it writes already has. Runs after
    `_reject_non_string_remap_values`, so every value here is already
    `None` or a plain `str`; `None` and every field this map does not cover
    are left alone."""
    for field, value in remap.items():
        if not isinstance(value, str):
            continue
        limit = _remap_field_max_length(field)
        if limit is not None and len(value) > limit:
            raise HTTPException(400, f"{_remap_field_label(field)} is too long")


def _reject_oversized_stored_values(fields: dict) -> None:
    """The approval backstop for a value no remap touched:
    `_reject_oversized_remap_values` only looks at a steward's correction,
    so a request approved with **no** remap at all -- the ordinary case --
    would write a payload value straight onto the office or closure row with
    no length check of its own, even though `REMAP_FIELD_MAX_LENGTH` names
    the ceiling a direct PATCH holds that same field to. Reads the same map,
    over whatever is actually about to be written (a stored payload value,
    remapped or not), and names only the key -- never the value, never its
    length."""
    for field, value in fields.items():
        if not isinstance(value, str):
            continue
        limit = _remap_field_max_length(field)
        if limit is not None and len(value) > limit:
            raise HTTPException(400, f"{_remap_field_label(field)} is too long")


def _own_office_or_404(db: Session, org_id: str, office_id: int) -> Office:
    """The caller's own (shown) office `office_id`, else a 404 that reads the same whether the office belongs to
    another organization or does not exist at all."""
    office = db.query(Office).filter(
        Office.id == office_id, Office.org_id == org_id, reserved_read.shown(org_id)
    ).first()
    if office is None:
        raise HTTPException(404, "Office not found")
    return office


def _validate_closure_payload(payload: dict) -> None:
    """A closure request proposes why and when, not what to overwrite."""
    unknown = set(payload) - CLOSURE_FIELDS
    if unknown:
        # Names the *count*, never the key text itself -- an unknown field
        # name is exactly as attacker-controlled as a value would be, and the
        # door check above already runs over every payload key before this
        # validator can ever see one that matches a rule.
        raise HTTPException(400, f"This request names {len(unknown)} field(s) a closure request cannot carry.")
    closed_on = payload.get("closed_on")
    if closed_on is not None and not isinstance(closed_on, str):
        # A list or a dict here would reach `.strip()` below and crash with an
        # uncaught AttributeError -- a 500. Refused by shape, before the value is
        # touched.
        raise HTTPException(400, "closed_on must be a date in YYYY-MM-DD form")
    raw = (closed_on or "").strip()
    if raw:
        try:
            parsed = _date.fromisoformat(raw)
        except ValueError:
            raise HTTPException(400, "closed_on must be a date in YYYY-MM-DD form")
        # A later day is a scheduled closure (approved now, in effect on that day, Eastern),
        # up to one year ahead. "Today" is the Eastern day, one helper (scheduled_closures.today_eastern).
        if parsed > scheduled_closures.latest_closing_day(scheduled_closures.today_eastern()):
            raise HTTPException(400, scheduled_closures.TOO_FAR)
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        # Same shape-before-content reasoning as `closed_on` just above: a
        # stored list or dict here would reach `.strip()` a line down and crash
        # with an uncaught AttributeError. This validator runs on both submit
        # and a remap-approve (`approve_change_request`'s `if body.remap:`
        # branch), so it also covers a request whose `reason` that remap never
        # touched.
        raise HTTPException(400, "reason must be text")
    if not (reason or "").strip():
        raise HTTPException(400, "Give a reason so the reviewer knows why this office is closing")
    notes = payload.get("notes")
    if notes is not None and not isinstance(notes, str):
        # `notes` is optional and has no non-empty rule of its own, but the
        # same non-string value read straight off the stored payload at
        # approval (`closure.notes = ...strip()`) would crash the same way.
        raise HTTPException(400, "notes must be text")


def closure_values(db: Session, payload: dict, office: Office, org_id: str, *,
                   successor_may_lapse: bool = False) -> dict:
    """What a `close_office` payload closes the office with, through every guard approval holds it to, before
    anything is written: its shape (`_validate_closure_payload`), the successor (`_resolve_successor`), the
    stored-length backstop and the page-code backstop. `closed_on` is a date, or None when none was given.

    Shared by the approval and the hourly pass (app/scheduled_closures.py), so both close an
    office from the same values. With `successor_may_lapse` (the pass), a successor that no longer resolves becomes
    None instead of a refusal: the closure was already approved."""
    # Re-validated here even when an approval's remap never ran: a Pending row holding a non-string `reason` or
    # `notes` -- written before these checks existed, or by anything other than `submit_change_request` -- would
    # otherwise reach the bare `.strip()` calls below unguarded.
    _validate_closure_payload(payload)
    # Resolved before anything is written: a refusal here must leave the request Pending and the office open, not
    # half-closed against a successor that was never accepted.
    try:
        successor_id = _resolve_successor(db, payload, office, org_id)
    except HTTPException:
        if not successor_may_lapse:
            raise
        successor_id = None
    raw = (payload.get("closed_on") or "").strip()
    reason = (payload.get("reason") or "").strip()
    notes = (payload.get("notes") or "").strip()
    # The approval backstop for a value never touched by a remap: `_validate_closure_payload` guarantees shape,
    # never length, so a stored `reason` or `notes` longer than a direct PATCH would allow is refused here rather
    # than written onto the closure row uncapped.
    _reject_oversized_stored_values({"reason": reason, "notes": notes})
    # The same backstop for page code -- a request filed before the door rule
    # existed cannot copy it onto the closure. 422, and the request stays Pending (a remap can correct it).
    markup_guard.check_payload_entry("reason", reason)
    markup_guard.check_payload_entry("notes", notes)
    markup_guard.check_payload_entry("closed_on", raw)
    return {"closed_on": _date.fromisoformat(raw) if raw else None, "reason": reason, "notes": notes,
            "successor_office_id": successor_id}


def _resolve_successor(db: Session, payload: dict, office: Office, org_id: str) -> int | None:
    """The office that took over this one's patients, if one was named.

    Every office reference in this module is checked against the caller's
    organization before it is written, this one included: a non-integer or
    an unknown id would otherwise surface as an uncaught foreign-key
    violation -- an HTTP 500 at the moment of approval, with the request
    left in an ambiguous state -- rather than as a 400 the reviewer can act
    on.
    """
    raw = payload.get("successor_office_id")
    if raw is None or raw == "":
        return None
    try:
        successor_id = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(400, "successor_office_id must be an office id")
    if successor_id == office.id:
        raise HTTPException(400, "An office cannot be its own successor")
    exists = db.query(Office.id).filter(
        Office.id == successor_id, Office.org_id == org_id).first()
    if exists is None:
        # Same 404-shaped reasoning as everywhere else: an out-of-org id is
        # indistinguishable from one that does not exist.
        raise HTTPException(400, "The office named as successor was not found")
    return successor_id


# The three STATIC_FIELDS that are themselves a Status enum column on Office
# (models.py), not free text -- an insurance-plan key is *also* a Status at
# approval, which is the other half of what _validate_payload_statuses checks.
STATUS_STATIC_FIELDS = {"new_patients", "pedi", "spanish"}


def _validate_payload_statuses(payload: dict) -> None:
    """Any payload key that isn't a static office field is an insurance plan
    name, and is applied as a Status at approval -- and three static fields
    (`STATUS_STATIC_FIELDS`) are *themselves* Status columns. Validate both
    here rather than letting a bad value reach the enum column, where it
    surfaces as a 500 from the steward's approval instead of a 400 at the
    point of entry: `setattr(office, "new_patients", v)` for a `v` that is
    not a Status raises `LookupError` on SQLite or `DataError` on Postgres'
    native enum at approval.

    Shared by submit and by remap.
    """
    valid = {s.value for s in Status}
    for key, value in payload.items():
        if key in STATUS_STATIC_FIELDS or key not in RESERVED_PAYLOAD_KEYS:
            # `isinstance` first: `value not in valid` is a set membership
            # test, and a list or dict there raises `TypeError: unhashable
            # type` instead of failing the check -- an uncaught 500, reachable
            # from submit and from approve's remap (which accepts any JSON).
            if not isinstance(value, str) or value not in valid:
                # Neither the key (an insurance-plan name someone typed) nor
                # the value is echoed -- both are attacker-controlled
                # strings, and the door check above already refuses a
                # payload whose key or value looks like patient information
                # before this can run. `sorted(valid)` is a fixed, safe
                # vocabulary.
                raise HTTPException(
                    400,
                    f"One status in this request is not a valid choice -- must be one of {sorted(valid)}.",
                )


def _validate_specialties_key(payload: dict) -> None:
    """400 in plain words for a bad `specialties` payload key: not a list, a
    blank or over-long name, more than ten names, or a `specialty`
    disagreeing with the list's first name. Shared by submit and the approval
    backstop (an older row can hold anything) -- approval runs it before
    anything is written, so a refusal leaves the request Pending. Never
    rewrites the payload; never echoes a typed value."""
    raw = payload.get(normalize_office.SPECIALTIES_KEY)
    cleaned = None
    if raw is not None:
        try:
            cleaned = normalize_office.validate_specialties(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    try:
        normalize_office.check_specialties_pair(payload.get("specialty"), cleaned)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _normalize_for_approval(
        db, org_id: str, fields: dict, stored_specialties,
        previous_subspecialty=None) -> tuple:
    """`(rewritten fields, norm or None)` for an approval write: the sent
    `specialty` / `specialties` / `subspecialty` rewritten to the clinic's
    own catalog names. `norm` is None when the request named none of them.
    `previous_subspecialty` is the target office's cell before this write
    (None for a new office) -- tag deletion is scoped to it (a tag goes only
    when its token is gone). Raises ValueError in plain words on a
    main-first disagreement -- the callers answer 400, before anything is
    written."""
    norm_in = {k: fields[k] for k in ("specialty", "subspecialty") if k in fields}
    if stored_specialties is not None:
        norm_in[normalize_office.SPECIALTIES_KEY] = stored_specialties
    if not norm_in:
        return fields, None
    norm = normalize_office.normalize_office_fields(db, org_id, norm_in)
    norm.previous_subspecialty = previous_subspecialty
    rewritten = dict(fields)
    if "specialty" in norm.fields:
        rewritten["specialty"] = norm.fields["specialty"]
    if "subspecialty" in norm.fields:
        rewritten["subspecialty"] = norm.fields["subspecialty"]
    return rewritten, norm


def _apply_approved_vocabulary(db, org_id: str, office, norm, user, at) -> None:
    """Write the office's links for an approved `norm` and stamp the
    `specialties`/`tags` touch keys it reports."""
    for key in normalize_office.apply_office_vocabulary(db, org_id, office, norm):
        touch.mark_touched(db, office, key, user, None, at=at)


def normalized_sites(payload: dict) -> list[dict]:
    """The `add_offices` site list, trimmed, or [] when there isn't one.

    Tolerant on read because a payload sits in the database between submission
    and review: a row written by an older client, or hand-edited, must not crash
    the queue for everything else in it.

    A non-string `location` or `region` is skipped, never rendered through
    `str()`: a container there would become its Python repr --
    "{'dob': '01/01/1990'}" -- stored verbatim in
    `offices.location`/`.region` and a `location_mappings` town, which is
    exactly the patient-shaped text the door exists to keep off the wire.
    `_validate_sites`, which both submit and remap run before this is ever
    called, refuses a container outright; this is the read-side backstop for
    a row already on disk, so it degrades to "no town" instead of crashing
    or storing a repr.
    """
    raw = payload.get(SITES_KEY)
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        loc_raw = entry.get("location")
        town = loc_raw.strip() if isinstance(loc_raw, str) else ""
        # A site may name its town typed ('town:<geoid>', optional 'place:...'); a typed value the
        # reference does not hold is skipped here like any unreadable site (submit refuses it in plain words).
        typed = _site_typed(entry)
        if typed is not None and not town:
            town = typed.location_text
        # A town the clinic keeps as typed (`own:<id>`) has no reference text: the approval files the site and
        # takes the town row's own name then.
        if town or (typed is not None and typed.own_id is not None):
            region_raw = entry.get("region")
            region = region_raw.strip() if isinstance(region_raw, str) else ""
            site = {"location": town, "region": region}
            if typed is not None:
                site.update(_typed_wire(entry))
            # A site's street rides along, trimmed like the town -- a payload
            # without one reads exactly town + region.
            street_raw = entry.get("address_line")
            street = street_raw.strip() if isinstance(street_raw, str) else ""
            if street:
                site["address_line"] = street
            # A site's own typed website rides along, trimmed, so approve saves it on that
            # site's office (the shared `website` stays the default). Absent or blank reads as no website of its own.
            website_raw = entry.get("website")
            website = website_raw.strip() if isinstance(website_raw, str) else ""
            if website:
                site["website"] = website
            out.append(site)
    return out


def _typed_wire(entry: dict) -> dict:
    """The typed keys an entry carries, as sent (strings only)."""
    return {k: entry[k] for k in geo_write.GEO_KEYS if isinstance(entry.get(k), str)}


def _site_typed(entry: dict):
    """A site's typed town, or None when it names none or names one the reference does not hold."""
    if not any(entry.get(k) is not None for k in geo_write.GEO_KEYS):
        return None
    try:
        return geo_write.parse_typed(entry.get(geo_write.TOWN_KEY), entry.get(geo_write.PLACE_KEY))
    except geo_write.GeoValueError:
        return None


SITE_REFUSAL_TYPE = "location_refused"


def _site_refusal(i: int, key: str, message: str) -> HTTPException:
    """A multi-location request's 400 about one location: the shape the app already reads for a field refusal
    (`{"detail": [{"type", "loc": ["body", "locations.<i>.<key>"], "msg"}]}`, app/markup_guard.py), so the
    sentence shows under that location. Names the index and key only, never a value."""
    return HTTPException(400, [{"type": SITE_REFUSAL_TYPE, "loc": ["body", f"{SITES_KEY}.{i}.{key}"],
                                "msg": message}])


def _validate_typed_towns(payload: dict):
    """400 in plain words (never the value) for a typed `town`/`place` the reference does not hold, at the top of
    the payload or in any add_offices site (a site's refusal names its location, `_site_refusal`). Answers the
    top-level TypedTown (or None). Shared by submit, remap and the approval backstop, so a refusal leaves a
    request Pending."""
    raw = payload.get(SITES_KEY)
    for i, entry in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(entry, dict):
            continue
        town, place = entry.get(geo_write.TOWN_KEY), entry.get(geo_write.PLACE_KEY)
        if place is not None:
            try:  # the place alone first: a refusal about it names `place`
                geo_write.parse_typed(None, place)
            except geo_write.GeoValueError as exc:
                raise _site_refusal(i, geo_write.PLACE_KEY, str(exc)) from None
        try:
            geo_write.parse_typed(town, place)
        except geo_write.GeoValueError as exc:
            key = geo_write.PLACE_KEY if str(exc) == geo_write.PLACE_NOT_IN_TOWN else geo_write.TOWN_KEY
            raise _site_refusal(i, key, str(exc)) from None
    return geo_write.typed_or_400(payload.get(geo_write.TOWN_KEY), payload.get(geo_write.PLACE_KEY))


def _link_backstop(db: Session, cr, static_updates: dict) -> None:
    """The approval backstop for the one link rule (app/link_scheme.py): a request filed before the rule reached its
    kind cannot copy a non-web website onto an office. 422 naming the field, and the request stays Pending (a remap
    can correct it). As the markup backstop above: on an update, a value every target office already holds is not a
    copy, so it passes; a new office has no value to hold."""
    site = static_updates.get("website")
    if link_scheme.refused(site):
        current = [] if cr.change_type in ("add_office", "add_offices") else _target_offices(db, cr)
        if not current or not all(getattr(office, "website", None) == site for office in current):
            link_scheme.check("payload.website", site)
    if cr.change_type == "add_offices":
        raw = cr.payload.get(SITES_KEY)
        for i, entry in enumerate(raw if isinstance(raw, list) else []):
            if isinstance(entry, dict):
                link_scheme.check(f"{SITES_KEY}.{i}.website", entry.get("website"))


def _reject_non_string_site_fields(raw: list) -> None:
    """400, naming only the site index and field, for a non-string
    `location` or `region` in an `add_offices` site entry. Neither leaf of
    `{"dob": "01/01/1990"}` or `["born", "02/03/1991"]` matches the door's
    string-by-string walk, so without this a container would pass as a
    value `normalized_sites` would render with `str()` and store, verbatim,
    as an office's town or region. Runs before `normalized_sites` ever reads
    the entry, so the container is refused, never rendered."""
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            continue
        for site_field in ("location", "region", "address_line", "website"):
            value = entry.get(site_field)
            if value is not None and not isinstance(value, str):
                raise HTTPException(400, f"{SITES_KEY}.{i}.{site_field} must be text")


def _validate_sites(payload: dict) -> None:
    """An add_offices request is defined by its site list, so it is checked at
    submission rather than being discovered as empty at approval."""
    raw = payload.get(SITES_KEY)
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "add_offices requires a non-empty 'locations' list")
    if len(raw) > MAX_BULK_OFFICES:
        raise HTTPException(400, f"One request can add at most {MAX_BULK_OFFICES} locations")
    _reject_non_string_site_fields(raw)
    _validate_typed_towns(payload)
    sites = normalized_sites(payload)
    if len(sites) != len(raw):
        raise HTTPException(400, "Every location needs a town")
    # A site's street keeps the office field's own
    # length cap -- names only the site field, never the value.
    for i, site in enumerate(sites):
        if len(site.get("address_line", "")) > MAX_ADDRESS_LINE:
            raise HTTPException(400, f"{SITES_KEY}.{i}.address_line is too long")
    # Two sites in the same town under one practice name would create two
    # records nothing downstream can tell apart.
    # A typed site is the same town as another only by its typed id (two towns may share a name).
    towns = [(s.get(geo_write.TOWN_KEY) or "", s.get(geo_write.PLACE_KEY) or "") if _site_typed(s) is not None
             else s["location"].lower() for s in sites]
    if len(set(towns)) != len(towns):
        # The second listing names its location (sites is the request's own list, one entry per location here).
        second = next(j for j, t in enumerate(towns) if t in towns[:j])
        raise _site_refusal(second, geo_write.TOWN_KEY, "The same town is listed twice")
    if not str(payload.get("provider_name") or "").strip():
        raise HTTPException(400, "provider_name is required for an add_offices request")


def _drop_unread_lead_keys(body) -> None:
    """Nobody reads the lead keys, so they are no change: they are dropped, and the request is what it is
    without them. An update that carried nothing else then files exactly as an empty update does (201)."""
    for key in LEAD_KEYS:
        body.payload.pop(key, None)


def _office_columns(fields: dict) -> dict:
    """`fields` without any lead key: what approve may write to an office."""
    return {k: v for k, v in fields.items() if k not in LEAD_KEYS}


def _target_offices(db: Session, cr: ChangeRequest, page_offices: dict | None = None) -> list[Office]:
    ids = cr.office_ids or ([cr.office_id] if cr.office_id else [])
    if not ids:
        return []
    if page_offices is not None:
        # A listing reads every target office of its page in one statement
        # (`_page_context`: {id: (position, office)}); this request's are those, in the order that read returned them.
        found = {page_offices[i] for i in ids if i in page_offices}
        return [office for _, office in sorted(found, key=lambda pair: pair[0]) if office.org_id == cr.org_id]
    return db.query(Office).filter(Office.id.in_(ids), Office.org_id == cr.org_id).all()


def _page_context(db: Session, org_id: str, rows: list[ChangeRequest]) -> dict | None:
    """What `_serialize` needs for each Pending request, read once per page --
    the organization's known values (`new_values_in`)
    and every target office of the page's Pending requests (`_affected`, `proposed_ages`). Read per request, a queue
    of thousands would hold its database connection for tens of seconds, and a few such reads would empty the
    connection pool. None when the page has no Pending request (nothing reads them)."""
    pending = [cr for cr in rows if cr.status == "Pending"]
    if not pending:
        return None
    wanted: set[int] = set()
    for cr in pending:
        wanted.update(cr.office_ids or ([cr.office_id] if cr.office_id else []))
    offices = db.query(Office).filter(Office.id.in_(wanted), Office.org_id == org_id).all() if wanted else []
    by_id = {office.id: (position, office) for position, office in enumerate(offices)}
    return {"known": page_known(db, org_id), "offices": by_id}


def _affected(db: Session, cr: ChangeRequest, page_offices: dict | None = None) -> list[dict]:
    """Per-office effect, including offices where nothing would change.

    A steward approving a change across twenty sites needs to see which of them
    it actually moves. Silently applying a fax to sites that already have it is
    harmless; not knowing which those are is not.
    """
    # Nothing exists yet for an add, so there is no before/after to show.
    if cr.change_type in ("add_office", "add_offices") or cr.change_type in LIFECYCLE_TYPES:
        return []
    static = {k: v for k, v in cr.payload.items() if k in STATIC_FIELDS and k not in LEAD_KEYS}
    targets = _target_offices(db, cr, page_offices)
    ages_rows = _ages_affected(db, cr, targets)
    out = []
    for office in targets:
        changes = []
        for field, after in static.items():
            # An older row can still hold a container here instead of a plain
            # string; `str(after)` would render its Python repr straight into this
            # queue response, the same leak `normalized_sites` guards against on
            # read. Skipped rather than rendered: there is no safe stand-in for
            # "the proposed value is not text".
            if not isinstance(after, str):
                continue
            before = str(getattr(office, field, "") or "")
            if before != after:
                changes.append({"field": field, "before": before, "after": after})
        if office.id in ages_rows:
            changes.append(ages_rows[office.id])
        out.append({
            "id": office.id,
            "provider_name": office.provider_name,
            "location": office.location or "",
            "changes": changes,
        })
    return out


def _ages_affected(db: Session, cr: ChangeRequest, targets: list[Office]) -> dict[int, dict]:
    """The "age_ranges" row of each target's before/after: before is the
    office's own ranges in words, or "Not recorded"; after is the proposed
    set, then the change note ("Adds: ...", "Removes: ...", or "Clears all
    ages"). Only for a target the request would actually change. A payload
    that no longer validates (an older row on disk) shows nothing here;
    approval refuses it."""
    payload = cr.payload or {}
    if not targets or not any(k in payload for k in age_filter.AGE_PAYLOAD_KEYS):
        return {}
    try:
        proposed = age_filter.check_age_payload(db, cr.org_id, payload)
    except HTTPException:
        return {}
    ids = [o.id for o in targets]
    current: dict[int, list[tuple]] = {i: [] for i in ids}
    for r in db.query(AgeRange).filter(AgeRange.org_id == cr.org_id, AgeRange.office_id.in_(ids)).all():
        current[r.office_id].append((r.min_age_months, r.under_age_months, r.tag_id))
    tag_ids = {t for rows in current.values() for _, _, t in rows} | {t for _, _, t in proposed.triples}
    names = age_filter.tag_names_for(db, cr.org_id, tag_ids)
    tenant = age_filter.is_tenant(db, cr.org_id)
    after_text = age_filter.describe_rows(proposed.triples, names)
    out = {}
    for office in targets:
        rows = current[office.id]
        if (age_filter.canonical_sets(rows) == age_filter.canonical_sets(proposed.triples)
                and not proposed.clear_all):
            continue
        through_mark = (
            tenant and not any(t is None for _, _, t in rows)
            and "age_ranges_office_wide" not in (office.touched_fields or {})
            and office.pedi in (Status.accepted, Status.declined))
        note = ages.describe_change(
            [(m, u) for m, u, _ in rows], [(m, u) for m, u, _ in proposed.triples],
            cleared=proposed.clear_all, read_through_mark=through_mark)
        after = f"{after_text} · {note}" if note else after_text
        out[office.id] = {"field": "age_ranges", "before": age_filter.describe_rows(rows, names),
                          "after": after}
    return out


def _proposed_ages(db: Session, cr: ChangeRequest, targets: list[Office]) -> list[dict]:
    """`ChangeRequestOut.proposed_ages`: the proposed age set of an
    add-office (`add_office`/`add_offices`) or an ages change
    (`update`/`bulk_update` whose payload carries an age key), per target
    office, in `age_filter.describe_rows`' plain formatted words -- built from
    `app/ages.py`'s own formatter, never `ages.describe_change`'s
    "Adds:"/"Removes:" note -- so the review queue needs no payload parsing.

    Every target is listed, not only the ones a change would move (unlike
    `_ages_affected` above, which exists to flag what actually moves): the
    bulk edit's before/after preview reads every row from this field.
    `office_id` is null for a site an add-office/add-offices request would
    create -- there is no office yet to load a `before` from, so `before` is
    left "".
    """
    payload = cr.payload or {}
    if not any(k in payload for k in age_filter.AGE_PAYLOAD_KEYS):
        return []
    try:
        proposed = age_filter.check_age_payload(db, cr.org_id, payload)
    except HTTPException:
        return []
    if proposed is None:
        return []

    if cr.change_type in ("add_office", "add_offices"):
        raw_name = payload.get("provider_name")
        provider_name = raw_name.strip() if isinstance(raw_name, str) else ""
        names = age_filter.tag_names_for(db, cr.org_id, (t for _, _, t in proposed.triples))
        after = age_filter.describe_rows(proposed.triples, names)
        sites = normalized_sites(payload) if cr.change_type == "add_offices" else []
        if sites:
            return [{"office_id": None, "provider_name": provider_name, "location": s["location"],
                     "before": "", "after": after} for s in sites]
        raw_location = payload.get("location")
        location = raw_location.strip() if isinstance(raw_location, str) else ""
        return [{"office_id": None, "provider_name": provider_name, "location": location,
                 "before": "", "after": after}]

    if not targets:
        return []
    ids = [o.id for o in targets]
    current: dict[int, list[tuple]] = {i: [] for i in ids}
    for r in db.query(AgeRange).filter(AgeRange.org_id == cr.org_id, AgeRange.office_id.in_(ids)).all():
        current[r.office_id].append((r.min_age_months, r.under_age_months, r.tag_id))
    tag_ids = {t for rows in current.values() for _, _, t in rows} | {t for _, _, t in proposed.triples}
    names = age_filter.tag_names_for(db, cr.org_id, tag_ids)
    after = age_filter.describe_rows(proposed.triples, names)
    return [
        {"office_id": office.id, "provider_name": office.provider_name,
         "location": office.location or "", "before": age_filter.describe_rows(current[office.id], names),
         "after": after}
        for office in targets
    ]


def _check_ages_and_pedi(db: Session, org_id: str, body: ChangeRequestCreate) -> None:
    """The ages rules at the door, before anything is stored. The ages
    payload is checked (a 400 in plain words; the clear flag only on an
    update or a bulk update). A `pedi` that would change any target's mark is
    refused with the fixed 400; one equal to every target's mark is dropped
    without a word. A new office's mark of yes or no is refused; its unknown
    is dropped."""
    payload = body.payload
    new_office = body.change_type in ("add_office", "add_offices")
    age_filter.check_age_payload(db, org_id, payload, allow_clear=not new_office)
    if "pedi" not in payload:
        return
    if new_office:
        age_filter.check_pedi_new_office(payload["pedi"])
    else:
        ids = [body.office_id] if body.change_type == "update" else list(dict.fromkeys(body.office_ids))
        for (mark,) in db.query(Office.pedi).filter(Office.id.in_(ids), Office.org_id == org_id).all():
            age_filter.check_pedi_edit(mark, payload["pedi"])
    payload.pop("pedi")


def _apply_ages(db: Session, office: Office, ages_in, payload: dict, user: User) -> None:
    """An approved request's ages onto one office: `update` and
    `bulk_update` onto each target, `add_office` onto the new office,
    `add_offices` onto every new site."""
    if ages_in is not None:
        age_filter.set_age_ranges(db, office, payload.get("age_ranges"), user, clear_all=ages_in.clear_all)


# A decision notification names the offices it covers, and one request here can
# cover MAX_BULK_OFFICES (50) of them with provider names up to MAX_PROVIDER_NAME
# (400) characters each -- 20,000 characters into a payload capped at 2,000, where
# create_notification *raises*. That exception would fire inside the approval
# transaction and turn a legitimate bulk approval into a 500, so the list is
# bounded here, at the only place that knows how large it could get, rather than
# being discovered as over-size after the work is done.
#
# The budget: 5 names x 120 characters = 600, plus a reason of at most
# MAX_REJECTION_REASON (500), a UUID request id, a change_type of at most 64 and
# the keys themselves. Comfortably inside 2,000, with room for a later field.
MAX_NOTIFIED_OFFICE_NAMES = 5
MAX_NOTIFIED_NAME_CHARS = 120


def _office_names(db: Session, cr: ChangeRequest) -> list[str]:
    """The offices this decision is about, by name.

    Falls back to the name the submitter proposed for an `add_office` or
    `add_offices` that is being rejected, where the offices genuinely do not
    exist yet -- a rejection notice naming no office at all would leave someone
    with several requests open guessing which one was turned down.
    """
    names = [name for o in _target_offices(db, cr) if (name := phi_guard.safe_label(o.provider_name))]
    if names:
        return names
    raw = cr.payload.get("provider_name")
    # An older pending `add_office`/`add_offices` row can hold a container
    # here instead of a plain string; `str(raw)` would render its Python
    # repr straight into a stored notification -- skipped rather than
    # rendered, the same as `_affected` above.
    proposed = phi_guard.safe_label(raw.strip()) if isinstance(raw, str) else ""
    return [proposed] if proposed else []


def _notify_submitter(
    db: Session, cr: ChangeRequest, decider: User, outcome: str, reason: str = "",
) -> None:
    """Tell the submitter how their request was decided. Does not commit.

    The caller's commit is what makes the notification atomic with the decision
    -- the same rule audit.record follows, and for the same reason: a decision
    that happened without the message announcing it leaves the submitter
    believing their request is still pending.

    Skipped when the submitter decided their own request. A steward approving
    something they submitted themselves already knows the outcome, and a toast
    telling them so reads as a bug rather than as a service.

    Also skipped when the submitter's account has since been deleted --
    `submitted_by` is nulled by the account deletion (see models.py), and there
    is no inbox left to notify.
    """
    if cr.submitted_by is None or cr.submitted_by == decider.id:
        return
    names = _office_names(db, cr)
    payload = {
        "request_id": cr.id,
        "change_type": cr.change_type,
        "outcome": outcome,
        "offices": [n[:MAX_NOTIFIED_NAME_CHARS] for n in names[:MAX_NOTIFIED_OFFICE_NAMES]],
        # The full count, so a bulk decision can say "and 45 others" rather than
        # silently implying it covered only the five it had room to name.
        "office_count": len(names),
    }
    if reason:
        payload["reason"] = reason

    create_notification(db, user_id=cr.submitted_by, type=f"change_request_{outcome}", payload=payload)


def _user_labels(db: Session, org_id: str, ids) -> dict[str, str]:
    """User id -> the name to show for it.

    Built once for a whole listing rather than per row: the queue renders every
    request's submitter, which is precisely the shape that becomes N+1 against a
    network-hop-away Postgres.
    """
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    rows = db.query(User.id, User.display_name, User.username).filter(
        User.id.in_(wanted), User.org_id == org_id
    ).all()
    return {uid: engine_user.account_name(username, display) for uid, display, username in rows}


def _office_ids(cr: ChangeRequest) -> list[int]:
    """Every office one request covers.

    `office_ids` for a bulk edit and for an approved multi-site add; the single
    `office_id` otherwise. Empty for a rejected `add_office` -- nothing was
    created, so there is no office for it to belong to, which is why a rejected
    add never appears in any office's own timeline.
    """
    if cr.office_ids:
        return [int(i) for i in cr.office_ids]
    return [cr.office_id] if cr.office_id else []


def _office_refs(db: Session, org_id: str, rows: list[ChangeRequest]) -> dict[int, dict]:
    """id -> {id, provider_name, location} for every office the page mentions.

    One query for the whole page. Built per page rather than per row because a
    changelog of fifty bulk edits references up to 2,500 offices, which is
    exactly the shape that becomes N+1 against a network-hop-away Postgres.
    """
    wanted: set[int] = set()
    for cr in rows:
        wanted.update(_office_ids(cr))
    if not wanted:
        return {}
    found = db.query(Office.id, Office.provider_name, Office.location).filter(
        Office.id.in_(wanted), Office.org_id == org_id
    ).all()
    return {
        oid: {"id": oid, "provider_name": name, "location": location or ""}
        for oid, name, location in found
    }


def _serialize(
    db: Session, cr: ChangeRequest, pending_index: dict | None = None,
    names: dict[str, str] | None = None, office_refs: dict[int, dict] | None = None,
    page: dict | None = None,
) -> dict:
    """ChangeRequestOut carries new_values, which is computed rather than stored.

    Sealed answers: the answer never carries `payload._provenance` (who
    collected and checked a value, and its source pages), and a harvest
    fill -- or any row that stored a provenance block -- reads the
    system's name and one fixed sentence instead of its stored names and summary
    (`_sealed_view`). The default seals: the safe answer for a caller that
    forgets to pass it. The database row is never changed.
    """
    if names is None:
        names = _user_labels(db, cr.org_id, (cr.submitted_by, cr.processed_by))
    if office_refs is None:
        office_refs = _office_refs(db, cr.org_id, [cr])
    # `page` is the listing's `_page_context` (read once); alone, each read is here.
    page_offices = page["offices"] if page is not None else None
    out = {
        "id": cr.id,
        "change_type": cr.change_type,
        "office_id": cr.office_id,
        "office_ids": cr.office_ids or [],
        "affected": _affected(db, cr, page_offices) if cr.status == "Pending" else [],
        # Computed only while the request is still actionable, matching
        # `affected` above -- the review queue is where "no payload parsing"
        # pays off; a decided request's history reads the directory-history
        # row instead.
        "proposed_ages": (_proposed_ages(db, cr, _target_offices(db, cr, page_offices))
                          if cr.status == "Pending" else []),
        # Named rather than numbered, and present whether the request is
        # pending or decided -- a bulk edit's practice is its identity
        # everywhere it appears, not only once it reaches history.
        "offices": [office_refs[i] for i in _office_ids(cr) if i in office_refs],
        "payload": cr.payload,
        "changes_summary": cr.changes_summary,
        "rejection_reason": cr.rejection_reason or "",
        "status": cr.status,
        # The name, not the id: a raw UUID in the queue's "By" column would name
        # nobody -- the client has no user directory to resolve an id against,
        # which is the same reason serialize_office resolves verified_by here
        # rather than shipping an id. Empty when the account has since been
        # deleted: deletion nulls the column (see models.py), and the durable
        # record of who submitted what is the audit trail, not this label.
        "submitted_by": names.get(cr.submitted_by) or cr.submitted_by or "",
        "processed_by": names.get(cr.processed_by) or cr.processed_by,
        "processed_at": cr.processed_at,
        "created_at": cr.created_at,
        "changed_count": None,
        # Only meaningful while it can still be acted on.
        "new_values": (
            new_values_in(db, cr.org_id, cr.payload,
                          pending_index=pending_index, exclude_request_id=cr.id,
                          known=page["known"] if page is not None else None)
            # Closure payloads carry metadata, not office values, so there is
            # nothing in them that could be new to the directory. Running the
            # detector over one reports `reason` and `closed_on` as insurance
            # plans awaiting creation.
            if cr.status == "Pending" and cr.change_type not in LIFECYCLE_TYPES else []
        ),
    }
    _sealed_view(cr, out)
    return out


def _sealed_view(cr: ChangeRequest, out: dict) -> None:
    """A clinic caller's view of one serialized request: no
    `_provenance` in the payload; a harvest fill reads
    "ReferralFinderX (automatic)" as submitter and decider; and the summary of a
    harvest fill, or of any row that stored a provenance block, is always
    the fixed sentence (`history.ENGINE_SUMMARY`) -- the stored
    text is never read out, so no wording can pass. Mutates
    `out` only; `cr` is left as stored."""
    from .history import ENGINE_SUMMARY  # history imports this module

    payload = cr.payload if isinstance(cr.payload, dict) else None
    had_provenance = bool(payload) and PROVENANCE_KEY in payload
    if had_provenance:
        out["payload"] = {k: v for k, v in payload.items() if k != PROVENANCE_KEY}
    if cr.change_type == "harvest_apply" or had_provenance:
        out["changes_summary"] = ENGINE_SUMMARY
    if cr.change_type == "harvest_apply":
        out["submitted_by"] = SYSTEM_NAME
        out["processed_by"] = SYSTEM_NAME


def _typed_value(payload, field: str) -> str:
    """What the clinic typed for a checked field: the request's own value ("" when it holds none)."""
    if not isinstance(payload, dict):
        return ""
    if field.startswith("specialty."):
        listed = payload.get(normalize_office.SPECIALTIES_KEY)
        try:
            index = int(field.split(".", 1)[1])
        except ValueError:
            return ""
        if isinstance(listed, list) and 0 <= index < len(listed) and isinstance(listed[index], str):
            return listed[index]
        return ""
    value = payload.get(field)
    return value if isinstance(value, str) else ""


@router.post("", response_model=ChangeRequestOut, status_code=201, response_model_exclude_unset=True)
def submit_change_request(
    body: ChangeRequestCreate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff)),
):
    # Before anything else: a master organization changes only through the
    # harvest checks, and a submitted request is the first step of a
    # directory write.
    touch.refuse_core_write(db, user.org_id)
    # Before any database work, and before any other validation below --
    # every one of which echoes a payload key or value in its own message on
    # a bad request, so this has to run first or it cannot do its job. An
    # explicit null on any STATIC_FIELDS key is resolved first, through the
    # one function every office-writing route shares: a NOT NULL column or a
    # nullable Status-enum column is refused with a 400 naming only the key,
    # and a nullable TEXT column's null becomes "" in `body.payload` right
    # here, before `canonicalise_fields` or storage ever sees it (a literal
    # database NULL would fail every reader of the row with a 500).
    _bad_null = phi_guard.normalize_office_nulls(body.payload)
    if _bad_null:
        raise HTTPException(400, f"{_bad_null} cannot be empty")
    # Every STATIC_FIELDS key plus `reason` must be plain text or absent: a
    # list or a dict there would slip past the door check silently
    # (`check_text` is a no-op on anything that isn't already a `str`) and
    # crash deep inside SQLAlchemy on approval, and a non-string business
    # field such as `location` would crash `new_values_in` on the very next
    # listing -- both refused here, by shape.
    _reject_non_string_fields(body.payload, _TEXT_TYPE_CHECKED_KEYS)
    # `specialties` is a list of names, not text, so the shape check above
    # never sees it -- it gets its own, in the same 400 in plain words (never
    # 422). Validated, never rewritten: the stored payload keeps what the
    # submitter sent.
    _validate_specialties_key(body.payload)
    # The whole payload is walked -- every key, every value, at any depth
    # (`phi_guard.check_value`), so a match hidden under an arbitrary key --
    # an insurance-plan name doubling as a status, or a match nested a few
    # levels under any key this router does not recognize -- is refused
    # exactly like a listed field, and a deeply-nested payload is still
    # bounded by PhiPayloadTooDeep. A *named* static field's own value -- a
    # website, a phone, a town, a provider name, a booking delay -- is read
    # with that office field's own rules, so an ordinary value (a URL with a
    # `#` fragment, say) saves (see `_judge_payload_value`).
    # `changes_summary` is a flat top-level field.
    phi_guard.check_text("changes_summary", body.changes_summary)
    phi_guard.check_value("payload", body.payload, judge=_judge_payload_value,
                          key_rules=phi_guard.NAME_RULES)
    # No text shaped like web-page code, by the rule for each key (names, web
    # addresses, phones, towns, plan names: no < or >; notes, booking delay, a
    # closure's reason: no tag-shaped text). Before any database work; names
    # only a fixed key, never a value.
    markup_guard.check_payload(body.payload)
    # The three lead keys, each checked (422, never echoed) and run through both guards again
    # on the trimmed value. The pick's own-organization check needs the office and runs below.
    validate_lead_keys(body.payload, body.change_type)
    # A typed town or place must be one the reference holds (plain 400, never the value).
    _validate_typed_towns(body.payload)
    # A body `office_id` is stored on the request whatever the change type, so it must name
    # an office of the caller's own organization for EVERY type -- `add_office`, `add_offices` and `bulk_update`
    # included (another clinic's id would otherwise let its name and website reach this clinic through the check
    # job). Checked before anything is written or locked, and one 404 for "not yours" and "does not exist" alike,
    # so the answer is no existence oracle (and an unknown id never surfaces as a 500 from the foreign key).
    office = _own_office_or_404(db, user.org_id, body.office_id) if body.office_id is not None else None
    if body.change_type == "update":
        if body.office_id is None:
            raise HTTPException(400, "office_id is required for an 'update' change request")
    elif body.change_type == "bulk_update":
        ids = list(dict.fromkeys(body.office_ids))  # de-duplicated, order kept
        if not ids:
            raise HTTPException(400, "bulk_update requires at least one office_id")
        if len(ids) > MAX_BULK_OFFICES:
            raise HTTPException(400, f"A bulk update can cover at most {MAX_BULK_OFFICES} offices")
        # Every id must belong to the caller's org. Checked by count so a request
        # naming another tenant's office is refused outright rather than being
        # silently narrowed to the ones the caller happens to own.
        owned = db.query(Office.id).filter(
            Office.id.in_(ids), Office.org_id == user.org_id, reserved_read.shown(user.org_id)
        ).count()
        if owned != len(ids):
            raise HTTPException(404, "One or more offices were not found")
    elif body.change_type in LIFECYCLE_TYPES:
        if body.office_id is None:
            raise HTTPException(400, f"office_id is required for a '{body.change_type}' request")
        # The office row lock (the lock the hourly pass and an approval take), so a staff
        # request and the pass's request for one office are checked for duplicates one after the other. It is
        # taken only after `_own_office_or_404` above, so a caller can never lock another clinic's row; the lock
        # re-reads the row (`populate_existing`), so the checks below see what a concurrent writer committed.
        lock_rows(db, Office, [body.office_id])
        if body.change_type == "close_office" and office.is_closed:
            raise HTTPException(409, "That office is already closed")
        if body.change_type == "reopen_office" and not office.is_closed:
            raise HTTPException(409, "That office is not closed")
        # An office with a closing day set takes no second closure until that one is cancelled.
        if body.change_type == "close_office" and scheduled_closures.scheduled_for(db, office.id) is not None:
            raise HTTPException(409, scheduled_closures.ALREADY_SCHEDULED)
        # One open request per office per direction, so two people cannot both
        # queue the same closure and an Advanced user approve it twice.
        duplicate = db.query(ChangeRequest).filter(
            ChangeRequest.org_id == user.org_id,
            ChangeRequest.office_id == body.office_id,
            ChangeRequest.change_type == body.change_type,
            ChangeRequest.status == "Pending",
        ).first()
        if duplicate is not None:
            raise HTTPException(409, "There is already a pending request to do that to this office")
    elif body.change_type == "add_offices":
        # One practice opening several sites at once. Everything except the town
        # and region is shared, which is exactly why entering it once per site
        # was the tedious part.
        _validate_sites(body.payload)
    elif body.change_type != "add_office":
        raise HTTPException(
            400, "change_type must be 'update', 'add_office', 'add_offices', "
                 "'bulk_update', 'close_office' or 'reopen_office'")

    check_same_group_office(db, user.org_id, body.payload, body.office_id if body.change_type == "update" else None)
    # A clinic whose jobs are not `lead_ok` has nobody reading its lead keys, so the API
    # ignores them: checked like anyone's above (a bad value is still a 422), then dropped. Lead keys alone are no
    # change at all (422); beside real changes they are left out of the stored request.
    _drop_unread_lead_keys(body)

    # Anything not a static field is treated as an insurance-plan status update
    # at approval time (see approve_change_request below) -- validate the value
    # is a real Status now, at submission, rather than letting a bad value sail
    # through to Pending and crash the steward's approval later.
    if body.change_type in LIFECYCLE_TYPES:
        _validate_closure_payload(body.payload)
        # A successor checked only at approval would let a Pending request carry another
        # clinic's office id. The same check approval makes (`_resolve_successor`) runs at the door too.
        _resolve_successor(db, body.payload, office, user.org_id)
    else:
        _validate_payload_statuses(body.payload)
        _check_ages_and_pedi(db, user.org_id, body)

    # A name off the standard list passes only when every
    # target office already holds it (a new office holds none) -- refused
    # with the field only, never the name. Approval is not checked, so an
    # older Pending request still approves. A hidden plan's status passes
    # only where every target already answers it.
    if body.change_type not in LIFECYCLE_TYPES:
        if body.change_type == "update":
            targets = [office]
        elif body.change_type == "bulk_update":
            targets = db.query(Office).filter(
                Office.org_id == user.org_id, Office.id.in_(list(dict.fromkeys(body.office_ids)))).all()
        else:
            targets = []
        normalize_office.refuse_new_unknown_specialties(db, user.org_id, body.payload, targets)
        normalize_office.refuse_hidden_plans(
            db, user.org_id, [k for k in body.payload if k not in RESERVED_PAYLOAD_KEYS],
            [o.id for o in targets])

    # A new office name only for the clinic's own offices that are not matched to the
    # master (409 otherwise). Every target is already this organization's (checked above); the rule checks again.
    if body.change_type in ("update", "bulk_update") and "provider_name" in body.payload:
        if body.change_type == "update":
            rename_targets = [office]
        else:
            rename_targets = db.query(Office).filter(
                Office.org_id == user.org_id, Office.id.in_(list(dict.fromkeys(body.office_ids)))).all()
        office_rename.refuse_matched_rename(db, user.org_id, rename_targets, body.payload["provider_name"])

    # Phone and fax are stored the way the directory stores them, so the
    # reviewer's before/after diff shows what approval will actually write.
    payload = canonicalise_fields(body.payload)

    cr = ChangeRequest(
        org_id=user.org_id,
        submitted_by=user.id,
        change_type=body.change_type,
        office_id=body.office_id,
        office_ids=list(dict.fromkeys(body.office_ids)) if body.change_type == "bulk_update" else None,
        payload=payload,
        changes_summary=body.changes_summary,
        status="Pending",
    )
    db.add(cr)
    db.commit()
    db.refresh(cr)
    return _serialize(db, cr)


@router.get("", response_model=list[ChangeRequestOut], response_model_exclude_unset=True)
def list_change_requests(
    status: str = "Pending", db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    # A direct edit never entered this queue -- it was applied on the spot, not
    # proposed -- so it never leaves through it either. A harvest fill likewise:
    # nobody submitted it. Both belong to history, not here.
    q = db.query(ChangeRequest).filter(
        ChangeRequest.org_id == user.org_id, ChangeRequest.change_type.notin_(UNREVIEWED_CHANGE_TYPES))
    if status and status.lower() != "all":
        q = q.filter(ChangeRequest.status == status)
    index = pending_value_index(db, user.org_id)
    rows = q.order_by(ChangeRequest.created_at.desc()).all()
    return _serialize_page(db, user.org_id, rows, index)


def _serialize_page(db: Session, org_id: str, rows: list[ChangeRequest], index: dict,
                    mine: bool = False) -> list[dict]:
    """A page of requests, with its names and office references each read once."""
    people = [r.submitted_by for r in rows] + [r.processed_by for r in rows]
    names = _user_labels(db, org_id, people)
    refs = _office_refs(db, org_id, rows)
    page = _page_context(db, org_id, rows)
    return [_serialize(db, cr, index, names, refs, page=page) for cr in rows]


@router.get("/mine", response_model=list[ChangeRequestOut], response_model_exclude_unset=True)
def list_my_change_requests(db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff))):
    rows = (
        db.query(ChangeRequest)
        .filter(
            ChangeRequest.org_id == user.org_id,
            ChangeRequest.submitted_by == user.id,
            ChangeRequest.change_type.notin_(UNREVIEWED_CHANGE_TYPES),
        )
        .order_by(ChangeRequest.created_at.desc())
        .all()
    )
    index = pending_value_index(db, user.org_id)
    return _serialize_page(db, user.org_id, rows, index, mine=True)


def _get_pending(db: Session, org_id: str, request_id: str) -> ChangeRequest:
    """The request approve, reject and withdraw act on. A row nobody
    submitted for review -- a harvest fill (`harvest_apply`), an ages seed
    (`clinic_seed`), a direct edit (UNREVIEWED_CHANGE_TYPES) -- is not in
    the review queue (`GET /change-requests`, `/mine`) and is not
    actionable either: it answers the same 404 as an unknown id, for every
    caller (a no-op answer would serialize a harvest fill's raw provenance
    to any Basic account that knew its id)."""
    cr = db.query(ChangeRequest).filter(
        ChangeRequest.id == request_id, ChangeRequest.org_id == org_id,
        ChangeRequest.change_type.notin_(UNREVIEWED_CHANGE_TYPES),
    ).first()
    if cr is None:
        raise HTTPException(404, "Change request not found")
    # Locked and re-read, so of two decisions at once the second waits and
    # then reads the first one's status -- a double approve would write its
    # rows twice and meet their unique constraints as a 500.
    lock_rows(db, ChangeRequest, [cr.id])
    return cr


TAKE_REFUSED = "That checked value cannot be used."
TAKE_BAD = "Each choice must be the checked value or the one you typed."
_TAKE_CHOICES = ("verified", "typed")


def _resolve_take(raw_take) -> None:
    """The shape of `take`: `{field: "verified"|"typed"}`, else 400. No checked value is ever stored, so a
    `verified` choice is refused (400) and nothing is written; a `typed` choice changes nothing."""
    if not isinstance(raw_take, dict):
        raise HTTPException(400, TAKE_BAD)
    for field, choice in raw_take.items():
        if not isinstance(field, str) or not field or choice not in _TAKE_CHOICES:
            raise HTTPException(400, TAKE_BAD)
    if any(choice == "verified" for choice in raw_take.values()):
        raise HTTPException(400, TAKE_REFUSED)


@router.post("/{request_id}/approve", response_model=ChangeRequestOut, response_model_exclude_unset=True)
def approve_change_request(
    request_id: str,
    body: RemapApproveIn = RemapApproveIn(),  # noqa: B008  (an empty body's default; read, never changed)
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    touch.refuse_core_write(db, user.org_id)
    cr = _get_pending(db, user.org_id, request_id)
    if cr.status != "Pending":
        # Idempotent: an already-processed request is a no-op.
        return _serialize(db, cr)
    # An approval naming a specialty or subspecialty (in its payload, a site, or the
    # reviewer's remap or take) keys or creates catalog rows through normalize_office, which an Undo deletes and
    # recreates -- so it takes the clinic's list lock (the restore's) before the office row locks below, the order
    # a restore takes them in. Nothing under that lock touches change-request rows, so this request's own row lock
    # (`_get_pending`) coming first cannot deadlock. Other approvals never wait on it.
    if normalize_office.names_catalog_field([cr.payload, body.remap, body.take]):
        snapshot_store.lock_clinic_list(db, user.org_id)
    # The offices it writes, locked in id order, so two
    # approvals (or an approval and a direct edit) of one office do not both
    # rewrite its link rows (office_insurance_status, office_specialties, ...).
    lock_rows(db, Office, cr.office_ids or [cr.office_id])
    # The same refusal as submit, before anything is written (a closing day set since this
    # request was filed).
    if (cr.change_type == "close_office" and cr.office_id is not None
            and scheduled_closures.scheduled_for(db, cr.office_id) is not None):
        raise HTTPException(409, scheduled_closures.ALREADY_SCHEDULED)

    # `take`, checked for shape before anything is written (no checked value is stored).
    _resolve_take(body.take)

    # A steward correcting one bad value should not cost the submitter the whole
    # form, so corrections are applied to the payload and the request proceeds.
    # Persisted so the record shows what was actually approved, not what was
    # originally typed.
    if body.remap:
        # Ages are never remapped: a reviewer rejects, or edits the office
        # directly.
        if any(k in body.remap for k in age_filter.AGE_PAYLOAD_KEYS):
            raise HTTPException(400, age_filter.AGES_NOT_REMAPPED)
        # Shape before content, exactly like submit: `RemapApproveIn.remap`
        # accepts any JSON value per key, so this route checks it itself, over
        # every key it carries -- a static office field, a site's own
        # town/region, an insurance-plan status and a closure field are each a
        # single scalar, and a container in any of those slots
        # (`{"locations.0.location": ["<match>"]}`, `{"Ashcombe Health": ["declined"]}`) is
        # refused by shape here rather than reaching `check_value` below as a
        # silent pass-through or `_validate_payload_statuses`/
        # `_validate_closure_payload` as an unhashable-type or `AttributeError`
        # crash. An explicit null is resolved the same way submit resolves one --
        # through the one function every office-writing route shares: a NOT NULL
        # or Status-enum column is refused with a 400 naming only the key, and a
        # nullable TEXT column's null becomes "" in `body.remap` right here, so a
        # steward correcting one field to "clear it" doesn't 500 the office it
        # lands on.
        _bad_null = phi_guard.normalize_office_nulls(body.remap)
        if _bad_null:
            raise HTTPException(400, f"{_remap_field_label(_bad_null)} cannot be empty")
        _reject_non_string_remap_values(body.remap)
        # Shape and length both run before content -- a correction longer than
        # the field it writes is refused here, the same 400 a direct PATCH's own
        # schema max would give, rather than being written onto the office or
        # closure a few lines below with no ceiling at all.
        _reject_oversized_remap_values(body.remap)

        # The keys can also be typed plan names.
        phi_guard.check_value("payload", body.remap, judge=_judge_payload_value,
                          key_rules=phi_guard.NAME_RULES)
        # A correction is held to the rule of the field it writes, before the
        # payload is touched.
        markup_guard.check_remap(body.remap)
        # A steward's corrected specialty or subspecialty is a new name, held to the
        # rule submit applies. A remap value equal to the stored payload's approves as that request would.
        stored_payload = cr.payload or {}
        remap_names = {k: v for k, v in body.remap.items()
                       if k in ("specialty", normalize_office.SPECIALTIES_KEY, "subspecialty")
                       and v != stored_payload.get(k)}
        if remap_names:
            remap_targets = []
            if cr.change_type in ("update", "bulk_update"):
                remap_targets = db.query(Office).filter(
                    Office.org_id == cr.org_id, Office.id.in_(list(cr.office_ids or [cr.office_id]))).all()
            normalize_office.refuse_new_unknown_specialties(db, cr.org_id, remap_names, remap_targets)

        payload = dict(cr.payload)
        # A site's town and region are addressed as "locations.<i>.location",
        # which is the `field` new_values_in reports them under. Without this a
        # steward's only options on one misspelled town in a ten-site request
        # would be to accept the typo or reject all ten.
        sites = [dict(s) for s in payload.get(SITES_KEY, []) if isinstance(s, dict)]
        sites_touched = False
        for field, corrected in body.remap.items():
            if _is_site_leaf_field(field):
                parts = field.split(".")
                try:
                    index = int(parts[1])
                except ValueError:
                    continue
                if 0 <= index < len(sites):
                    sites[index][parts[2]] = corrected
                    sites_touched = True
                continue
            # Only existing keys: remap corrects values, it is not a way to add
            # fields the submitter never proposed. The one exception is the
            # typed town: the review queue files a text request by adding it.
            if field in payload or field in geo_write.GEO_KEYS:
                payload[field] = corrected
        if sites_touched:
            payload[SITES_KEY] = sites
        # Validated before anything is written, so a bad correction leaves
        # the request Pending and reviewable rather than half-applied -- the
        # same validator submit itself runs for this change_type, not always
        # `_validate_payload_statuses` regardless: an `add_offices` remap
        # re-runs `_validate_sites`, so a wholesale `locations` replacement can
        # never create more sites than MAX_BULK_OFFICES allows (skipping it
        # would let one approval create thousands); a closure remap is
        # validated by `_validate_closure_payload`, so an unparseable
        # `closed_on` is refused with a 400 here rather than crashing
        # `_date.fromisoformat` uncaught at the point the closure is actually
        # written, a few lines below.
        if cr.change_type == "add_offices":
            _validate_sites(payload)
        elif cr.change_type in LIFECYCLE_TYPES:
            _validate_closure_payload(payload)
        else:
            _validate_payload_statuses(payload)
            _validate_typed_towns(payload)
        # A correction is held to the submit rules of the lead keys and the websites too (their
        # length, the one website rule, an office of this clinic for the pick), so a remap can never put a non-address
        # or an over-long text where the next claim reads it. 422, and the request stays Pending. Only what the
        # correction changed is judged: a request filed before the one website rule with, say,
        # "none" in its website is still approvable with a phone correction.
        changed = validate_changed_lead_keys(payload, cr.payload, cr.change_type)
        if "same_group_office_id" in changed:
            check_same_group_office(db, cr.org_id, payload, cr.office_id if cr.change_type == "update" else None)
        cr.payload = payload
        flag_modified(cr, "payload")

    if cr.change_type in LIFECYCLE_TYPES:
        office = db.query(Office).filter(
            Office.id == cr.office_id, Office.org_id == user.org_id).first()
        if office is None:
            raise HTTPException(404, "The office this request targets no longer exists")

        # A close request for an office closed since it was filed (another request, the
        # hourly pass) is refused before anything is written; it stays Pending for the steward to reject.
        if cr.change_type == "close_office" and office.is_closed:
            raise HTTPException(409, "This office is already closed")
        _lifecycle_before_closed = office.is_closed
        _lifecycle_at = datetime.now(timezone.utc)
        _scheduled_on = None
        if cr.change_type == "close_office":
            # Every guard runs before anything is written (`closure_values`): a refusal leaves the office open and
            # the request Pending.
            values = closure_values(db, cr.payload, office, user.org_id)
            # No day given: today, the Eastern day (the one "today" closures use).
            closed_on = values["closed_on"] or scheduled_closures.today_eastern()
            if values["closed_on"] is not None and values["closed_on"] > scheduled_closures.today_eastern():
                # Approved now, in effect on that day. Nothing on the office changes today:
                # no flag, no closure row, no touch; the hourly pass closes it on the day through the same
                # `apply_closure` below.
                scheduled_closures.schedule(db, office, cr, user, values["closed_on"], _lifecycle_at)
                _scheduled_on = values["closed_on"]
            else:
                scheduled_closures.apply_closure(
                    db, office, closed_on=closed_on, reason=values["reason"], notes=values["notes"],
                    successor_office_id=values["successor_office_id"], recorded_by_id=user.id, actor=user,
                    at=_lifecycle_at)
        else:
            office.is_closed = False
            # The closure row goes with the closure. Keeping a stale one would
            # make an open office report a closed-on date.
            db.query(OfficeClosure).filter_by(office_id=office.id).delete()
            touch.mark_touched(db, office, "is_closed", user, _lifecycle_before_closed, at=_lifecycle_at)

        cr.status = "Approved"
        cr.processed_by = user.id
        cr.processed_at = datetime.now(timezone.utc)
        # A closure approved for a later day says so on its audit row (`scheduled`, the day).
        _scheduled_details = ({"scheduled": True, "closing_on": _scheduled_on.isoformat()}
                              if _scheduled_on is not None else {})
        audit.record(db, user, "change_request.approved", request_id=cr.id,
                     change_type=cr.change_type, submitted_by=cr.submitted_by,
                     offices=len(cr.office_ids or ([cr.office_id] if cr.office_id else [])), **_scheduled_details)
        # Last, after every refusal above has had its chance: an approval that
        # 400s or 404s must leave no trace, and the one commit below covers the
        # closure, the audit row and this together.
        _notify_submitter(db, cr, user, "approved")
        db.commit()
        db.refresh(cr)
        return _serialize(db, cr)

    insurance_updates = {k: v for k, v in cr.payload.items() if k not in RESERVED_PAYLOAD_KEYS}
    # Canonicalised again here, not only at submission: requests filed before
    # the rule existed, and payloads rewritten by a remap, both pass this way.
    static_updates = canonicalise_fields({k: v for k, v in cr.payload.items() if k in STATIC_FIELDS})
    # A lead key is never an office field. Stripped here and again at each `setattr` loop
    # below (`_office_columns`), so the tenant office is byte-equal to one approved without the keys.
    static_updates = _office_columns(static_updates)
    # The backstop for a null already sitting in an older Pending row's
    # payload -- submit and remap both resolve an explicit null for every
    # STATIC_FIELDS key, but an older row could still hold one on any of the
    # fourteen, and the `setattr` loop a few lines down would otherwise write
    # it straight to the database: a NOT NULL `IntegrityError` for the three
    # NOT NULL columns, and, for any of the rest, a stored NULL that fails
    # the next reader with a 500. The same shared function normalizes or
    # refuses every one of them, exactly as submit and remap do.
    _bad_null = phi_guard.normalize_office_nulls(static_updates)
    if _bad_null:
        raise HTTPException(400, f"{_bad_null} cannot be empty")
    # The same approval backstop as the closure branch above, for every
    # other STATIC_FIELDS text value (`notes` included): a request filed
    # with no remap at all writes a payload value straight onto the office
    # row with no length check of its own, even though a direct PATCH of the
    # same field already refuses anything past this ceiling.
    _reject_oversized_stored_values(static_updates)
    # The approval backstop for page code. A request filed before the door
    # rule existed cannot copy it onto an office: 422, and the request stays
    # Pending (a remap can correct it). A value every target office already
    # holds (an older one) is not a copy, so it passes; the offices are read
    # only when a value fails the rule.
    try:
        markup_guard.check_office_fields(static_updates, label_prefix="payload.")
    except markup_guard.MarkupRefused:
        if cr.change_type in ("add_office", "add_offices"):
            raise
        markup_guard.check_office_fields(
            static_updates, label_prefix="payload.", current=_target_offices(db, cr))
    if cr.change_type == "add_offices":
        markup_guard.check_sites(cr.payload.get(SITES_KEY))
    _link_backstop(db, cr, static_updates)
    # The approval backstop: an office copied from the shared directory since
    # the request was filed (or a remap that added a name) keeps that
    # directory's name; 409 and the request stays Pending.
    if cr.change_type in ("update", "bulk_update") and "provider_name" in static_updates:
        office_rename.refuse_matched_rename(
            db, user.org_id, _target_offices(db, cr), static_updates["provider_name"])
    markup_guard.check_payload_entry(
        normalize_office.SPECIALTIES_KEY, cr.payload.get(normalize_office.SPECIALTIES_KEY))
    for plan_key, plan_value in insurance_updates.items():
        markup_guard.check_payload_entry(plan_key, plan_value)
    # A status for a plan hidden since the request was filed is refused before
    # anything is written (400 `hidden_plan`, field only; the request stays Pending and a remap can drop it),
    # unless every target office already answers that plan.
    if insurance_updates:
        normalize_office.refuse_hidden_plans(
            db, user.org_id, list(insurance_updates),
            [] if cr.change_type in ("add_office", "add_offices") else [o.id for o in _target_offices(db, cr)])
    # The ages: checked again before anything is written, so a
    # payload that no longer validates leaves the request Pending.
    ages_in = age_filter.check_age_payload(
        db, user.org_id, cr.payload, allow_clear=cr.change_type not in ("add_office", "add_offices"))

    # The typed town (and each site's) is checked before
    # anything is written, so a refusal leaves the request Pending. A typed
    # request's location text is the reference's (place card, else town
    # display). No town or mapping row is ever made from text.
    _typed = _validate_typed_towns(cr.payload)
    if _typed is not None and cr.change_type != "add_offices":
        static_updates["location"] = _typed.location_text

    # The stored list's shape backstop -- an older Pending row can hold
    # anything. Refused here, before anything is written, so the request stays
    # Pending. The stored payload is never rewritten (normalizing happens onto
    # the office only).
    _validate_specialties_key(cr.payload)
    stored_specialties = normalize_office.validate_specialties(
        cr.payload.get(normalize_office.SPECIALTIES_KEY))
    # A clinic without specialty links sending only `specialties` saves the first name as typed,
    # with no links -- exactly as a plain `specialty` save would. Through
    # `static_updates`, so every approval branch below (add_offices per site,
    # add_office, update) carries it.
    if (
        stored_specialties
        and "specialty" not in static_updates
        and not specialty_links.release1_search_applies(db, user.org_id)
    ):
        static_updates["specialty"] = stored_specialties[0]

    _approval_at = datetime.now(timezone.utc)

    if cr.change_type == "add_offices":
        raw_sites = cr.payload.get(SITES_KEY)
        sites = normalized_sites(cr.payload)
        if not sites:
            # Only reachable if the payload was written by something other than
            # submit_change_request. Refusing beats silently approving nothing.
            raise HTTPException(400, "This request lists no locations to add")
        if isinstance(raw_sites, list) and len(sites) != len(raw_sites):
            # An older row (written before `_reject_non_string_site_fields`
            # existed, or hand-edited) can hold an entry `normalized_sites`
            # silently drops -- a container town/region, or one with no
            # town at all. Approving the rest would create fewer offices
            # than the request named with no sign anything was skipped,
            # so it is refused instead.
            raise HTTPException(400, "This request lists a location that could not be added")
        created: list[int] = []
        for i, site in enumerate(sites):
            fields = {**static_updates, "location": site["location"], "region": site["region"]}
            site_typed = _site_typed(site)
            if site_typed is not None:
                fields["location"] = site_typed.location_text
            # The street the site sent is saved on the new office. The length
            # backstop lives here too, so an older stored row writes nothing past
            # the office field's own cap.
            if site.get("address_line"):
                if len(site["address_line"]) > MAX_ADDRESS_LINE:
                    raise HTTPException(400, f"{SITES_KEY}.{i}.address_line is too long")
                fields["address_line"] = site["address_line"]
            # The site's own typed website is saved on its office only; a site without one keeps
            # the shared website (or none). The submit rule (`lead_keys.clean_url`) caps it; this is the backstop.
            if site.get("website"):
                if len(site["website"]) > LEAD_URL_MAX:
                    raise HTTPException(400, f"{SITES_KEY}.{i}.website is too long")
                fields["website"] = site["website"]
            office = Office(org_id=user.org_id, provider_name=fields.get("provider_name", "New office"))
            db.add(office)
            db.flush()
            for k, v in _office_columns(fields).items():
                setattr(office, k, v)
            if site_typed is not None:
                geo_write.file_office(db, user.org_id, office, site_typed)
            # Normalize-on-save, inside the one switch shared with search -- each new
            # site's spellings become the row's own names and its links follow (a held
            # clinic keeps the plain behavior).
            if specialty_links.release1_search_applies(db, user.org_id):
                fields, norm = _normalize_for_approval(
                    db, user.org_id, fields, stored_specialties)
                if norm is not None:
                    if "specialty" in norm.fields:
                        office.specialty = norm.fields["specialty"]
                    if "subspecialty" in norm.fields:
                        office.subspecialty = norm.fields["subspecialty"]
                    _apply_approved_vocabulary(db, user.org_id, office, norm, user, _approval_at)
            elif office.subspecialty and clinic_tags.tags_only(db, user.org_id):
                # The held side of the `release1` branch -- a new site has no previous
                # cell.
                clinic_tags.sync_office_tags(db, user.org_id, office, None)
            insurance_keys = _apply_insurance_and_custom(db, office, user.org_id, insurance_updates, None)
            # As create_office: every key written, plus each site's location
            # and region, plus each plan.
            for k in set(fields) | set(insurance_keys):
                touch.mark_touched(db, office, k, user, None, at=_approval_at)
            _apply_ages(db, office, ages_in, cr.payload, user)
            created.append(office.id)
        # All of them, or none: one commit covers every site, so a failure part
        # way through rolls the whole request back rather than leaving a
        # practice half-entered with no record of which half.
        cr.office_ids = created
        flag_modified(cr, "office_ids")
        # The first site, so the single-office links in the queue still resolve.
        cr.office_id = created[0]
    elif cr.change_type == "add_office":
        office = Office(org_id=user.org_id, provider_name=static_updates.get("provider_name", "New office"))
        db.add(office)
        db.flush()
        for k, v in _office_columns(static_updates).items():
            setattr(office, k, v)
        if _typed is not None:
            geo_write.file_office(db, user.org_id, office, _typed)
        # Normalize-on-save, inside the one switch shared with search (a held
        # clinic keeps the plain behavior).
        if specialty_links.release1_search_applies(db, user.org_id):
            _, norm = _normalize_for_approval(
                db, user.org_id, static_updates, stored_specialties)
            if norm is not None:
                if "specialty" in norm.fields:
                    office.specialty = norm.fields["specialty"]
                if "subspecialty" in norm.fields:
                    office.subspecialty = norm.fields["subspecialty"]
                _apply_approved_vocabulary(db, user.org_id, office, norm, user, _approval_at)
        elif office.subspecialty and clinic_tags.tags_only(db, user.org_id):
            # The held side of the `release1` branch -- a new office has no previous
            # cell.
            clinic_tags.sync_office_tags(db, user.org_id, office, None)
        insurance_keys = _apply_insurance_and_custom(db, office, user.org_id, insurance_updates, None)
        for k in set(static_updates) | set(insurance_keys):
            touch.mark_touched(db, office, k, user, None, at=_approval_at)
        _apply_ages(db, office, ages_in, cr.payload, user)
        cr.office_id = office.id
    else:
        targets = _target_offices(db, cr)
        expected = len(cr.office_ids or [cr.office_id])
        if len(targets) != expected:
            # All or nothing: partially applying a chain-wide change would leave
            # the directory inconsistent in a way nobody could see afterwards.
            raise HTTPException(404, "One or more offices this request targets no longer exist")
        for office in targets:
            before = {k: getattr(office, k, None) for k in static_updates}
            updates = dict(static_updates)
            norm = None
            # Normalize-on-save, inside the one switch shared with search -- the main
            # column follows the main link, a clinic without specialty links keeps the plain behavior,
            # and the stored payload is never rewritten.
            if specialty_links.release1_search_applies(db, user.org_id):
                updates, norm = _normalize_for_approval(
                    db, user.org_id, static_updates, stored_specialties,
                    previous_subspecialty=office.subspecialty)
            for k, v in _office_columns(updates).items():
                setattr(office, k, v)
            # A typed town files the office; a text-only change
            # of its location unfiles it (its old town no longer answers).
            if _typed is not None:
                geo_write.file_office(db, user.org_id, office, _typed)
            elif "location" in updates and before.get("location") != office.location:
                geo_write.unfile_office(office)
            if norm is not None:
                _apply_approved_vocabulary(db, user.org_id, office, norm, user, _approval_at)
            if ("subspecialty" in updates and office.subspecialty != before.get("subspecialty")
                    and clinic_tags.tags_only(db, user.org_id)):
                # The held side of the `release1` branch -- `before` holds the cell
                # from before `setattr`.
                clinic_tags.sync_office_tags(db, user.org_id, office, before.get("subspecialty"))
            insurance_keys = _apply_insurance_and_custom(db, office, user.org_id, insurance_updates, None)
            # Every changed STATIC_FIELDS key and plan key, on every target.
            # Values corrected by a remap count as approved, so they are stamped
            # exactly like any other. Every write of `pedi` a pending request still
            # carries reaches `mark_touched` here with `previous`, which runs the
            # Pedi hook.
            touch.mark_changed(db, office, before, updates, user, at=_approval_at)
            for k in insurance_keys:
                touch.mark_touched(db, office, k, user, None, at=_approval_at)
            _apply_ages(db, office, ages_in, cr.payload, user)

    cr.status = "Approved"
    cr.processed_by = user.id
    cr.processed_at = datetime.now(timezone.utc)
    audit.record(db, user, "change_request.approved", request_id=cr.id,
                 change_type=cr.change_type, submitted_by=cr.submitted_by,
                 offices=len(cr.office_ids or ([cr.office_id] if cr.office_id else [])))
    # Named after the offices are created or updated, so an add_offices approval
    # reports the practice as it now exists rather than as it was proposed.
    _notify_submitter(db, cr, user, "approved")
    db.commit()
    db.refresh(cr)
    return _serialize(db, cr)


@router.post("/{request_id}/reject", response_model=ChangeRequestOut, response_model_exclude_unset=True)
def reject_change_request(
    request_id: str,
    body: RejectIn = RejectIn(),  # noqa: B008  (an empty body's default; read, never changed)
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """Turn a request down, optionally saying why.

    The body is optional and defaults to empty, so a client that sends no
    body at all behaves exactly like one that sends no reason. Same shape as
    approve's ApproveIn.
    """
    touch.refuse_core_write(db, user.org_id)
    cr = _get_pending(db, user.org_id, request_id)
    if cr.status != "Pending":
        return _serialize(db, cr)
    reason = body.reason.strip()
    # Before the audit row and the notification, both of which would otherwise
    # carry a copy of it.
    phi_guard.check_text("reason", reason)
    cr.status = "Rejected"
    cr.rejection_reason = reason
    cr.processed_by = user.id
    cr.processed_at = datetime.now(timezone.utc)
    audit.record(db, user, "change_request.rejected", request_id=cr.id,
                 change_type=cr.change_type, submitted_by=cr.submitted_by,
                 # Only when given: an empty key on every rejection would make
                 # the exported trail wider for no information.
                 **({"reason": reason} if reason else {}))
    _notify_submitter(db, cr, user, "rejected", reason)
    db.commit()
    db.refresh(cr)
    return _serialize(db, cr)


def withdraw_request(db: Session, cr: ChangeRequest, actor: User) -> None:
    """The one withdrawal write: the request's status, who and when, its audit row. No commit."""
    cr.status = "Withdrawn"
    cr.processed_by = actor.id
    cr.processed_at = datetime.now(timezone.utc)
    audit.record(db, actor, "change_request.withdrawn", request_id=cr.id,
                 change_type=cr.change_type, submitted_by=cr.submitted_by)


@router.post("/{request_id}/withdraw", response_model=ChangeRequestOut, response_model_exclude_unset=True)
def withdraw_change_request(
    request_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.staff)),
):
    """The submitter takes their own pending request back.

    Only the person who filed it -- a steward closes someone else's request
    by rejecting it, which tells the submitter; a withdrawal needs no toast
    because the actor already knows. Withdrawing cancels the request's
    check job, so the checker never works a request nobody wants anymore.
    A request that is no longer pending is returned unchanged to its
    submitter, the same idempotent no-op approve and reject give an
    already-processed one; anyone else is refused (403) either way.
    """
    touch.refuse_core_write(db, user.org_id)
    cr = _get_pending(db, user.org_id, request_id)
    # The submitter check comes first: the idempotent answer for a decided
    # request is the submitter's alone, never any Basic account's in the
    # clinic.
    if cr.submitted_by != user.id:
        raise HTTPException(403, "Only the person who filed this request can withdraw it")
    if cr.status != "Pending":
        return _serialize(db, cr)
    withdraw_request(db, cr, user)
    db.commit()
    db.refresh(cr)
    return _serialize(db, cr)
