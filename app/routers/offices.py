import math
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, asc, case, desc, exists, false, func, or_
from sqlalchemy.orm import Session, selectinload

from .. import (
    age_filter,
    audit,
    clinic_tags,
    geo_write,  # the typed town on an office write
    markup_guard,
    normalize_office,
    office_rename,  # a copied office keeps the shared directory's name
    phi_guard,
    scheduled_closures,
    specialty_links,
    touch,
)
from .. import snapshots as snapshot_store  # the clinic's list lock
from ..auth import require_role, require_verified_user
from ..db import get_db
from ..models import (
    ChangeRequest,
    CustomColumn,
    InsurancePlan,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    OfficeInsuranceStatus,
    OfficeScheduledClosure,
    Organization,
    Role,
    Specialty,
    Status,
    Town,
    User,
)
from ..phone import canonicalise_fields
from ..schemas import (  # the typed town
    OfficeCreateGeo,
    OfficeGroupOut,
    OfficeOut,
    OfficePointOut,
    OfficeUpdateGeo,
    SimilarOffice,
)
from ..serializers import (
    INSURANCE_VERIFIED_METHOD,
    insurance_statuses_loader,
    serialize_office,
    serialize_office_group,
)
from ..unique_clash import lock_rows

# The static (non-insurance, non-custom) office columns a direct edit can
# touch -- kept in step with OfficeUpdate's own field list. Duplicated rather
# than imported from change_requests.STATIC_FIELDS: that module imports
# _apply_insurance_and_custom from this one, so importing back would be
# circular.
DIRECT_EDIT_FIELDS = {
    "provider_name", "specialty", "subspecialty", "location", "region",
    "phone", "fax", "new_patients", "pedi", "spanish", "booking_delay", "notes", "website",
}

router = APIRouter(prefix="/offices", tags=["offices"])

# Only these columns can be sorted on. An allow-list rather than passing the
# client's string to order_by, which would be an injection surface.
SORTABLE = {
    "provider_name": Office.provider_name,
    "specialty": Office.specialty,
    "subspecialty": Office.subspecialty,
    "location": Office.location,
    "region": Office.region,
    # `pedi` is not sortable: the Ages column keeps the key but a set of
    # ranges has no single order. A stale `sort=pedi` falls back to the
    # default.
    "new_patients": Office.new_patients,
    "spanish": Office.spanish,
}

DEFAULT_SORT = "provider_name"

# Which column the free-text box searches. An allow-list for the same reason
# SORTABLE is one: the client sends a string and it must never reach the query
# builder unchecked.
SEARCHABLE = {
    "provider_name": Office.provider_name,
    "phone": Office.phone,
    "fax": Office.fax,
    "notes": Office.notes,
}

DEFAULT_SEARCH_FIELD: Literal["provider_name"] = "provider_name"

# Fields where the stored value is a formatted number, so a literal substring
# match is close to useless -- nobody remembers whether a record was entered as
# "(262) 555-0123", "262-555-0123" or "2625550123", and typing the wrong one
# returns nothing.
NUMERIC_SEARCH_FIELDS = {"phone", "fax"}

# Stripped from both the column and the query before comparing them. Not a
# regex: SQLite (used by the tests and by local dev) has no regexp_replace,
# while `replace` exists in both it and Postgres, so nesting these is the one
# form that behaves identically in both.
_PHONE_SEPARATORS = ("(", ")", "-", " ", ".", "+", "/")


def _strip_separators(expr):
    """`expr` with every character in _PHONE_SEPARATORS removed."""
    for ch in _PHONE_SEPARATORS:
        expr = func.replace(expr, ch, "")
    return expr

# A `custom` dict on POST /offices or PATCH /offices/{id} has no natural
# ceiling of its own -- an org's real custom-column count is nowhere near
# this, so the bound is purely a safety net, not a business rule: a
# ~1 MB body with tens of thousands of entries spends most of its time in
# phi_guard's own walk before `_apply_insurance_and_custom` refuses the
# first unrecognized column name, so it is cheaper to cap before the walk
# runs than after it.
MAX_OFFICE_CUSTOM_ENTRIES = 200


def _reject_oversized_custom(custom: Optional[dict]) -> None:
    if custom is not None and len(custom) > MAX_OFFICE_CUSTOM_ENTRIES:
        raise HTTPException(400, f"custom: at most {MAX_OFFICE_CUSTOM_ENTRIES} entries")


def _check_office_markup(db: Session, org_id: str, office: Optional[Office], fields: dict,
                         custom: Optional[dict]) -> None:
    """No text shaped like web-page code in an office's typed fields
    (`app/markup_guard.py`): names, web addresses, phones, towns and
    specialty names may not hold < or >; notes, booking delay and
    custom-column values may not hold tag-shaped text. On an edit (`office`
    given) a value the office already holds -- an older one a client resends
    unchanged -- passes. Runs before anything is written; the office's
    current links and custom values are read only when a value fails the
    rule, so an ordinary save costs no extra statement."""
    markup_guard.check_office_fields(fields, current=[office] if office is not None else ())
    names = fields.get("specialties")
    try:
        markup_guard.check_specialty_names(names)
    except markup_guard.MarkupRefused:
        if office is None:
            raise
        held = {office.specialty}
        ids = [link.specialty_id for link in specialty_links.links_for(db, org_id, office)]
        if ids:
            held |= {row.name for row in db.query(Specialty).filter(Specialty.id.in_(ids)).all()}
        markup_guard.check_specialty_names([n for n in names if n not in held])
    try:
        markup_guard.check_custom_values(custom)
    except markup_guard.MarkupRefused:
        if office is None:
            raise
        current = {
            col.name: row.value
            for row, col in db.query(OfficeCustomValue, CustomColumn)
            .join(CustomColumn, CustomColumn.id == OfficeCustomValue.column_id)
            .filter(OfficeCustomValue.office_id == office.id, CustomColumn.org_id == org_id)
            .all()
        }
        markup_guard.check_custom_values(custom, current)


def _office_website_rule(office: Optional[Office], fields: dict) -> None:
    """The office's website follows the one website rule every clinic-sent website follows (app/lead_keys.py):
    `https://` in front when no scheme was typed, then a real web address or a 422 naming the field. Without it a
    scheme-less value would reach the ck_offices_website_url check constraint and answer 500. Runs after the markup
    guard (its refusal keeps its own shape), and a value the office already holds, resent unchanged, passes as it does
    there. Then the other check-constraint shapes (phi_guard.office_shape_problem), a 400 in plain words."""
    site = fields.get("website")
    if isinstance(site, str) and site.strip() and not (office is not None and site == office.website):
        from .. import lead_keys
        fields["website"] = lead_keys.clean_website("website", site)
    shape = phi_guard.office_shape_problem(
        {k: v for k, v in fields.items() if not (office is not None and k == "website" and v == office.website)})
    if shape:
        raise HTTPException(400, shape)


def _reject_null_office_fields(fields: dict) -> None:
    """Resolves every explicit null in `fields` through the one shared
    function every office-writing route calls -- `phi_guard.
    normalize_office_nulls` -- rather than redeclaring here which columns
    tolerate a null and which don't: one shared check does it, not a copy
    per route. `change_requests.py`'s submit, remap and approval backstop
    call the same function, over the same `STATIC_FIELDS` names, so an
    office-writing route and the change-request door can never drift on
    which columns these are or what a null on each one means.

    Mutates `fields` in place: a null for a nullable TEXT column (`notes`,
    `specialty`, ...) is rewritten to `""` there, so the caller's later
    `Office(**fields)`/`setattr` loop stores "clear this field" instead of a
    literal database NULL (which would fail every reader that expects a
    `str` there with a 500).

    Raises 400, naming only the key, for a null that cannot be resolved
    that way: a NOT NULL column (`provider_name`, `website`,
    `address_line`), or a nullable Status-enum column (`new_patients`,
    `pedi`, `spanish`), which has no empty value of its own to fall back to.

    `provider_name` never reaches this function as `None` from POST
    /offices -- `OfficeCreate.provider_name` is a required `str`, so
    pydantic itself refuses a null there with its own 422 before the route
    runs at all. `PATCH /offices/{id}` types every field `Optional`, so a
    null does reach here, and `website`'s and `address_line`'s own column
    default only rescues a fresh INSERT (SQLAlchemy substitutes the default
    for an explicit `None` there), never an UPDATE -- so both routes call
    this the same way, before either ever sets an attribute."""
    bad = phi_guard.normalize_office_nulls(fields)
    if bad:
        raise HTTPException(400, f"{bad} cannot be empty")


# A safety ceiling, not a page size. A filter broad enough to exceed it is a
# filter the user should narrow; the total in X-Total-Count tells them so.
MAX_LIMIT = 1000

# An unfiltered /offices call answers a page, not the whole directory: a
# fuzzing scanner sending many unfiltered requests would otherwise pull
# the directory again and again. A caller that wants more asks for it
# explicitly, up to MAX_LIMIT.
DEFAULT_LIMIT = 100


def _apply_filters(
    q, org_id, specialty, insurances, subspecialties, locations,
    adult_only, pedi_only, spanish, new_patients, show_unknown, include_closed,
    name="", search_field=DEFAULT_SEARCH_FIELD, name_exact=False,
    tags=None,
):
    # A deployment's hidden categories (none by default) apply here, the one
    # filter every directory read is built on (app/reserved_read.py).
    from .. import reserved_read
    q = q.filter(reserved_read.shown(org_id))
    if not include_closed:
        q = q.filter(Office.is_closed.is_(False))
    if name:
        # The `person` field is handled before the SEARCHABLE lookup below --
        # it is not a column search at all. `name_exact` never applies to it:
        # name_exact is "the sites of one practice", which person search has no
        # notion of.
        if search_field == "person":
            from .. import directory_search
            q = q.filter(directory_search.person_predicate(org_id, name))
        else:
            # An unrecognized field falls back to the name rather than 400ing:
            # this is a search box, and the worst outcome of a stale client
            # sending an old value is that it searches the name.
            field = search_field if search_field in SEARCHABLE else DEFAULT_SEARCH_FIELD
            column = SEARCHABLE[field]
            if name_exact:
                # Whole-value match, for the callers that want the sites of one
                # practice rather than a search. A substring search re-filtered in
                # the browser would silently lose siblings whenever the substring
                # matched enough other practices to fill the limit first.
                q = q.filter(func.lower(column) == name.strip().lower())
            elif field in NUMERIC_SEARCH_FIELDS:
                probe = "".join(c for c in name if c not in _PHONE_SEPARATORS)
                if probe:
                    # The typed text is plain text, `%` and `_` included.
                    from .. import tag_search
                    q = q.filter(_strip_separators(column).ilike(tag_search.like_literal_contains(probe),
                                                                 escape=tag_search.LIKE_ESCAPE))
                else:
                    # The term was nothing but separators, so there is no
                    # number to look for. Applying no filter here would
                    # quietly turn a failed search into the entire directory,
                    # which reads as "everyone matches" rather than "that
                    # isn't a number".
                    q = q.filter(false())
            elif field == "provider_name":
                # The substring branch adds `exists` clauses: the office's own name
                # (still `ilike`, folded into the predicate below), its group's name,
                # a group alias other than the legal name, and its practice's name.
                from .. import directory_search
                q = q.filter(directory_search.provider_name_predicate(q.session, org_id, name))
            else:
                from .. import tag_search  # plain text, `%` and `_` included
                q = q.filter(column.ilike(tag_search.like_literal_contains(name), escape=tag_search.LIKE_ESCAPE))
    if specialty:
        # The name rule: a specialty match is exact text or the
        # practice's specialty when blank (tier 0), an office label (tier 1),
        # a token of the clinic's own subspecialty text (tier 1), or a
        # person label (tier 2) -- any name in `names_for(specialty)`, not
        # only the searched spelling. The widened names apply only where
        # `release1_search_applies`, through the query's session.
        from .. import directory_search
        from ..specialty_links import release1_search_applies
        q = q.filter(directory_search.specialty_predicates(
            org_id, specialty, widen=release1_search_applies(q.session, org_id)).any_match)
    if subspecialties:
        # AND, not OR -- an office must offer every selected subspecialty, not just one.
        from .. import tag_search
        q = q.filter(and_(*[
            Office.subspecialty.ilike(tag_search.like_contains(s),
                                      escape=tag_search.LIKE_ESCAPE)
            for s in subspecialties]))
    if tags:
        # Typed picks: AND, like `subspecialties`. Parsed here, not by
        # `Query(...)`, so a refusal is a 400 in plain words, never a 422.
        from .. import tag_search
        widen = tag_search.links_apply(q.session, org_id)
        picks = tag_search.parse_tag_picks(tags)
        clauses = tag_search.pick_clauses(q.session, org_id, picks, widen)
        clauses = [c for c in clauses if c is not None]
        if len(clauses) < len(picks):
            q = q.filter(false())
        elif clauses:
            q = q.filter(and_(*clauses))
    if locations:
        # Typed ids (town:, county:, place:, area:) go through
        # app/geo_filter.py; any other value is old option text, answered by the
        # plain-text location predicate. Parsed here, like `tags`, so a
        # malformed typed id is a 400 in one fixed sentence that never echoes it.
        from .. import geo_filter
        try:
            clause = geo_filter.location_clause(org_id, locations)
        except ValueError:
            raise HTTPException(400, geo_filter.BAD_LOCATION)
        q = q.filter(clause)
    if insurances:
        # A hidden plan is left out of the filter as it is of the chips and counts,
        # so a saved search or pasted link naming one never filters on it invisibly.
        hidden_names = {n for (n,) in q.session.query(InsurancePlan.name).filter(
            InsurancePlan.org_id == org_id, InsurancePlan.hidden.is_(True),
            InsurancePlan.name.in_(list(insurances)))}
        insurances = [n for n in insurances if n not in hidden_names]
    if insurances:
        allowed = [Status.accepted] + ([Status.unknown] if show_unknown else [])
        clauses = []
        # `plan_name`, not `name`: reusing `name` here would shadow the search
        # term parameter of the same name, which is safe only while the search
        # filter is applied above this loop.
        for plan_name in insurances:
            matches = exists().where(
                and_(
                    OfficeInsuranceStatus.office_id == Office.id,
                    OfficeInsuranceStatus.plan_id == InsurancePlan.id,
                    InsurancePlan.org_id == org_id,
                    InsurancePlan.name == plan_name,
                    OfficeInsuranceStatus.status.in_(allowed),
                )
            )
            if show_unknown:
                # An office with *no row at all* for this plan has never been
                # asked about it, which is precisely what `unknown` means -- so
                # with "show unknown" on it has to match, the same as an office
                # carrying an explicit unknown. The EXISTS above is false when there
                # is no row, so without this clause every office never entered
                # against a plan would be invisible to every insurance filter,
                # including to users who deliberately ticked the box that promises to
                # include them. Absent rows are the common case, not an edge one.
                any_row = exists().where(
                    and_(
                        OfficeInsuranceStatus.office_id == Office.id,
                        OfficeInsuranceStatus.plan_id == InsurancePlan.id,
                        InsurancePlan.org_id == org_id,
                        InsurancePlan.name == plan_name,
                    )
                )
                clauses.append(or_(matches, ~any_row))
            else:
                clauses.append(matches)
        # An office whose answers on other insurance nodes reach a named plan is decided by the
        # roll-up (partial counts as accepting); with none in this clinic the clause is the one above.
        from .. import insurance_tree_read
        q = q.filter(insurance_tree_read.widen_filter(q.session, org_id, insurances, show_unknown, or_(*clauses)))
    if adult_only:
        q = q.filter(Office.pedi != Status.accepted)
    if pedi_only:
        q = q.filter(Office.pedi == Status.accepted)
    if spanish:
        q = q.filter(Office.spanish == Status.accepted)
    if new_patients:
        # Accepted -- and, while "show unknown" is on, the offices nobody has
        # asked yet. New patients is on by default, and a strict filter would
        # drop every open office whose status was never recorded from every
        # default search. Declined never shows while this is on. Pedi, Spanish
        # and Adults stay strict on purpose.
        allowed = [Status.accepted] + ([Status.unknown] if show_unknown else [])
        clause = Office.new_patients.in_(allowed)
        if show_unknown:
            clause = or_(clause, Office.new_patients.is_(None))
        q = q.filter(clause)
    return q


class OfficeQuery:
    """Every filter the directory accepts, in one place.

    /offices and /offices/groups answer the same question about the same rows
    and differ only in how they shape the answer. Declaring the filters twice
    would let them drift, and a filter that means one thing ungrouped and
    another grouped is the one defect a grouped view can have that a user
    cannot see. test_offices.py pins the query contract.
    """

    def __init__(
        self,
        name: str = Query(default="", max_length=200),
        # Which column `name` searches: SEARCHABLE's four keys or "person", the
        # only values the app sends. Anything else is a 422: a silent fallback
        # would let a path segment answer like the original, which a scanner
        # reads as path traversal. _apply_filters still falls back to the name
        # as a second line.
        search_field: Literal["provider_name", "phone", "fax", "notes", "person"] = Query(
            default=DEFAULT_SEARCH_FIELD),
        # Whole-value rather than substring. For "the other sites of this
        # practice", which is a lookup, not a search.
        name_exact: bool = False,
        # Capped the same way `name` is: nothing sends a longer value, and an
        # unbounded string reaches every specialty predicate this query builds.
        specialty: str = Query(default="", max_length=200),
        insurances: list[str] = Query(default=[]),
        subspecialties: list[str] = Query(default=[]),
        # Typed tag picks off the wire as `<type>:<name>`; parsed in
        # `_apply_filters` so a refusal is a 400 in plain words.
        # `subspecialties` is a separate, untyped filter.
        tags: list[str] = Query(default=[]),
        locations: list[str] = Query(default=[]),
        adult_only: bool = False,
        pedi_only: bool = False,
        spanish: bool = False,
        new_patients: bool = False,
        show_unknown: bool = True,
        include_closed: bool = False,
        # The patient's age: optional strings parsed in handler code by
        # `age_filter.parse_age_query`, so a refusal is a 400 in fixed plain
        # words, never a 422 in pydantic's. `pedi_only` and `adult_only`
        # above map to the Child and Adult chips when neither is given.
        age_from_months: Optional[str] = Query(default=None),
        age_under_months: Optional[str] = Query(default=None),
    ):
        self.name = name
        self.search_field = search_field
        self.name_exact = name_exact
        self.specialty = specialty
        self.insurances = insurances
        self.subspecialties = subspecialties
        self.tags = tags
        self.locations = locations
        self.adult_only = adult_only
        self.pedi_only = pedi_only
        # A malformed typed location id (town:, county:, place:,
        # area:) is refused here, for every route that takes the filter (even
        # one that would not apply it, like layer-matches without a specialty),
        # in one fixed sentence that never echoes the value.
        from .. import geo_filter
        try:
            geo_filter.parse_locations(locations)
        except ValueError:
            raise HTTPException(400, geo_filter.BAD_LOCATION)
        self.spanish = spanish
        self.new_patients = new_patients
        self.show_unknown = show_unknown
        self.include_closed = include_closed
        self.age_from_months = age_from_months
        self.age_under_months = age_under_months


def apply_office_filters(q, org_id: str, f: OfficeQuery, tier=None):
    """`f` applied to `q`. A thin adapter -- _apply_filters is untouched.

    The strict `pedi_only`/`adult_only` filters are not applied here --
    `age_filter.parse_age_query` turns them into the Child and Adult chips,
    and `tier` (the `age_tier` CASE, when the search has an age) is the one
    age filter, keeping every shown tier. `_apply_filters` itself keeps the
    strict flags for the directory search routes that still pass them."""
    q = _apply_filters(
        q, org_id, f.specialty, f.insurances, f.subspecialties, f.locations,
        False, False, f.spanish, f.new_patients,
        f.show_unknown, f.include_closed, f.name, f.search_field, f.name_exact,
        tags=getattr(f, "tags", None) or [],
    )
    if tier is not None:
        q = q.filter(age_filter.tier_filter(tier, f.show_unknown))
    return q


def _age_search(db: Session, org_id: str, f: OfficeQuery):
    """(the parsed age query, the tier CASE) -- both None without an age."""
    aq = age_filter.parse_age_query(f.age_from_months, f.age_under_months, f.adult_only, f.pedi_only)
    if aq is None:
        return None, None
    return aq, age_filter.age_tier(aq, age_filter.is_tenant(db, org_id))


def _with_ages(db: Session, user: User, offices: list, extras: Optional[dict] = None,
               tiers: Optional[dict] = None, aq=None) -> dict:
    """`extras` (the specialty-match entries, by office id) merged with each
    office's age fields, loaded for the whole page at once.

    `specialties` ([{name, main}]) is merged in for every id lacking it,
    read by `serialize_office`. `specialty_lists.office_lists` returns None
    for a clinic without specialty links, so nothing is merged there."""
    extras = dict(extras or {})
    ages = age_filter.office_age_extras(db, user.org_id, offices, user, tiers, aq)
    for oid, entry in ages.items():
        extras[oid] = {**(extras.get(oid) or {}), **entry}
    missing = [o for o in offices if (extras.get(o.id) or {}).get("specialties") is None]
    if missing:
        from .. import specialty_lists

        lists = specialty_lists.office_lists(db, user.org_id, missing)
        if lists:
            for oid, items in lists.items():
                extras[oid] = {**(extras.get(oid) or {}), "specialties": items}
    return extras


def _serialize_one(db: Session, user: User, office: Office) -> dict:
    """One office, as `get_office`, `verify_office`, `update_office` and
    `create_office` return it."""
    extras = dict(_with_ages(db, user, [office]).get(office.id) or {})
    return serialize_office(office, extras)


def _rollup_rank(column):
    """Sort key for a status column on a grouped row.

    0 every matching site accepted, 1 they disagree, 2 none accepted -- the same
    three outcomes serialize_office_group renders, so the order can never
    contradict the cell. A plain min() would sort a group whose sites mostly
    decline above one that all accept, while its cell read "varies".
    """
    accepted = func.sum(case((column == Status.accepted, 1), else_=0))
    total = func.count(Office.id)
    return case((accepted == total, 0), (accepted == 0, 2), else_=1)


# What a grouped row can be sorted by. A subset of SORTABLE: the group key is
# exact, three columns take the alphabetically first value (which is what the
# cell shows first, since it renders sorted), and the status columns take the
# roll-up rank above.
#
# `subspecialty` is deliberately absent. It is a comma-joined set, and the first
# member of a union of sets is not a fact about the practice. A request for it
# falls back to the default sort rather than 400ing, the same as an unrecognized
# search field.
GROUP_SORTABLE = {
    "provider_name": lambda: Office.provider_name,
    "specialty": lambda: func.min(Office.specialty),
    "location": lambda: func.min(Office.location),
    "region": lambda: func.min(Office.region),
    "new_patients": lambda: _rollup_rank(Office.new_patients),
    "spanish": lambda: _rollup_rank(Office.spanish),
}

# Groups per page. The grid asks for 100.
MAX_GROUP_LIMIT = 200

# A page of groups carries its offices inline, so this bounds the response. Set
# well above any real page (a directory of under a thousand offices, the largest
# practice about 20 sites) so a future data shape cannot turn a page load into a
# timeout.
MAX_GROUP_SITES_PER_PAGE = 2_000


def _directory_query(db: Session, user: User, filters: OfficeQuery):
    """GET /offices' rows for `filters`, before order and paging: (query, the parsed age query, the tier CASE).

    The caller's organization only, every filter of `OfficeQuery`, and with an age query the `age_tier` column
    beside each office. GET /offices/points narrows this same query, so the map can never show
    an office, or count one, that the list would not."""
    aq, tier = _age_search(db, user.org_id, filters)
    entities = (Office,) if tier is None else (Office, tier.label("age_tier"))
    q = db.query(*entities).filter(Office.org_id == user.org_id)
    return apply_office_filters(q, user.org_id, filters, tier), aq, tier


def _directory_order(q, tier, sort: str = DEFAULT_SORT, direction: str = "asc"):
    """The list's order. Without ORDER BY, Postgres is free to return two
    identical searches in different orders, which quietly breaks working a
    list top-down and re-running it tomorrow. The id tiebreaker keeps it total
    even when the sort column has duplicates -- otherwise paging can show or
    skip the same row twice. With an age query the tier leads: ORDER BY
    age_tier, <chosen sort>, id."""
    column = SORTABLE.get(sort, SORTABLE[DEFAULT_SORT])
    order = desc if direction == "desc" else asc
    if tier is not None:
        return q.order_by(tier, order(column), Office.id)
    return q.order_by(order(column), Office.id)


@router.get("", response_model=list[OfficeOut])
def list_offices(
    filters: OfficeQuery = Depends(),
    sort: str = DEFAULT_SORT,
    direction: str = "asc",
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    q, aq, tier = _directory_query(db, user, filters)

    # Counted before limit/offset so the client can say "25 of 318" and know
    # when a filter is too broad. With an age query it counts every shown
    # tier.
    total = q.order_by(None).count()
    q = _directory_order(q, tier, sort, direction)

    # Eager-load in 2 extra queries total instead of lazy-loading per office --
    # at hundreds of offices, N+1 here means N+1 round trips to a pooled,
    # network-hop-away Postgres instance, which is genuinely slow, not just
    # theoretically wasteful.
    q = q.options(
        insurance_statuses_loader(db),
        selectinload(Office.custom_values).selectinload(OfficeCustomValue.column),
        # serialize_office reads verified_by for the display name; without this
        # it is one extra query per row.
        selectinload(Office.verified_by),
        selectinload(Office.town),  # the office's typed town
        selectinload(Office.closure).selectinload(OfficeClosure.recorded_by),
        selectinload(Office.scheduled_closure),
    )
    page = q.offset(offset).limit(limit).all()
    # `age_match` is read from the labelled column, never recomputed.
    if tier is None:
        rows, tiers = page, {}
    else:
        rows = [o for o, _ in page]
        tiers = {o.id: t for o, t in page}

    # Filled after the page query: the match tier/reason/label for the
    # searched specialty, and the derived specialty/town/region a seeded
    # office's own blank columns don't carry.
    from .. import directory_search
    extras = directory_search.office_extras_for(db, user.org_id, filters.specialty, [o.id for o in rows])
    extras = _with_ages(db, user, rows, extras, tiers, aq)
    # The group and practice names for "Every office"'s group line: read
    # once for the page, so the client needs no second, tree-shaped read to
    # show them.
    for oid, names in directory_search.group_practice_names_for(db, user.org_id, rows).items():
        extras[oid] = {**(extras.get(oid) or {}), **names}

    if response is not None:
        # A header rather than an envelope, so the response body stays
        # list[OfficeOut] and existing clients keep working unchanged.
        response.headers["X-Total-Count"] = str(total)
    return [serialize_office(o, extras.get(o.id)) for o in rows]


# A malformed or inverted box. One fixed sentence that never echoes the value.
BAD_BBOX = "bbox must be four numbers, west,south,east,north, with west of east and south of north"


def _parse_bbox(raw: Optional[str]):
    """(west, south, east, north) from `w,s,e,n`, or None when no box was given. Four finite numbers on the globe,
    west below east and south below north (a box across the antimeridian is refused: no clinic map needs one);
    anything else is a 422."""
    if raw is None:
        return None
    parts = raw.split(",")
    try:
        if len(parts) != 4:
            raise ValueError
        west, south, east, north = (float(p) for p in parts)
    except ValueError:
        raise HTTPException(422, BAD_BBOX) from None
    if not all(math.isfinite(v) for v in (west, south, east, north)) or not (
            -180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise HTTPException(422, BAD_BBOX)
    return west, south, east, north


def _map_on(user: User = Depends(require_verified_user), db: Session = Depends(get_db)) -> User:
    """The caller, when its organization has the map switch on; otherwise 404 (the map does not exist for it).

    The switch is `organizations.map_view`, which a Master turns in Master settings (`PUT /map/switch`) or
    `python -m app.admin org map` changes (docs/map.md). The
    pins route's first dependency: FastAPI calls an endpoint's dependencies in declaration order and validates
    the endpoint's own query parameters only after them, so with the map off any request is the same 404, whatever
    its role, limit, box or filters (a malformed one included)."""
    org = db.get(Organization, user.org_id)
    if org is None or not org.map_view:
        raise HTTPException(404, "Not Found")
    return user


def _town_centers_of(db: Session, org_id: str, town_ids) -> dict:
    """{town id: {"lat", "lon"}} for the organization's towns among `town_ids` that have a center."""
    from .. import town_centers

    wanted = sorted({t for t in town_ids if t is not None})
    if not wanted:
        return {}
    towns = [town_centers.TownKey(id=r.id, name=r.name, state=r.state, geoid=r.geoid) for r in
             db.query(Town.id, Town.name, Town.state, Town.geoid).filter(Town.org_id == org_id, Town.id.in_(wanted))]
    return {tid: {"lat": lat, "lon": lon} for tid, (lat, lon) in town_centers.centers_for_towns(db, towns).items()}


# Declared before /{office_id} (FastAPI matches in declaration order; see /groups below).
@router.get("/points", response_model=list[OfficePointOut])
def office_points(
    user: User = Depends(_map_on),
    filters: OfficeQuery = Depends(),
    bbox: Optional[str] = Query(default=None, max_length=200),
    # A map takes the whole filtered set at once, so the default is the list's safety ceiling, not its page.
    limit: int = Query(default=MAX_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
):
    """The pins for GET /offices' filtered offices that have a point, in the list's default order: each
    `{id, lat, lon}`, plus `address` (the office's street line with its unit) when it has one and `townCenter`
    (its town's center, app/town_centers.py) when its town has one. The list's own query (`_directory_query`): the
    same organization, filters, sign-in and closed-office rule. X-Total-Count is the list's header for the same
    filters (offices without a point included); X-Unplaced-Count is how many of those have no point: they are
    counted, never pinned. `bbox=w,s,e,n` narrows the pins to the box and leaves both counts alone. With the
    organization's map switch off, the route does not exist for it: 404 from `_map_on`, ahead of every parameter
    check."""
    box = _parse_bbox(bbox)
    q, _aq, tier = _directory_query(db, user, filters)
    total = q.order_by(None).count()
    unplaced = q.filter(Office.lat.is_(None)).order_by(None).count()
    pins = q.filter(Office.lat.isnot(None))
    if box is not None:
        west, south, east, north = box
        pins = pins.filter(Office.lon.between(west, east), Office.lat.between(south, north))
    pins = _directory_order(pins, tier).with_entities(Office.id, Office.lat, Office.lon, Office.address_line,
                                                      Office.town_id)
    rows = pins.offset(offset).limit(limit).all()
    centers = _town_centers_of(db, user.org_id, (r.town_id for r in rows))
    if response is not None:
        response.headers["X-Total-Count"] = str(total)
        response.headers["X-Unplaced-Count"] = str(unplaced)
    return [{"id": r.id, "lat": r.lat, "lon": r.lon, "address": (r.address_line or "").strip() or None,
             "townCenter": centers.get(r.town_id)} for r in rows]


# Declared before /{office_id} (FastAPI matches in declaration order; see /groups below).
@router.get("/home")
def office_home(user: User = Depends(_map_on), db: Session = Depends(get_db)):
    """Where the search map opens before any search: `{"bounds": [[west, south], [east, north]]}`, the area of the
    caller's own placed offices (the list's own rows with no filter: the same organization, sign-in and
    closed-office rule as GET /offices/points), far-off strays left out, with a little margin (app/map_home.py);
    `{"bounds": null}` when none is placed. A box, never an office's point. 404 while the map is off, as the pins."""
    from .. import map_home

    everything = OfficeQuery(name="", search_field=DEFAULT_SEARCH_FIELD, name_exact=False, specialty="",
                             insurances=[], subspecialties=[], tags=[], locations=[], adult_only=False,
                             pedi_only=False, spanish=False, new_patients=False, show_unknown=True,
                             include_closed=False, age_from_months=None, age_under_months=None)
    q, _aq, _tier = _directory_query(db, user, everything)
    rows = q.filter(Office.lat.isnot(None), Office.lon.isnot(None)).order_by(None) \
        .with_entities(Office.lat, Office.lon).limit(HOME_POINTS).all()
    box = map_home.home_box((r.lat, r.lon) for r in rows)
    return {"bounds": [list(box[0]), list(box[1])] if box else None}


# The most offices the opening area is worked out from: well above any clinic's directory.
HOME_POINTS = 20_000


# Declared before /{office_id}: FastAPI matches in declaration order, so with
# the dynamic route first, a request for /offices/groups is parsed as an office
# id and 422s.
@router.get("/groups", response_model=list[OfficeGroupOut])
def list_office_groups(
    filters: OfficeQuery = Depends(),
    sort: str = DEFAULT_SORT,
    direction: str = "asc",
    limit: int = Query(default=MAX_GROUP_LIMIT, ge=1, le=MAX_GROUP_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
    # The same guard as the ungrouped list. This is a way of reading the
    # directory, not a capability, so every access level has it.
    user: User = Depends(require_verified_user),
):
    """The same offices as GET /offices, one row per provider name.

    A separate route rather than a flag, because a flag would put two contracts
    on one path: the response shape, the sortable set, and the unit of `limit`,
    `offset` and X-Total-Count all change meaning. A client that had not been
    updated would be silently wrong rather than plainly broken.

    Both queries below run through the same OfficeQuery instance, so a group can
    never claim a site the ungrouped list would not return.
    """
    aq, tier = _age_search(db, user.org_id, filters)

    def filtered(*columns):
        q = db.query(*columns) if columns else db.query(Office)
        return apply_office_filters(q.filter(Office.org_id == user.org_id), user.org_id, filters, tier)

    # Phase 1: the keys, the counts and the page. Only what SQL is unambiguously
    # good at, and the only part that has to be right for paging to be stable.
    # With an age query each group also carries the lowest tier among its
    # matching sites, and groups order by it first.
    key_columns = [Office.provider_name, func.count(Office.id).label("site_count")]
    if tier is not None:
        key_columns.append(func.min(tier).label("age_tier"))
    keys_q = filtered(*key_columns).group_by(Office.provider_name)
    total_groups = keys_q.order_by(None).count()
    total_sites = filtered(Office.id).order_by(None).count()

    expr = GROUP_SORTABLE.get(sort, GROUP_SORTABLE[DEFAULT_SORT])()
    order = desc if direction == "desc" else asc
    # provider_name tiebreaks, and is unique across groups by construction, so
    # the order is total and paging can neither repeat nor skip a group. Same
    # reasoning as the Office.id tiebreaker in list_offices.
    ordering = [order(expr), Office.provider_name]
    if tier is not None:
        ordering.insert(0, func.min(tier))
    page = (
        keys_q.order_by(*ordering)
        .offset(offset)
        .limit(limit)
        .all()
    )

    if sum(k.site_count for k in page) > MAX_GROUP_SITES_PER_PAGE:
        raise HTTPException(
            400,
            "Too many locations on one page. Narrow the filter or ask for fewer groups.",
        )

    # Phase 2: the offices behind exactly this page, matched the same way.
    #
    # The eager loads are list_offices' in full, and have to be. A grouped row
    # carries its offices inline, each serialized by serialize_office, which
    # reads closure, verified_by and custom_values -- so narrowing this to the
    # insurance join alone (which is what the roll-up itself needs) would cost
    # two lazy loads per office instead: hundreds of extra round trips to a
    # pooled, network-hop-away Postgres for one grouped page, making grouping
    # slower than not grouping. Anything added to OfficeGroupOut or to the
    # sites it carries needs its loader here.
    names = [k.provider_name for k in page]
    member_entities = (Office,) if tier is None else (Office, tier.label("age_tier"))
    members = (
        filtered(*member_entities)
        .filter(Office.provider_name.in_(names))
        .options(
            insurance_statuses_loader(db),
            selectinload(Office.custom_values).selectinload(OfficeCustomValue.column),
            selectinload(Office.verified_by),
            selectinload(Office.town),  # the office's typed town
            selectinload(Office.closure).selectinload(OfficeClosure.recorded_by),
            selectinload(Office.scheduled_closure),
        )
        .order_by(Office.location, Office.id)
        .all()
    )
    if tier is None:
        member_tiers: dict = {}
    else:
        member_tiers = {o.id: t for o, t in members}
        members = [o for o, _ in members]

    by_name: dict[str, list[Office]] = {n: [] for n in names}
    for office in members:
        by_name[office.provider_name].append(office)

    # Every plan in the catalog, so a group reports a status for each -- the
    # grid's insurance columns are per-plan and a missing key would read as a
    # gap rather than as "nobody has been asked".
    plan_names = [
        p.name
        for p in db.query(InsurancePlan)
        .filter(InsurancePlan.org_id == user.org_id, InsurancePlan.hidden.is_(False))  # hidden plans left out
        .order_by(InsurancePlan.name)
        .all()
    ]

    # Filled after the page query, over every site on the page at once:
    # grouped rows carry both on their sites; OfficeGroupOut does not
    # change.
    from .. import directory_search
    extras = directory_search.office_extras_for(db, user.org_id, filters.specialty, [o.id for o in members])
    extras = _with_ages(db, user, members, extras, member_tiers, aq)

    if response is not None:
        response.headers["X-Total-Count"] = str(total_groups)
        # The second number the grid needs, so it can say "604 practices, 873
        # locations" and a user can tell that grouping hid nothing.
        response.headers["X-Total-Site-Count"] = str(total_sites)
    groups = [serialize_office_group(k.provider_name, by_name[k.provider_name], plan_names, extras) for k in page]
    return groups


# Declared before /{office_id}: FastAPI matches in declaration order, so with
# the dynamic route first, a request for /offices/similar is parsed as an
# office id and 422s.
@router.get("/similar", response_model=list[SimilarOffice])
def similar_offices(
    # Bounded deliberately: this runs SequenceMatcher against every office in
    # the org, which is O(probe x candidate). An unbounded probe is a CPU DoS --
    # a 50KB name takes tens of seconds per request, and the limiter allows 120
    # a minute. Real office names are far under 200 characters.
    name: str = Query(max_length=200),
    # The street the add-office wizard sends, so same-street duplicates
    # surface with an address reason.
    address_line: str = Query(default="", max_length=200),
    limit: int = Query(default=5, ge=1, le=20),
    db: Session = Depends(get_db),
    # staff+, for two reasons: only the add/edit flows call it, and it is the
    # most expensive endpoint in the app. Narrowing who can reach a known CPU
    # amplifier costs nothing when no Lite feature uses it.
    user: User = Depends(require_role(Role.staff)),
):
    """Offices whose name resembles `name`, for duplicate-checking during entry.

    Deliberately looser than the 0.86 the quality report uses. That one runs
    unattended and reports pairs as problems, so it has to be confident. This
    one is advisory -- a human is reading the answer and deciding -- so a few
    extra near-misses cost nothing and a missed duplicate costs a duplicate.

    Substring hits are surfaced regardless of ratio: "Cardiology" inside
    "Example University Health Cardiology" scores poorly on SequenceMatcher
    because of the length difference, but it is exactly what someone typing a
    new office name needs to see.

    Vocabulary-aware: specialty words expand through the vocabulary ("gi"
    reads as "gastroenterology"), offices of disjoint specialties ("urology"
    vs "neurology") are never duplicates, and the answer carries a plain
    reason instead of asking the reader to judge a percentage. Deliberately
    not switched per clinic: the urology/neurology confusion is wrong for
    every clinic at once.
    """
    from ..duplicate_check import similar

    probe = name.strip().lower()
    if len(probe) < 3:
        return []

    rows = db.query(
        Office.id,
        Office.provider_name,
        Office.location,
        Office.specialty,
        Office.is_closed,
        Office.address_line,
    ).filter(Office.org_id == user.org_id, _reserved().shown(user.org_id)).all()

    return similar(name, address_line, rows, limit)


@router.get("/closed", response_model=list[OfficeOut])
def list_closed_offices(
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """Every closed office, with the detail of why and when.

    Steward+ because this is the review surface for the closure workflow: staff
    propose a closure, a steward approves it, and this is where they see the
    result and can spot one that was closed in error. Ordinary search reaches
    closed offices too, via `include_closed`, but only one at a time and
    without the closure metadata.

    Ordered by closure date, newest first, so the most recent decisions -- the
    ones most likely to be wrong -- are at the top. Offices closed before the
    closure table existed have no date and sort last.
    """
    rows = (
        db.query(Office)
        .options(
            insurance_statuses_loader(db),
            selectinload(Office.custom_values).selectinload(OfficeCustomValue.column),
            selectinload(Office.verified_by),
            selectinload(Office.town),  # the office's typed town
            selectinload(Office.closure).selectinload(OfficeClosure.recorded_by),
            selectinload(Office.scheduled_closure),
        )
        .outerjoin(OfficeClosure, OfficeClosure.office_id == Office.id)
        .filter(Office.org_id == user.org_id, Office.is_closed.is_(True), _reserved().shown(user.org_id))
        .order_by(desc(OfficeClosure.closed_on).nullslast(), Office.provider_name)
        .all()
    )
    extras = _with_ages(db, user, rows)
    return [serialize_office(o, extras.get(o.id)) for o in rows]


# The engine's name, never a person's; mirrors routers/history.py, from
# the same constant.
PIPELINE_VERIFIER = INSURANCE_VERIFIED_METHOD


def _pipeline_verified(db: Session, office: Office) -> bool:
    """Whether the verified badge was set by a harvest fill rather than by a
    person: no verifier recorded, and a fill applied to this office on the
    same day the badge was set -- the apply step sets both in one
    transaction. A deleted verifier nulls the same column, which is why the
    null alone is not enough. One small query, on the single-office read
    only; the list never reports a verifier's name."""
    if office.verified_by_id is not None or office.verified_at is None:
        return False
    day = office.verified_at.date()
    fills = (
        db.query(ChangeRequest.processed_at)
        .filter(
            ChangeRequest.office_id == office.id,
            ChangeRequest.change_type == "harvest_apply",
            ChangeRequest.status == "Applied",
            ChangeRequest.processed_at.isnot(None),
        )
        .all()
    )
    return any(at.date() == day for (at,) in fills)


def _reserved():
    """app/reserved_read.py, imported at call time."""
    from .. import reserved_read
    return reserved_read


class OfficeRecordOut(OfficeOut):
    """The record page's one office: `OfficeOut` plus the street,
    `address_line`, a value the clinic reads (never a source). Null when the
    office has none. The list and write routes keep `OfficeOut`."""
    address_line: Optional[str] = None
    # True when the clinic may rename this office (it is not copied from the shared directory).
    name_editable: bool = False


@router.get("/{office_id}", response_model=OfficeRecordOut)
def get_office(office_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user)):
    office = (
        db.query(Office)
        .options(
            insurance_statuses_loader(db),
            selectinload(Office.custom_values).selectinload(OfficeCustomValue.column),
            selectinload(Office.verified_by),
            selectinload(Office.town),  # the office's typed town
            selectinload(Office.closure).selectinload(OfficeClosure.recorded_by),
            selectinload(Office.scheduled_closure),
        )
        .filter(Office.id == office_id, Office.org_id == user.org_id, _reserved().shown(user.org_id))
        .first()
    )
    if office is None:
        raise HTTPException(404, "Office not found")
    data = _serialize_one(db, user, office)
    # A badge the pipeline set names the engine, so the record's gloss can
    # say the data hygiene engine filled it rather than "checked" by nobody.
    # The timeline route makes the same call from its own rows.
    if data["verified_by"] is None and _pipeline_verified(db, office):
        data["verified_by"] = PIPELINE_VERIFIER
    data["address_line"] = (office.address_line or "").strip() or None
    # Whether Suggest a change offers the Office name box (the server refuses it anyway).
    data["name_editable"] = office_rename.name_editable(db, office)
    return data


@router.post("/{office_id}/verify", response_model=OfficeOut)
def verify_office(
    office_id: int, db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff)),
):
    """Record that a human checked this record and it was still correct today.

    Open to every role that maintains the directory, unlike the edit paths.
    Confirming what is already on file changes no data, and the people placing
    the calls are the ones who learn a number is still good -- routing that
    through change-request review would mean it never gets recorded.

    Lite accounts are the exception: `verified_at` is a claim the whole
    directory trusts, stamped with the name of whoever made it. Someone reading
    the directory to a patient is not in a position to make that claim, and a
    front-line user clicking it out of helpfulness would quietly reset the
    staleness clock on a record nobody actually checked.
    """
    touch.refuse_core_write(db, user.org_id)
    office = db.query(Office).filter(Office.id == office_id, Office.org_id == user.org_id,
                                     _reserved().shown(user.org_id)).first()
    if office is None:
        raise HTTPException(404, "Office not found")
    office.verified_at = datetime.now(timezone.utc)
    office.verified_by_id = user.id
    # In the same commit as the stamp (app/audit.py). Ids only.
    audit.record(db, user, "office.verified", office_id=office.id)
    db.commit()
    db.refresh(office)
    return _serialize_one(db, user, office)


@router.delete("/{office_id}/scheduled-closure", status_code=204)
def cancel_scheduled_closure(
    office_id: int, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Cancel an office's closing day before it comes. Stewards only, the role that approves
    closures. 404 for an office outside the caller's clinic (as everywhere: a 403 would confirm the id) and for an
    office with no closing day. Deletes the one row and records `scheduled_closure.cancelled`; nothing on the office
    changes (it is open until its day), so there is no touch stamp. The approved request stays approved."""
    touch.refuse_core_write(db, user.org_id)
    office = db.query(Office).filter(Office.id == office_id, Office.org_id == user.org_id,
                                     _reserved().shown(user.org_id)).first()
    if office is None:
        raise HTTPException(404, "Office not found")
    row = (db.query(OfficeScheduledClosure)
           .filter(OfficeScheduledClosure.office_id == office.id, OfficeScheduledClosure.org_id == user.org_id)
           .with_for_update().first())
    if row is None:
        raise HTTPException(404, scheduled_closures.NOT_SCHEDULED)
    # In the same commit as the delete (app/audit.py). Ids and the day only.
    audit.record(db, user, scheduled_closures.CANCELLED_EVENT, office_id=office.id,
                 request_id=row.change_request_id, closing_on=row.effective_on.isoformat())
    db.delete(row)
    db.commit()
    return Response(status_code=204)


def _apply_insurance_and_custom(db: Session, office: Office, org_id: str,
                                 insurance: Optional[dict], custom: Optional[dict]) -> list[str]:
    """Applies `insurance` and `custom`, and returns the touch keys
    (`insurance:<plan id>`, `custom:<column id>`) for each plan or column
    whose stored value this call actually changed, so a custom edit leaves a
    trace in both the `office.edited` audit event and a touch stamp.
    """
    changed_keys: list[str] = []
    if insurance:
        for plan_name, status in insurance.items():
            plan = db.query(InsurancePlan).filter(
                InsurancePlan.org_id == org_id, InsurancePlan.name == plan_name
            ).first()
            if plan is None:
                # Never the typed name: an unrecognized plan_name is exactly
                # as attacker-controlled as any other free-text value, and
                # create_office/update_office already run the door check over
                # every key and value of this same dict before
                # _apply_insurance_and_custom is ever called.
                raise HTTPException(400, "That insurance plan was not found.")
            row = db.query(OfficeInsuranceStatus).filter_by(office_id=office.id, plan_id=plan.id).first()
            if row is None:
                row = OfficeInsuranceStatus(office_id=office.id, plan_id=plan.id, status=status)
                db.add(row)
                changed_keys.append(f"insurance:{plan.id}")
            elif row.status != status:
                row.status = status
                changed_keys.append(f"insurance:{plan.id}")
    if custom:
        for col_name, value in custom.items():
            col = db.query(CustomColumn).filter(
                CustomColumn.org_id == org_id, CustomColumn.name == col_name
            ).first()
            if col is None:
                raise HTTPException(400, "That custom column was not found.")
            row = db.query(OfficeCustomValue).filter_by(office_id=office.id, column_id=col.id).first()
            if row is None:
                row = OfficeCustomValue(office_id=office.id, column_id=col.id, value=value)
                db.add(row)
                changed_keys.append(f"custom:{col.id}")
            elif row.value != value:
                row.value = value
                changed_keys.append(f"custom:{col.id}")
    return changed_keys


@router.post("", response_model=OfficeOut, status_code=201)
def create_office(
    body: OfficeCreateGeo, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Direct office creation. Staff-submitted new offices go through change requests instead."""
    # Before anything else but the clinic's list lock, including the phi_guard checks below: a
    # master organization changes only through the harvest checks.
    # A save naming a specialty or subspecialty keys or creates catalog rows through
    # normalize_office, which an Undo deletes and recreates -- so it takes the clinic's list lock (the restore's)
    # first, before any office read or row lock, the order a restore takes them in. Other saves never wait on it.
    if normalize_office.names_catalog_field(body.model_fields_set):
        snapshot_store.lock_clinic_list(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    # `check_value`, not a flat check_fields on the values alone: a custom
    # column name or an insurance plan name is exactly as attacker-typed as
    # its value, and an unrecognized one is echoed by
    # _apply_insurance_and_custom below unless it is refused here first.
    _reject_oversized_custom(body.custom)
    phi_guard.check_text("notes", body.notes)
    phi_guard.check_value("custom", body.custom, key_rules=phi_guard.NAME_RULES)
    phi_guard.check_value("insurance", body.insurance, key_rules=phi_guard.NAME_RULES)
    fields = canonicalise_fields(body.model_dump(
        exclude={"insurance", "custom", *age_filter.AGE_PAYLOAD_KEYS}, exclude_unset=True))
    _reject_null_office_fields(fields)
    # Every typed office field under its own rules (phi_guard.OFFICE_FIELD_RULES).
    phi_guard.check_office_fields(fields)
    _check_office_markup(db, user.org_id, None, fields, body.custom)
    _office_website_rule(None, fields)
    # The list has no Office column -- it only drives the links -- so it
    # leaves `fields` before the row is built. Validated here (400 in plain
    # words), normalized inside the switch below.
    specialties_sent = "specialties" in fields
    specialties_in = fields.pop("specialties", None)
    if specialties_in is not None:
        try:
            specialties_in = normalize_office.validate_specialties(specialties_in)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    try:
        normalize_office.check_specialties_pair(fields.get("specialty"), specialties_in if specialties_sent else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # A new office holds no name, so any name off the standard list is refused (field only);
    # a hidden plan has no answer here yet, so it is refused too.
    normalize_office.refuse_new_unknown_specialties(
        db, user.org_id, {"specialty": fields.get("specialty"), "specialties": specialties_in,
                          "subspecialty": fields.get("subspecialty")}, [])
    normalize_office.refuse_hidden_plans(db, user.org_id, list(body.insurance or {}), [])
    # The one switch, shared with search -- a clinic without specialty links keeps the plain
    # behavior below. Warm the org row first, so the held-side `tags_only`
    # below reuses it (no extra statement).
    clinic_tags.org_row(db, user.org_id)
    release1 = specialty_links.release1_search_applies(db, user.org_id)
    if specialties_sent and specialties_in and "specialty" not in fields and not release1:
        # A clinic without specialty links sending only `specialties`: the first name saves as
        # typed, with no links -- exactly as a plain `specialty` save would.
        fields["specialty"] = specialties_in[0]
    # A Pedi mark of yes or no is refused before anything is written;
    # unknown, every form's default, is dropped without a word. The ages
    # payload is checked here too, before the office exists (a new office has
    # nothing to clear).
    if "pedi" in fields:
        age_filter.check_pedi_new_office(fields["pedi"])
        fields.pop("pedi")
    ages_in = age_filter.check_age_payload(
        db, user.org_id, body.model_dump(include=set(age_filter.AGE_PAYLOAD_KEYS), exclude_unset=True),
        allow_clear=False)
    office = Office(org_id=user.org_id, **fields)
    db.add(office)
    db.flush()
    geo_write.file_created_office(db, user, office, body)  # typed town -> town_id, place, text
    at = touch.now()
    # Normalize-on-save, inside the one switch shared with search -- a known
    # spelling becomes the row's own name, the links follow, and a held
    # clinic keeps the plain behavior exactly.
    if release1:
        norm_in = {}
        if "specialty" in fields:
            norm_in["specialty"] = fields["specialty"]
        if specialties_sent and specialties_in is not None:
            norm_in[normalize_office.SPECIALTIES_KEY] = specialties_in
        if "subspecialty" in fields:
            norm_in["subspecialty"] = fields["subspecialty"]
        if norm_in:
            try:
                norm = normalize_office.normalize_office_fields(db, user.org_id, norm_in)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            if "specialty" in norm.fields:
                office.specialty = norm.fields["specialty"]
            if "subspecialty" in norm.fields:
                office.subspecialty = norm.fields["subspecialty"]
            for key in normalize_office.apply_office_vocabulary(db, user.org_id, office, norm):
                touch.mark_touched(db, office, key, user, None, at=at)
    if not release1 and office.subspecialty and clinic_tags.tags_only(db, user.org_id):
        # A clinic without specialty links but with the switch on re-links the new office's tags from
        # its text (a new office has no previous cell, so nothing is deleted).
        clinic_tags.sync_office_tags(db, user.org_id, office, None)
    touch_keys = _apply_insurance_and_custom(db, office, user.org_id, body.insurance, body.custom)
    # Every key the request wrote is stamped, with the column's default as
    # `previous`: a clinic's own value on a fresh row stays protected if
    # the row is later linked to the shared directory.
    for key in fields:
        touch.mark_touched(db, office, key, user, None, at=at)
    for key in touch_keys:
        touch.mark_touched(db, office, key, user, None, at=at)
    if ages_in is not None:
        age_filter.set_age_ranges(db, office, body.age_ranges, user)
    db.commit()
    db.refresh(office)
    return _serialize_one(db, user, office)


@router.patch("/{office_id}", response_model=OfficeOut)
def update_office(
    office_id: int, body: OfficeUpdateGeo,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Direct edit by a steward. Staff use change requests.

    Unlike a change request, nothing here waits on review -- so this route
    writes its own trace of what happened rather than leaving one for someone
    else to record. A `change_type='direct_edit'` ChangeRequest row is written
    in the same transaction (status 'Applied', submitted_by and processed_by
    both the acting steward, payload holding only the fields that actually
    changed). It never enters the review queue or `/change-requests/mine` --
    there is nothing pending about it -- but it does show up in the office's
    history (see history.py) and the org's changelog, and analytics counts it
    separately from submitted/reviewed requests.
    """
    # A save naming a specialty or subspecialty keys or creates catalog rows through
    # normalize_office, which an Undo deletes and recreates -- so it takes the clinic's list lock (the restore's)
    # first, before any office read or row lock, the order a restore takes them in. Other saves never wait on it.
    if normalize_office.names_catalog_field(body.model_fields_set):
        snapshot_store.lock_clinic_list(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    office = db.query(Office).filter(Office.id == office_id, Office.org_id == user.org_id,
                                     _reserved().shown(user.org_id)).first()
    if office is None:
        raise HTTPException(404, "Office not found")
    # One writer of this office at a time; two edits at once would both
    # rewrite its link rows and meet their keys as a 500.
    lock_rows(db, Office, [office.id])
    _reject_oversized_custom(body.custom)
    phi_guard.check_text("notes", body.notes)
    phi_guard.check_value("custom", body.custom, key_rules=phi_guard.NAME_RULES)
    phi_guard.check_value("insurance", body.insurance, key_rules=phi_guard.NAME_RULES)
    fields = canonicalise_fields(body.model_dump(
        exclude={"insurance", "custom", *age_filter.AGE_PAYLOAD_KEYS}, exclude_unset=True))
    _reject_null_office_fields(fields)
    # Every typed office field under its own rules; a value the office already holds passes.
    phi_guard.check_office_fields(fields, current=office)
    _check_office_markup(db, user.org_id, office, fields, body.custom)
    _office_website_rule(office, fields)
    # A new name only for an office not copied from the shared directory (409 otherwise).
    if "provider_name" in fields:
        office_rename.refuse_matched_rename(db, user.org_id, [office], fields["provider_name"])
    # A changed Pedi mark is refused; one equal to the office's mark (a
    # client resending unchanged fields) is dropped without a word. Both,
    # and the ages payload, are checked before any attribute is set.
    if "pedi" in fields:
        age_filter.check_pedi_edit(office.pedi, fields["pedi"])
        fields.pop("pedi")
    age_fields = body.model_dump(include=set(age_filter.AGE_PAYLOAD_KEYS), exclude_unset=True)
    ages_in = age_filter.check_age_payload(db, user.org_id, age_fields)

    # The list has no Office column (see create_office). Validated here
    # (400 in plain words), normalized inside the switch below.
    specialties_sent = "specialties" in fields
    specialties_in = fields.pop("specialties", None)
    if specialties_in is not None:
        try:
            specialties_in = normalize_office.validate_specialties(specialties_in)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    try:
        normalize_office.check_specialties_pair(
            fields.get("specialty"), specialties_in if specialties_sent else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # A name off the standard list passes only when this office already holds it (field
    # only in the refusal); a hidden plan's status only when this office already has an answer for it.
    normalize_office.refuse_new_unknown_specialties(
        db, user.org_id, {"specialty": fields.get("specialty"), "specialties": specialties_in,
                          "subspecialty": fields.get("subspecialty")}, [office])
    normalize_office.refuse_hidden_plans(db, user.org_id, list(body.insurance or {}), [office.id])
    # The one switch, shared with search. A clinic without specialty links sending only
    # `specialties` saves the first name as typed, with no links -- exactly
    # as a plain `specialty` save would.
    release1 = specialty_links.release1_search_applies(db, user.org_id)
    if specialties_sent and specialties_in and "specialty" not in fields and not release1:
        fields["specialty"] = specialties_in[0]
    norm = None
    specialties_changed = False
    wants_vocab = (
        (specialties_sent and specialties_in is not None)
        or "specialty" in fields or "subspecialty" in fields)
    if wants_vocab and release1:
        norm_in = {}
        if "specialty" in fields:
            norm_in["specialty"] = fields["specialty"]
        if specialties_sent and specialties_in is not None:
            norm_in[normalize_office.SPECIALTIES_KEY] = specialties_in
        if "subspecialty" in fields:
            norm_in["subspecialty"] = fields["subspecialty"]
        try:
            norm = normalize_office.normalize_office_fields(db, user.org_id, norm_in)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        # Tag deletion is scoped to the cell the office held before this
        # write (a tag goes only when its token is gone).
        norm.previous_subspecialty = office.subspecialty
        if "specialty" in norm.fields:
            fields["specialty"] = norm.fields["specialty"]
        if "subspecialty" in norm.fields:
            fields["subspecialty"] = norm.fields["subspecialty"]
        # An unchanged resend writes nothing: the list is compared against
        # the live links (main first), the text columns textually.
        if norm.specialty_ids is not None:
            live_links = specialty_links.links_for(db, user.org_id, office)
            live_ids = [link.specialty_id for link in live_links]
            live_main = next(
                (link.specialty_id for link in live_links if link.is_main), None)
            # The text is part of the comparison: a first name with no id
            # rewrites the text while the link plan matches, so an
            # ids-only check would skip the apply yet still write the text.
            specialties_changed = (
                list(norm.specialty_ids) != live_ids
                or norm.specialty_main_id != live_main
                or getattr(office, "specialty", None) != norm.fields.get("specialty", ""))
        elif "specialty" in norm.fields:
            specialties_changed = getattr(office, "specialty", None) != norm.fields["specialty"]
        subspecialty_changed = (
            "subspecialty" in norm.fields
            and getattr(office, "subspecialty", None) != norm.fields["subspecialty"])
        if not (specialties_changed or subspecialty_changed):
            norm = None

    at = touch.now()
    # The cell from BEFORE the write -- the `fields` loop below overwrites
    # it at `setattr`.
    previous_subspecialty = office.subspecialty
    changed: dict = {}
    for k, v in fields.items():
        before_v = getattr(office, k, None)
        # Written first, then marked: the hook reads the office's new value
        # (for `pedi`, `after_pedi_change` reads the new mark).
        setattr(office, k, v)
        if k in DIRECT_EDIT_FIELDS and before_v != v:
            changed[k] = v
            touch.mark_touched(db, office, k, user, before_v, at=at)
    geo_write.file_edited_office(db, user, office, body, changed)  # typed town files; text unfiles
    if norm is not None:
        # Normalize-on-save -- a joint typed in `specialty` appends its rest, a
        # `specialties` list replaces the set, and the subspecialty cell
        # rebuilds its links and tags.
        for key in normalize_office.apply_office_vocabulary(db, user.org_id, office, norm):
            touch.mark_touched(db, office, key, user, None, at=at)
        if specialties_changed and specialties_sent and specialties_in is not None:
            changed["specialties"] = norm.fields["specialties"]
    if (not release1 and "subspecialty" in fields
            and office.subspecialty != previous_subspecialty
            and clinic_tags.tags_only(db, user.org_id)):
        # The held side of the `release1` branch -- re-link from the new text,
        # scoped by the cell from before the write.
        clinic_tags.sync_office_tags(db, user.org_id, office, previous_subspecialty)

    # The ages: only a set that changes is written; an unchanged
    # resend records nothing. The trace carries the new set in the request
    # payload's own shape, and the clear flag when it was sent.
    if ages_in is not None:
        result = age_filter.set_age_ranges(db, office, body.age_ranges, user, clear_all=ages_in.clear_all)
        if result.changed:
            changed["age_ranges"] = result.payload
            if ages_in.clear_all:
                changed["age_ranges_cleared"] = True

    if body.insurance:
        existing = {row.plan.name: row.status for row in office.insurance_statuses}
        for plan_name, status in body.insurance.items():
            if existing.get(plan_name) != status:
                changed[plan_name] = status

    # Returns the insurance/custom touch keys it actually changed, so a
    # custom edit leaves a trace in `changed`.
    touch_keys = _apply_insurance_and_custom(db, office, user.org_id, body.insurance, body.custom)
    for key in touch_keys:
        touch.mark_touched(db, office, key, user, None, at=at)

    if changed or touch_keys:
        cr = ChangeRequest(
            org_id=user.org_id,
            submitted_by=user.id,
            change_type="direct_edit",
            office_id=office.id,
            # Custom-column values never ride in this payload -- a value here
            # would be a copy of guarded free text; only their keys are traced
            # (below, in the audit event's `fields`).
            payload=changed,
            changes_summary="Edited directly",
            status="Applied",
            processed_by=user.id,
            processed_at=datetime.now(timezone.utc),
        )
        db.add(cr)
        custom_keys = {k for k in touch_keys if k.startswith("custom:")}
        audit.record(db, user, "office.edited", office_id=office.id, fields=sorted(set(changed) | custom_keys))

    db.commit()
    db.refresh(office)
    return _serialize_one(db, user, office)
