"""Filter counts for the empty Search page.

`GET /directory/filter-counts` describes the empty directory only: before
any criterion is on, each picker option and each chip says how many offices
choosing it alone would find ("Spanish spoken · 1 office"). Once a criterion
is on the app hides every count, so nothing here recounts under the current
search -- full faceted counts are out of scope.

The one rule: each count equals the search with only that one criterion,
through the same `OfficeQuery` and the same `routers.offices.
apply_office_filters` the directory runs. Closed offices are left out except
on the Include closed chip, whose count is the closed offices the chip would
add.

The page's standing toggles are not criteria (the app's own
`hasActiveCriteria` leaves them out): new patients (on by default), "or not
recorded" (`show_unknown`), and Include closed. The route takes them as
`new_patients`, `show_unknown` and `include_closed`, with `OfficeQuery`'s
own defaults, so a count is the list the click would show under the toggles
the page has on. With the defaults, every count is the plain one-criterion
`OfficeQuery`.

Counts come from grouped queries, one per dimension, never one per option:
the chips (taking new patients, Spanish, Include closed) in one statement,
every insurance plan in one, every town and county in one -- three
statements whatever the size of the catalog (towns run to hundreds).

Specialty is here too: `specialties` lists every option `GET /specialties`
lists, each with the offices a search for that specialty alone would find
under the same toggles and the same closed-office and ledger rules as the
other facets. `GET /specialties` itself counts every office of the org,
closed and ledgered ones included, whatever the page's toggles, so its
number can exceed the list the click opens; this one cannot. The names are
resolved the way `GET /specialties` resolves them
(`routers.specialties._specialty_option_counts`: the office's own text or
its practice's when blank, the office and person labels, the subspecialty
tokens and the office links, through `directory_search.names_for`), read once
for the whole org and credited only to the offices in scope, so the
specialty counts are a handful of statements whatever the number of options.
Subspecialty is not here: `GET /subspecialties` keeps its own counts.

The answer is counts only: catalog values the pickers already list beside a
number. No office row, no source field, no person.
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel
from sqlalchemy import and_, case, distinct, func, literal, or_, select, true, union, union_all
from sqlalchemy.orm import Session

from . import (
    directory_search,
    geo_filter,
    reserved_read,  # a deployment's hidden categories (none by default)
    specialty_links,
)
from .directory_search import _untouched
from .models import (
    InsurancePlan,
    LocationMapping,
    Office,
    OfficeInsuranceStatus,
    OfficeProvider,
    OfficeSpecialty,
    OfficeTag,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderTag,
    Specialty,
    Status,
    Tag,
    Town,
)
from .routers import offices as _offices
from .routers.offices import DEFAULT_SEARCH_FIELD, OfficeQuery
from .routers.specialties import _tokens

# --- Response models (here, not in app/schemas.py) ------------------------


class OptionCount(BaseModel):
    """One picker option and how many offices choosing it alone would find."""
    value: str
    count: int


class FilterCountsOut(BaseModel):
    """The empty directory, counted per option.

    - `insurances`: every plan `GET /catalog/insurance-plans` lists, in its
      order, keyed by the plan name the `insurances` filter sends.
    - `towns` and `counties`: every town and every county (region) of the
      clinic's location mappings (`GET /catalog/locations`), keyed by the
      value the `locations` filter sends, alphabetical. A name that is both
      a town and a county is in both lists with the same count: the filter
      matches either column.
    - `specialties`: every option `GET /specialties` lists, keyed by the
      value the `specialty` filter sends, alphabetical: the offices that
      specialty alone would find, under the same toggles and rules.
    - `places`: every typed location id (`town:`, `county:`, `place:`,
      `area:`; GET /catalog/places lists the options) that finds an office
      under these toggles, keyed by the id the `locations` filter sends, with
      that count; an option missing here finds none. Built by
      `geo_filter.option_counts`, over the same (office, id) pairs the filter
      itself reads, so a count is the list its option opens. `towns` and
      `counties` above are the old text options, kept unchanged for clients that
      still send text locations.
    - `new_patients`, `spanish`: the offices each chip alone would find.
    - `new_patients_taking`: of the offices in scope, those whose new-patients
      answer is accepted (never the unknown or never recorded ones the
      `new_patients` chip also finds while `show_unknown` is on).
    - `include_closed`: the closed offices the Include closed chip adds.
    """
    insurances: list[OptionCount]
    towns: list[OptionCount]
    counties: list[OptionCount]
    places: list[OptionCount] = []
    specialties: list[OptionCount]
    new_patients: int
    new_patients_taking: int
    spanish: int
    include_closed: int


# --- The query each count equals ------------------------------------------


def empty_query(
    *,
    new_patients: bool = False,
    show_unknown: bool = True,
    include_closed: bool = False,
    insurances: Optional[list[str]] = None,
    locations: Optional[list[str]] = None,
    spanish: bool = False,
    specialty: str = "",
) -> OfficeQuery:
    """An `OfficeQuery` with every value given (its `__init__` defaults are
    FastAPI `Query(...)` markers, so it cannot be built bare): the empty
    directory under the three toggles, plus at most the one criterion a
    count stands for. The route builds its base from it; the parity tests
    build each count's own search from it."""
    return OfficeQuery(
        name="", search_field=DEFAULT_SEARCH_FIELD, name_exact=False, specialty=specialty,
        insurances=list(insurances or []), subspecialties=[], tags=[], locations=list(locations or []),
        adult_only=False, pedi_only=False, spanish=spanish, new_patients=new_patients,
        show_unknown=show_unknown, include_closed=include_closed,
        age_from_months=None, age_under_months=None,
    )


def matching_offices(db: Session, org_id: str, f: OfficeQuery, *columns):
    """`f` as the directory applies it (`apply_office_filters`, no age), in
    `org_id`. The one base every count reads, and the reference the parity
    tests count against."""
    q = db.query(*(columns or (Office.id,))).filter(Office.org_id == org_id)
    q = _offices.apply_office_filters(q, org_id, f)
    return q.filter(reserved_read.shown(org_id))


def _new_patients_clause(show_unknown: bool):
    """`_apply_filters`' new-patients clause, word for word: accepted, plus
    unknown and never recorded while `show_unknown` is on."""
    allowed = [Status.accepted] + ([Status.unknown] if show_unknown else [])
    clause = Office.new_patients.in_(allowed)
    if show_unknown:
        clause = or_(clause, Office.new_patients.is_(None))
    return clause


def _count(expr):
    return func.coalesce(func.sum(case((expr, 1), else_=0)), 0)


# --- The three grouped reads ------------------------------------------------


def _chip_counts(db: Session, org_id: str, new_patients: bool, show_unknown: bool,
                 include_closed: bool) -> dict:
    """One statement over the toggles' offices with closed ones in: the
    offices in scope (closed ones only while Include closed is on), the
    Spanish and new-patients chips among them, and the closed offices the
    Include closed chip adds (`OfficeQuery` with `include_closed` true minus
    the same with it false)."""
    base = empty_query(new_patients=new_patients, show_unknown=show_unknown, include_closed=True)
    in_scope = true() if include_closed else Office.is_closed.is_(False)
    row = matching_offices(
        db, org_id, base,
        _count(in_scope).label("in_scope"),
        _count(and_(in_scope, Office.spanish == Status.accepted)).label("spanish"),
        _count(and_(in_scope, _new_patients_clause(show_unknown))).label("new_patients"),
        _count(and_(in_scope, Office.new_patients == Status.accepted)).label("new_patients_taking"),
        _count(Office.is_closed.is_(True)).label("closed"),
    ).one()
    return {"in_scope": int(row.in_scope), "spanish": int(row.spanish),
            "new_patients": int(row.new_patients),
            "new_patients_taking": int(row.new_patients_taking), "closed": int(row.closed)}


def _insurance_counts(db: Session, org_id: str, base_ids, in_scope: int, show_unknown: bool) -> list[dict]:
    """Every plan of the clinic, in the catalog's order, with the offices
    the `insurances` filter would find for it alone. One statement: the
    plans outer-joined to the status rows that decide it.

    With `show_unknown` off a plan matches an accepted row. With it on, it
    matches an accepted or unknown row, or no row at all for that plan
    (`_apply_filters`' `or_(matches, ~any_row)`): the only offices it does
    not find are the ones with a declined row, so the count is the offices
    in scope less those -- (office, plan) is the status table's key."""
    statuses = [Status.declined] if show_unknown else [Status.accepted]
    rows = (
        db.query(InsurancePlan.name, func.count(OfficeInsuranceStatus.office_id))
        .outerjoin(OfficeInsuranceStatus, and_(
            OfficeInsuranceStatus.plan_id == InsurancePlan.id,
            OfficeInsuranceStatus.status.in_(statuses),
            OfficeInsuranceStatus.office_id.in_(base_ids),
        ))
        .filter(InsurancePlan.org_id == org_id, InsurancePlan.hidden.is_(False))  # shown only
        .group_by(InsurancePlan.id, InsurancePlan.name, InsurancePlan.sort_order)
        .order_by(InsurancePlan.sort_order, InsurancePlan.name)
        .all()
    )
    # Answers on other insurance nodes move the offices they reach (none: `rows` unchanged).
    from . import insurance_tree_read
    rows = insurance_tree_read.adjust_counts(db, org_id, base_ids, show_unknown, rows)
    if show_unknown:
        return [{"value": name, "count": in_scope - n} for name, n in rows]
    return [{"value": name, "count": n} for name, n in rows]


def _location_keys(db: Session, org_id: str, base_ids):
    """(office id, lower-case place name) for every name the `locations`
    filter would find the office by -- `directory_search.location_predicate`'s
    three rules, each spelled as the names it matches:

    1. the old rule: the office's own region or location text;
    2. the town rule: an untouched linked office's town;
    3. the region rule: a linked office with no region of its own, through
       the clinic's mapping of its town (untouched) or of its location text
       (touched)."""
    in_base = Office.id.in_(base_ids)
    linked = Office.facility_id.isnot(None)
    untouched = _untouched("location")
    region_blank = or_(Office.region.is_(None), Office.region == "")
    own_region = select(Office.id.label("office_id"), func.lower(Office.region).label("key")).where(
        Office.org_id == org_id, in_base)
    own_location = select(Office.id.label("office_id"), func.lower(Office.location).label("key")).where(
        Office.org_id == org_id, in_base)
    linked_town = (
        select(Office.id.label("office_id"), func.lower(Town.name).label("key"))
        .join(Town, and_(Town.org_id == org_id, Town.id == Office.town_id))
        .where(Office.org_id == org_id, in_base, linked, untouched, Office.town_id.isnot(None))
    )
    mapped_from_town = (
        select(Office.id.label("office_id"), func.lower(LocationMapping.region).label("key"))
        .join(Town, and_(Town.org_id == org_id, Town.id == Office.town_id))
        .join(LocationMapping, and_(LocationMapping.org_id == org_id,
                                    func.lower(LocationMapping.town) == func.lower(Town.name)))
        .where(Office.org_id == org_id, in_base, linked, region_blank, untouched)
    )
    mapped_from_text = (
        select(Office.id.label("office_id"), func.lower(LocationMapping.region).label("key"))
        .join(LocationMapping, and_(LocationMapping.org_id == org_id,
                                    func.lower(LocationMapping.town) == func.lower(Office.location)))
        .where(Office.org_id == org_id, in_base, linked, region_blank, ~untouched)
    )
    return union_all(own_region, own_location, linked_town, mapped_from_town, mapped_from_text).subquery()


def _location_counts(db: Session, org_id: str, base_ids) -> tuple[list[dict], list[dict]]:
    """Every town and every county the clinic maps, each with the offices
    `locations=[that name]` alone would find. One statement: the mapping
    values outer-joined to the per-name distinct office counts."""
    keys = _location_keys(db, org_id, base_ids)
    per_key = (
        select(keys.c.key, func.count(distinct(keys.c.office_id)).label("n"))
        .group_by(keys.c.key)
        .subquery()
    )
    options = union(
        select(LocationMapping.town.label("value"), literal("town").label("kind"))
        .where(LocationMapping.org_id == org_id),
        select(LocationMapping.region.label("value"), literal("county").label("kind"))
        .where(LocationMapping.org_id == org_id),
    ).subquery()
    rows = db.execute(
        select(options.c.value, options.c.kind, func.coalesce(per_key.c.n, 0))
        .select_from(options.outerjoin(per_key, func.lower(options.c.value) == per_key.c.key))
    ).all()
    towns: dict[str, int] = {}
    counties: dict[str, int] = {}
    for value, kind, n in rows:
        if not (value or "").strip():
            continue
        (towns if kind == "town" else counties)[value] = int(n)

    def ordered(found: dict[str, int]) -> list[dict]:
        return [{"value": v, "count": found[v]} for v in sorted(found, key=lambda v: (v.lower(), v))]

    return ordered(towns), ordered(counties)


def _specialty_counts(db: Session, org_id: str, base_ids) -> list[dict]:
    """Every specialty option, with the offices in scope a search for it
    alone would find (the name rule, tiers 0 to 2: `OfficeQuery.specialty`
    through `directory_search.specialty_predicates`).

    The option universe and each office's names are the ones `GET
    /specialties` reads (`routers.specialties._specialty_option_counts`): the
    office text, or the practice's specialty when the text is blank (and its
    live practice links when specialty links are on); the office and person labels; the
    subspecialty tokens; the office's live specialty links; and the catalog.
    Every option is resolved in Python from `names_for`, never one query per
    option. The difference from that route is the audience: an office is
    credited only when it is in `base_ids` -- the offices the page's toggles
    keep, less the ledgered and (unless Include closed is on) the closed ones
    -- so a count is exactly the list its option opens."""
    in_scope = {oid for (oid,) in db.execute(base_ids)}
    office_rows = db.query(Office.id, Office.specialty, Office.practice_id).filter(
        Office.org_id == org_id, reserved_read.shown(org_id)).all()

    practice_ids = {pid for (_, specialty, pid) in office_rows if not specialty and pid is not None}
    practice_specialty_name: dict[int, str] = {}
    if practice_ids:
        rows = (
            db.query(Practice.id, Specialty.name)
            .outerjoin(Specialty, and_(Specialty.org_id == Practice.org_id, Specialty.id == Practice.specialty_id))
            .filter(Practice.org_id == org_id, Practice.id.in_(practice_ids))
            .all()
        )
        practice_specialty_name = {pid: name for pid, name in rows if name}

    office_label_rows = (
        db.query(OfficeTag.office_id, Tag.name)
        .join(Tag, and_(Tag.org_id == OfficeTag.org_id, Tag.id == OfficeTag.tag_id))
        .filter(OfficeTag.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    person_label_rows = (
        db.query(OfficeProvider.office_id, Tag.name)
        .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
        .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
        .join(Tag, and_(Tag.org_id == org_id, Tag.id == ProviderTag.tag_id))
        .filter(OfficeProvider.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    subspecialty_rows = (
        db.query(Office.id, Office.subspecialty)
        .filter(Office.org_id == org_id, Office.subspecialty != "", reserved_read.shown(org_id))
        .all()
    )
    link_rows = (
        db.query(OfficeSpecialty.office_id, Specialty.name)
        .join(Specialty, and_(Specialty.org_id == OfficeSpecialty.org_id,
                              Specialty.id == OfficeSpecialty.specialty_id))
        .join(Office, and_(Office.org_id == OfficeSpecialty.org_id, Office.id == OfficeSpecialty.office_id))
        .filter(OfficeSpecialty.org_id == org_id, Specialty.org_id == org_id, Office.org_id == org_id,
                OfficeSpecialty.ended_at.is_(None))
        .all()
    )

    option_names: dict[str, str] = {}
    for _, specialty, pid in office_rows:
        value = specialty or practice_specialty_name.get(pid, "")
        if value:
            option_names.setdefault(value.lower(), value)
    for (sname,) in (
        db.query(Specialty.name).filter(Specialty.org_id == org_id, Specialty.is_active.is_(True))
        .order_by(Specialty.id)
    ):
        option_names.setdefault(sname.lower(), sname)
    # As GET /specialties: a reserved name is no option.
    option_names = {k: v for k, v in option_names.items() if not reserved_read.is_reserved_name(v)}

    widen = specialty_links.release1_search_applies(db, org_id)
    practice_link_rows: list = []
    if widen and practice_ids:
        practice_link_rows = (
            db.query(PracticeSpecialty.practice_id, Specialty.name)
            .join(Specialty, and_(Specialty.org_id == PracticeSpecialty.org_id,
                                  Specialty.id == PracticeSpecialty.specialty_id))
            .filter(PracticeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    PracticeSpecialty.ended_at.is_(None),
                    PracticeSpecialty.practice_id.in_(practice_ids))
            .all()
        )
    norm_names_by_option = {
        key: {directory_search.normalise(n) for n in directory_search.names_for(name, widen=widen)}
        for key, name in option_names.items()
    }
    counted: dict[str, set[int]] = {key: set() for key in option_names}

    def credit(office_id: int, raw_text: str) -> None:
        if not raw_text or office_id not in in_scope:
            return
        norm = directory_search.normalise(raw_text)
        for key, norm_names in norm_names_by_option.items():
            if norm in norm_names:
                counted[key].add(office_id)

    for oid, specialty, pid in office_rows:
        credit(oid, specialty or practice_specialty_name.get(pid, ""))
    if practice_link_rows:
        blank_offices_by_practice: dict[int, list[int]] = {}
        for oid, specialty, pid in office_rows:
            if not specialty and pid is not None:
                blank_offices_by_practice.setdefault(pid, []).append(oid)
        for pid, name in practice_link_rows:
            for oid in blank_offices_by_practice.get(pid, []):
                credit(oid, name)
    for oid, name in office_label_rows:
        credit(oid, name)
    for oid, name in person_label_rows:
        credit(oid, name)
    for oid, name in link_rows:
        credit(oid, name)
    for oid, raw in subspecialty_rows:
        for token in _tokens(raw):
            credit(oid, token)

    return [
        {"value": name, "count": len(counted[key])}
        for key, name in sorted(option_names.items(), key=lambda kv: kv[1].lower())
    ]


def filter_counts(db: Session, org_id: str, *, new_patients: bool = False, show_unknown: bool = True,
                  include_closed: bool = False) -> dict:
    """The answer of `GET /directory/filter-counts`: four statements for the
    plans, text places, typed places and chips, and a fixed handful (not one per option) for the
    specialties."""
    chips = _chip_counts(db, org_id, new_patients, show_unknown, include_closed)
    base = empty_query(new_patients=new_patients, show_unknown=show_unknown, include_closed=include_closed)
    base_ids = select(matching_offices(db, org_id, base, Office.id).subquery().c.id)
    towns, counties = _location_counts(db, org_id, base_ids)
    places = geo_filter.option_counts(db, org_id, base_ids)
    return {
        "insurances": _insurance_counts(db, org_id, base_ids, chips["in_scope"], show_unknown),
        "towns": towns,
        "counties": counties,
        "places": [{"value": k, "count": n} for k, n in sorted(places.items()) if n > 0],
        "specialties": _specialty_counts(db, org_id, base_ids),
        "new_patients": chips["new_patients"],
        "new_patients_taking": chips["new_patients_taking"],
        "spanish": chips["spanish"],
        "include_closed": chips["closed"],
    }
