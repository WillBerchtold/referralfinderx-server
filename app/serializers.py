from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import object_session

from . import insurance_tree_read
from .models import Office

# Every OfficeOut column typed as a plain `str` (schemas.py), never
# `Optional[str]` -- so a stored database NULL there is not a valid value to
# hand back at all, and FastAPI's own response validation turns one into an
# uncaught 500 for the whole list it appears in, not just the one office.
# `phi_guard.normalize_office_nulls` refuses or clears a null the moment a
# write reaches it, but a row written before that check existed -- by a
# script, a copied tenant, or an older approval -- can still hold a
# literal NULL, so every reader coerces one back to "" as the last line of
# defense: no stored row can 500 a list.


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


# Insurance attribution: the one fixed label every office's
# `insurance_verified.method` carries. A constant, never a value from
# `insurance_status_sources.source_class` -- that table is never read for a
# response, at any access level.
INSURANCE_VERIFIED_METHOD = "ReferralFinderX data hygiene engine"

# Whether `office_insurance_status.verified_at` exists in this process's
# database. None until the first office is serialized, then the catalog's
# answer, kept for the life of the process. A deploy restarts into whatever
# layout is there, because this answer is not re-read until the process
# starts again.
_verified_column_present: Optional[bool] = None


def insurance_verified_available(db) -> bool:
    """Whether this database carries per-plan insurance dates.

    The one catalog read, cached on the process: `information_schema` on
    Postgres, `pragma table_info` on SQLite. False (the old behavior, and
    `insurance_verified: null`) when the column is absent -- or when the
    catalog itself cannot be read, so a catalog hiccup degrades to the old
    shape rather than failing the list.

    The cache is this process's own database. A copy into a second database
    must call `_probe_verified_column` itself and not this cache.
    """
    global _verified_column_present
    if _verified_column_present is None:
        _verified_column_present = _probe_verified_column(db)
    return _verified_column_present


def insurance_statuses_loader(db):
    """The one loader option for an office's insurance rows and their plans.

    The per-plan date is deferred (absent on a database that predates the
    engine migration), and a selectin load does not bring a deferred column
    with it: without the undefer, every status row read its date with one
    query of its own -- one statement per status row. Undeferred only when
    the catalog has the column,
    so a database without it never names it in a SELECT."""
    from sqlalchemy.orm import selectinload, undefer

    from .models import OfficeInsuranceStatus

    inner = [selectinload(OfficeInsuranceStatus.plan)]
    if insurance_verified_available(db):
        inner.append(undefer(OfficeInsuranceStatus.verified_at))
    return selectinload(Office.insurance_statuses).options(*inner)


def _probe_verified_column(db) -> bool:
    """The catalog's answer to "does the date column exist". Never raises."""
    try:
        bind = db.get_bind()
        dialect = bind.dialect.name if bind is not None else ""
        if dialect == "sqlite":
            rows = db.execute(text("PRAGMA table_info(office_insurance_status)")).fetchall()
            return any(row[1] == "verified_at" for row in rows)
        hit = db.execute(text(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'office_insurance_status'"
            " AND column_name = 'verified_at' LIMIT 1"
        )).first()
        return hit is not None
    except Exception:
        return False


def _reset_insurance_verified_cache() -> None:
    """Forget the catalog answer. Tests only: the missing-column test probes
    a database built without the column, then hands the suite's own layout
    back before any other test serializes an office."""
    global _verified_column_present
    _verified_column_present = None


def _insurance_verified(office: Office) -> Optional[dict]:
    """The office's one attribution object, or None.

    One object however many plans carry dates, and the latest date wins.
    None when no status on the office has a date, when the office is
    detached from any session, and when the database predates the engine
    migration -- in which case no `verified_at` attribute is ever touched,
    so the column's absence can never fail the read.
    """
    db = object_session(office)
    if db is None or not insurance_verified_available(db):
        return None
    # A hidden plan (kept, not shown) neither dates the line nor is named in it,
    # as office.insurance and insurance_tree_read.office_lines leave it out.
    shown = [row for row in office.insurance_statuses if not row.plan.hidden]
    dates = [row.verified_at for row in shown if row.verified_at is not None]
    if not dates:
        return None
    out = {"method": INSURANCE_VERIFIED_METHOD, "verified_at": max(dates)}
    # Plans on the same office that carry no date are not covered by the
    # line (a plan known only as an insurer lists it is a baseline, never
    # shown as verified). Named only when there are any.
    unconfirmed = sorted(row.plan.name for row in shown if row.verified_at is None)
    if unconfirmed:
        out["unconfirmed"] = unconfirmed
    return out


def _specialty_match_dict(value: Any) -> Optional[dict]:
    """A `directory_search.SpecialtyMatchValue` dataclass (or None) as the
    plain dict `OfficeOut.specialty_match` validates from -- built by hand,
    not `dataclasses.asdict`, matching `directory_search._office_node`'s own
    conversion so the two never drift."""
    if value is None:
        return None
    return {
        "tier": value.tier, "reason": value.reason, "label": value.label,
        "people": list(value.people), "people_count": value.people_count,
    }


def _derived_dict(value: Any) -> Optional[dict]:
    if value is None:
        return None
    return {"specialty": value.specialty, "town": value.town, "region": value.region}


def _specialty_names(value: Any) -> Optional[list]:
    """`specialty_lists`' `[{name, main}]` as the plain list
    `OfficeOut.specialties` validates from, or None (links off: left out
    of the JSON by OfficeOut's wrap serializer)."""
    if value is None:
        return None
    return [{"name": item["name"], "main": bool(item["main"])} for item in value]


def _widened_group_specialties(offices: list[Office], extras: dict) -> Optional[list[str]]:
    """A group row's `specialties` for an organization with links on: the
    names that are some site's main (sorted, distinct), then the other names
    (sorted, minus those). None when no site carries a list (links off), so
    the caller keeps `_distinct_sorted`."""
    mains: set[str] = set()
    others: set[str] = set()
    seen_any = False
    for o in offices:
        items = (extras.get(o.id) or {}).get("specialties")
        if items is None:
            continue
        seen_any = True
        for item in items:
            name = item["name"].strip()
            if not name:
                continue
            (mains if item["main"] else others).add(name)
    if not seen_any:
        return None
    return sorted(mains) + sorted(others - mains)


# The age fields a caller that loaded none gets: the same
# shape `age_filter.office_age_extras` fills, so `OfficeOut` never 500s over a
# missing key. Every route in routers/offices.py loads the real values.
_NO_AGE_EXTRAS = {
    "age_ranges": [], "clinician_age_ranges": [], "ages_text": "Ages not recorded",
    "ages_note": None, "age_match": None, "age_match_text": None,
}


def serialize_office(office: Office, extras: Optional[dict] = None) -> dict:
    """`extras` is one office's entry of `directory_search.office_extras_for`'s
    result (`{"specialty_match": ..., "derived": ...}`), or None for a caller
    that never asked for them -- every caller that does not pass one gets
    `specialty_match: null, derived: null`.

    The same dict carries the office's entry of `age_filter.office_age_extras`
    -- `age_ranges`, `clinician_age_ranges`, `ages_text` (the cell sentence),
    `ages_note` (with "since changed"), `age_match` and
    `age_match_text` -- all built by the server through app/ages.py. Each
    `age_ranges` row already carries its own `tag_id`/`tag_type` from
    `age_filter._range_out`; nothing here recomputes or strips them, so a
    program row round-trips to the exact tag it came
    from without this function needing to know about tags at all."""
    extras = extras or {}
    ages = {k: extras.get(k, default) for k, default in _NO_AGE_EXTRAS.items()}
    insurance, insurance_partial = insurance_tree_read.office_lines(office)
    return {
        "id": office.id,
        "provider_name": _text(office.provider_name),
        "specialty": _text(office.specialty),
        "subspecialty": _text(office.subspecialty),
        "location": _text(office.location),
        **_typed_filing(office),
        "region": _text(office.region),
        "phone": _text(office.phone),
        "fax": _text(office.fax),
        "new_patients": office.new_patients,
        "pedi": office.pedi,
        "spanish": office.spanish,
        "booking_delay": _text(office.booking_delay),
        "notes": _text(office.notes),
        "website": _text(office.website),
        "is_closed": office.is_closed,
        "closure": _closure(office),
        # The day an approved closure takes effect, while the office is still open; else None.
        "closing_on": _closing_on(office),
        "created_at": office.created_at,
        "updated_at": office.updated_at,
        "verified_at": office.verified_at,
        # Display name, not an id -- the client shows "Verified by J. Rivera",
        # and has no user directory to resolve an id against.
        "verified_by": _verifier_name(office),
        "ages_confirmed_by": None,
        # Keyed by plan name; a hidden plan's row is kept but never read out. Rolled up with
        # the office's answers on other insurance nodes (none: its rows unchanged).
        "insurance": insurance,
        # The lines a network or product answer below them makes partial; left out when empty (this dict and
        # OfficeOut's JSON alike), so every office without one keeps its exact shape.
        **({"insurance_partial": insurance_partial} if insurance_partial else {}),
        "insurance_verified": _insurance_verified(office),
        "custom": {row.column.name: row.value for row in office.custom_values},
        "specialty_match": _specialty_match_dict(extras.get("specialty_match")),
        "derived": _derived_dict(extras.get("derived")),
        # `specialties` is filled in `_with_ages` (`routers/offices.py`) for ids
        # lacking it; None (links off) is left out of the JSON by OfficeOut's wrap
        # serializer.
        "specialties": _specialty_names(extras.get("specialties")),
        # `GET /offices` only: the
        # office's group and practice names; null elsewhere and for an
        # office with none.
        "group_name": extras.get("group_name"),
        "practice_name": extras.get("practice_name"),
        **ages,
    }


def _typed_filing(office: Office) -> dict:
    """The office's own `town`/`place` as typed ids (app/geo_ids.py), null when it is not filed
    under a placed town. The place travels with its town only. `office.town` is loaded with the page
    (`selectinload(Office.town)` in the office routes)."""
    from sqlalchemy.orm import object_session

    from .geo_filter import is_own_town
    from .geo_ids import format_own, format_place, format_town

    row = office.town if office.town_id is not None else None
    geoid = getattr(row, "geoid", None)
    db = object_session(office)
    if row is not None and not geoid and getattr(row, "id", None) is not None and db is not None \
            and is_own_town(db, row):
        # A town the clinic keeps as typed (no Census town carries its name): its own row.
        return {"town": format_own(row.id), "place": None}
    if not geoid:
        return {"town": None, "place": None}
    return {"town": format_town(geoid),
            "place": format_place(office.place_alias_id) if office.place_alias_id else None}


def _closing_on(office: Office):
    """The scheduled closing day, or None: no scheduled closure, or the office is closed
    already. The list routes load the row with the page (`selectinload(Office.scheduled_closure)`)."""
    row = office.scheduled_closure
    if row is None or office.is_closed:
        return None
    return row.effective_on


def _closure(office: Office) -> Optional[dict]:
    """Closure detail, or None.

    Read from the satellite table rather than inferred from `is_closed`, so an
    office closed before this table existed reports the flag with no detail
    instead of a fabricated date.
    """
    c = office.closure
    if c is None:
        return None
    who = _same_clinic_person(office, c.recorded_by)
    return {
        "closed_on": c.closed_on,
        "reason": c.reason,
        "notes": c.notes,
        "successor_office_id": c.successor_office_id,
        "recorded_by": (who.display_name or who.username) if who else None,
        "recorded_at": c.recorded_at,
    }


def _same_clinic_person(office: Office, user):
    """`user` only when it belongs to the office's own clinic, else None.

    A person link (`verified_by_id`, `office_closures.recorded_by_id`) is a
    bare foreign key to `users` with no clinic in it, so a row written outside
    the app's own routes (a script, a copied tenant, a seed) could point a
    clinic A office at a clinic B person. Production writes cannot make that
    link, but the name must never cross clinics if one exists: such a link
    shows as no name."""
    if user is None or user.org_id != office.org_id:
        return None
    return user


def _verifier_name(office: Office) -> str | None:
    user = _same_clinic_person(office, office.verified_by)
    if user is None:
        return None
    # The organization's engine account reads as the engine, by its reserved
    # username (a display name is not trusted for this).
    from .engine_user import is_engine_username  # engine_user imports this module's byline

    if is_engine_username(user.username or ""):
        return INSURANCE_VERIFIED_METHOD
    return user.display_name or user.username


# --- Grouped view -----------------------------------------------------------
#
# One row standing for every office that shares a provider name. The fold is
# done here rather than in SQL for two reasons: string_agg is Postgres-only and
# SQLite backs both the test suite and local dev, and the insurance roll-up
# would need a second GROUP BY that the correlated EXISTS filters in
# routers/offices.py cannot be carried into.

# Scalar text fields that roll up to a shared value or to "varies".
_GROUP_TEXT_FIELDS = ("subspecialty", "phone", "fax", "booking_delay", "website")
_GROUP_STATUS_FIELDS = ("new_patients", "pedi", "spanish")


def _distinct_sorted(offices: list[Office], attr: str) -> list[str]:
    """Every distinct non-blank value of `attr`, sorted.

    Blanks are dropped rather than rendered as an empty entry: some offices
    carry no region or no location, and a list with a gap in it reads as a
    missing town rather than as a town nobody recorded.
    """
    return sorted({(getattr(o, attr) or "").strip() for o in offices} - {""})


def _rollup_text(offices: list[Office], attr: str) -> tuple[str, bool]:
    """(value, varies). The value is "" when the sites disagree."""
    values = {(getattr(o, attr) or "") for o in offices}
    if len(values) == 1:
        return values.pop(), False
    return "", True


def _rollup_status(values: set) -> tuple[str, bool]:
    """(status, varies) under the strict rule -- see GroupStatus.

    `values` is already normalized to plain strings by the caller, since a
    column may hold NULL for an office entered before the enum had a default.
    """
    if len(values) == 1:
        return values.pop(), False
    return "varies", True


def _status_str(value) -> str:
    """A Status enum, a bare string, or NULL, as one comparable string."""
    if value is None:
        return "unknown"
    return getattr(value, "value", value)


def serialize_office_group(
    provider_name: str, offices: list[Office], plan_names: list[str], extras: Optional[dict] = None,
) -> dict:
    """Fold the matching offices of one practice into a single row.

    `plan_names` is every insurance plan in the org's catalog, passed in so the
    group reports a status for each one -- including plans no site has a row
    against, which are `unknown` for exactly the reason the filter treats them
    that way (routers/offices.py, the `~any_row` branch): nobody has been asked.

    `extras` is the whole page's `office_extras_for` result, keyed by office
    id, so each site on `sites` carries its own `specialty_match` and
    `derived`; `OfficeGroupOut` itself does not change.
    """
    extras = extras or {}
    varies: list[str] = []

    row: dict[str, Any] = {
        "kind": "group",
        "provider_name": provider_name,
        "site_count": len(offices),
        # Mains then others when the sites carry lists, the distinct-sorted text
        # otherwise.
        "specialties": _widened_group_specialties(offices, extras) or _distinct_sorted(offices, "specialty"),
        "regions": _distinct_sorted(offices, "region"),
        "towns": _distinct_sorted(offices, "location"),
        "closed_count": sum(1 for o in offices if o.is_closed),
        "sites": [serialize_office(o, extras.get(o.id)) for o in offices],
    }

    for field in _GROUP_TEXT_FIELDS:
        value, differs = _rollup_text(offices, field)
        row[field] = value
        if differs:
            varies.append(field)

    for field in _GROUP_STATUS_FIELDS:
        value, differs = _rollup_status({_status_str(getattr(o, field)) for o in offices})
        row[field] = value
        if differs:
            varies.append(field)

    # Ages seen: the matching sites' shared text, or "Varies by location"
    # -- the strict rule GroupStatus follows, read off each site's own cell.
    texts = {site["ages_text"] for site in row["sites"]}
    if not texts:
        row["ages_text"] = "Ages not recorded"
    elif len(texts) == 1:
        row["ages_text"] = texts.pop()
    else:
        row["ages_text"] = "Varies by location"
        varies.append("age_ranges")

    # Absent row means unknown, matching the filter. Reading the join per office
    # rather than per plan keeps this O(sites x plans held) instead of a lookup
    # per plan per site.
    held = [{name: _status_str(status) for name, status in insurance_tree_read.office_lines(o)[0].items()}
            for o in offices]
    insurance: dict[str, str] = {}
    for plan in plan_names:
        value, differs = _rollup_status({site.get(plan, "unknown") for site in held})
        insurance[plan] = value
        if differs:
            varies.append(f"insurance:{plan}")
    row["insurance"] = insurance

    # The oldest verification, and None the moment any site was never verified.
    stamps = [o.verified_at for o in offices]
    row["verified_at"] = None if any(s is None for s in stamps) else min(stamps)

    row["varies"] = varies
    return row
