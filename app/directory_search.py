"""The search model: the name rule, match tiers, the group/place/person
tree, names and people, and town/region.

Every office filter here -- the specialty, name/person, location and age
clauses alike -- is the one `/offices` itself runs:
`routers.offices._age_search` and `routers.offices.apply_office_filters`,
called through the module (never copied, never imported by value), so
`/offices`, `/offices/groups`, `/directory/search` and
`/directory/layer-matches` read one match set for one `OfficeQuery`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import Session

from . import directory_tags, reserved_read, specialty_aliases, specialty_links, specialty_lists
from .models import (
    ContactLine,
    DirectoryGroup,
    DirectorySource,
    Facility,
    FacilityTag,
    GroupAlias,
    GroupTag,
    LocationMapping,
    Office,
    OfficeAlias,
    OfficeProvider,
    OfficeSpecialty,
    OfficeTag,
    Practice,
    PracticeSpecialty,
    PracticeTag,
    Provider,
    ProviderAffiliation,
    ProviderLicense,
    ProviderSpecialty,
    ProviderTag,
    Specialty,
    Tag,
    Town,
)
from .routers import offices as _offices
from .routers.offices import DEFAULT_SEARCH_FIELD, SEARCHABLE
from .tag_search import LIKE_ESCAPE, like_literal_contains

MAX_SPECIALTY_LENGTH = 200

# Phase-1 and layer caps.
PHASE1_OFFICE_CAP = 5_000
CONTEXT_OFFICES_PER_LAYER = 10
PEOPLE_PER_OFFICE = 5
PEOPLE_PER_PLACE = 100


# ---------------------------------------------------------------------------
# The name rule
# ---------------------------------------------------------------------------

def normalise(name: str) -> str:
    """Lower-cased, trimmed, runs of spaces collapsed -- the name rule."""
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def names_for(specialty: str, *, widen: bool = False, held: Optional[bool] = None) -> set:
    """`specialty` plus every reviewed-list name that stands for it. With
    `widen=True` (only where `specialty_links.release1_search_applies`) also
    -- when the searched name is itself an alias entry's name (a saved joint
    name like "Hematology and Oncology", or a spelling like "OBGYN") -- that
    entry's `stands_for` names and every alias standing for them. An
    organization with `specialty_links` off keeps the narrow set
    (`widen=False`): the narrow names read the frozen
    `specialty_aliases_held.json` (specialty_aliases.load_held()), never the
    regenerated live list. `held` picks the list per organization --
    `load_held()` when true, `load()` when false -- defaulting to `not
    widen`; non-search narrow readers (`left_behind`, `_cited_specialties`)
    pass `held=not specialty_links.release1_search_applies(db, org_id)` so
    an organization with links reads the live list there too. Reads the list in
    Python, so it costs no query."""
    if held is None:
        held = not widen
    if not specialty:
        return set()
    target = normalise(specialty)
    names = {specialty}
    entries = (specialty_aliases.load_held() if held else specialty_aliases.load()).entries
    for entry in entries:
        if target in {normalise(s) for s in entry.stands_for}:
            names.add(entry.name)
    if not widen:
        return names
    for entry in entries:
        if target == normalise(entry.name):
            for stood in entry.stands_for:
                names.add(stood)
                stood_norm = normalise(stood)
                for other in entries:
                    if stood_norm in {normalise(s) for s in other.stands_for}:
                        names.add(other.name)
    return names


def _normalise_name_sql(col):
    """The SQL twin of `normalise`, for comparing a stored name (a tag's or a
    specialty's) against the Python-computed `names_for` set."""
    expr = func.lower(func.coalesce(col, ""))
    for _ in range(5):
        expr = func.replace(expr, "  ", " ")
    return func.trim(expr)


def _escape_like(value: str) -> str:
    """`value`, with the three characters a LIKE pattern treats specially
    escaped with a backslash, matching the ESCAPE '\\' clause used below."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _token_list(col):
    """The normalized, comma-wrapped token list of a subspecialty (or
    similar comma-joined) column: tabs/CR/LF become spaces, runs of spaces
    collapse (5 passes), the one space left on either side of a comma is
    removed, and the whole value is trimmed and wrapped in commas so a LIKE
    probe can find a whole token."""
    expr = func.lower(func.coalesce(col, ""))
    expr = func.replace(expr, "\t", " ")
    expr = func.replace(expr, "\r", " ")
    expr = func.replace(expr, "\n", " ")
    for _ in range(5):
        expr = func.replace(expr, "  ", " ")
    expr = func.replace(expr, " ,", ",")
    expr = func.replace(expr, ", ", ",")
    expr = func.trim(expr)
    return func.concat(",", expr, ",")


def _token_probe(col, name: str):
    """`_token_list(col) LIKE '%,<name>,%' ESCAPE '\\'` for one normalized
    name -- true when `col`'s comma-joined text holds `name` as a whole
    token."""
    pattern = "%," + _escape_like(normalise(name)) + ",%"
    return _token_list(col).like(pattern, escape="\\")


def _untouched(key: str):
    """True when `key` has never been the target of a human edit at this
    tenant -- the key test the age filter also pins, built once here so both
    read it the same way."""
    return Office.touched_fields[key].as_string().is_(None)


# ---------------------------------------------------------------------------
# Match tiers and the office predicates
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SpecialtyPredicates:
    """The three office-level match tiers for one specialty, and their
    combined filter. The filter is `any_match`; the tier is `tier_case`;
    built from the same `names_for(specialty, widen=widen)` set, so the two
    can never drift."""

    main: object
    office_label: object
    listed: object
    person_label: object
    any_match: object
    tier_case: Any  # a SQL CASE expression, or None


def _practice_specialty_match(org_id: str, norm_names: set):
    return exists().where(and_(
        Practice.org_id == org_id,
        Practice.id == Office.practice_id,
        Specialty.org_id == Practice.org_id,
        Specialty.id == Practice.specialty_id,
        _normalise_name_sql(Specialty.name).in_(norm_names),
    ))


def _practice_link_match(org_id: str, norm_names: set):
    """The office's practice offers the specialty through a live
    `practice_specialties` link -- the practice side of tier 0. Every side is
    bound to `org_id`: the link, the practice and the catalog row, so a link
    from another organization can never match. Only OR-ed in when `widen` (an
    organization with `specialty_links` off keeps the seeded-specialty term
    alone)."""
    return exists().where(and_(
        PracticeSpecialty.org_id == org_id,
        PracticeSpecialty.practice_id == Practice.id,
        Practice.org_id == org_id,
        Practice.id == Office.practice_id,
        Specialty.org_id == org_id,
        Specialty.id == PracticeSpecialty.specialty_id,
        PracticeSpecialty.ended_at.is_(None),
        _normalise_name_sql(Specialty.name).in_(norm_names),
    ))


def _office_link_match(org_id: str, norm_names: set):
    """The office offers the specialty through an `office_specialties` link --
    the third term of tier 0. Every side is bound to `org_id`: the link, the
    office and the catalog row, so a link (or a specialty id) from another
    organization can never match."""
    return exists().where(and_(
        OfficeSpecialty.org_id == org_id,
        OfficeSpecialty.office_id == Office.id,
        Office.org_id == org_id,
        Specialty.org_id == org_id,
        Specialty.id == OfficeSpecialty.specialty_id,
        OfficeSpecialty.ended_at.is_(None),
        _normalise_name_sql(Specialty.name).in_(norm_names),
    ))


def _office_label_match(org_id: str, norm_names: set):
    return exists().where(and_(
        OfficeTag.org_id == org_id,
        OfficeTag.office_id == Office.id,
        Tag.org_id == OfficeTag.org_id,
        Tag.id == OfficeTag.tag_id,
        Tag.is_active.is_(True),
        _normalise_name_sql(Tag.name).in_(norm_names),
    ))


def _listed_match(norm_names: set):
    if not norm_names:
        return false_expr()
    return or_(*[_token_probe(Office.subspecialty, n) for n in norm_names])


def _person_label_match(org_id: str, norm_names: set):
    return exists().where(and_(
        OfficeProvider.org_id == org_id,
        OfficeProvider.office_id == Office.id,
        Provider.org_id == org_id,
        Provider.id == OfficeProvider.provider_id,
        ProviderTag.org_id == org_id,
        ProviderTag.provider_id == Provider.id,
        Tag.org_id == org_id,
        Tag.id == ProviderTag.tag_id,
        Tag.is_active.is_(True),
        _normalise_name_sql(Tag.name).in_(norm_names),
    ))


def false_expr():
    from sqlalchemy import false
    return false()


def specialty_predicates(org_id: str, specialty: str, *, widen: bool = False) -> SpecialtyPredicates:
    """The three office match-tier predicates for `specialty`, built from
    `names_for(specialty, widen=widen)`, plus their combined filter and the
    SQL `case` that picks the best tier per row. Search callers
    pass `widen=specialty_links.release1_search_applies(db, org_id)`; the
    label and person readers keep the narrow default."""
    names = names_for(specialty, widen=widen)
    norm_names = {normalise(n) for n in names}
    if not norm_names:
        f = false_expr()
        return SpecialtyPredicates(main=f, office_label=f, listed=f, person_label=f, any_match=f, tier_case=None)

    # Inside the blank-text branch, beside the seeded-specialty term, the
    # practice's live links -- only when `widen`. The office-link term below is
    # untouched.
    blank_terms = [_practice_specialty_match(org_id, norm_names)]
    if widen:
        blank_terms.append(_practice_link_match(org_id, norm_names))
    main = or_(
        and_(Office.specialty.isnot(None), Office.specialty != "",
             _normalise_name_sql(Office.specialty).in_(norm_names)),
        and_(or_(Office.specialty.is_(None), Office.specialty == ""),
             or_(*blank_terms)),
        _office_link_match(org_id, norm_names),
    )
    office_label = _office_label_match(org_id, norm_names)
    listed = _listed_match(norm_names)
    person_label = _person_label_match(org_id, norm_names)
    any_match = or_(main, office_label, listed, person_label)
    from sqlalchemy import case
    tier_case = case(
        (main, 0),
        (or_(office_label, listed), 1),
        (person_label, 2),
        else_=None,
    )
    return SpecialtyPredicates(
        main=main, office_label=office_label, listed=listed, person_label=person_label,
        any_match=any_match, tier_case=tier_case,
    )


# ---------------------------------------------------------------------------
# Names and people
# ---------------------------------------------------------------------------

def _normalise_legal(name: str) -> str:
    """Lower case, "&" read as "and", every character that is not a letter,
    a digit or a space dropped, spaces collapsed -- the legal-name
    comparison."""
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def excluded_alias_ids(db: Session, org_id: str) -> set:
    """Group-alias ids whose text is the group's own legal name once both
    are normalized -- excluded from every name search and from
    `GroupRecord.aliases`, so the legal name is never searched and never
    shown as a former name. Tens of rows, one query."""
    rows = (
        db.query(GroupAlias.id, GroupAlias.alias, DirectoryGroup.legal_name)
        .join(DirectoryGroup, and_(
            DirectoryGroup.org_id == GroupAlias.org_id, DirectoryGroup.id == GroupAlias.group_id))
        .filter(GroupAlias.org_id == org_id)
        .all()
    )
    return {
        alias_id for alias_id, alias, legal_name in rows
        if legal_name and _normalise_legal(alias) == _normalise_legal(legal_name)
    }


def provider_name_predicate(db: Session, org_id: str, term: str):
    """`search_field=provider_name` (substring): the office's own name, its
    group's name, a group alias other than the legal name, or its practice's
    name."""
    excluded = excluded_alias_ids(db, org_id)
    like = like_literal_contains(term)  # plain text, `%` and `_` included
    office_name = Office.provider_name.ilike(like, escape=LIKE_ESCAPE)
    group_name = exists().where(and_(
        DirectoryGroup.org_id == org_id, DirectoryGroup.id == Office.group_id,
        DirectoryGroup.name.ilike(like, escape=LIKE_ESCAPE)))
    alias_clause = [GroupAlias.org_id == org_id, GroupAlias.group_id == Office.group_id,
                    GroupAlias.alias.ilike(like, escape=LIKE_ESCAPE)]
    if excluded:
        alias_clause.append(~GroupAlias.id.in_(excluded))
    alias_match = exists().where(and_(*alias_clause))
    practice_name = exists().where(and_(
        Practice.org_id == org_id, Practice.id == Office.practice_id, Practice.name.ilike(like, escape=LIKE_ESCAPE)))
    # A former or other name of the office itself (`office_aliases`), the
    # organization bound on both sides.
    office_alias = exists().where(and_(
        OfficeAlias.org_id == org_id, OfficeAlias.office_id == Office.id, Office.org_id == org_id,
        OfficeAlias.alias.ilike(like, escape=LIKE_ESCAPE)))
    return or_(office_name, group_name, alias_match, practice_name, office_alias)


def person_predicate(org_id: str, term: str):
    """`search_field=person`: a linked person whose full name contains
    `term`, or, when `term` is exactly 10 digits after trimming, whose NPI
    equals it. An NPI is never matched by a substring."""
    stripped = (term or "").strip()
    conditions = [Provider.full_name.ilike(like_literal_contains(term), escape=LIKE_ESCAPE)]
    if stripped.isdigit() and len(stripped) == 10:
        conditions.append(Provider.npi == stripped)
    return exists().where(and_(
        OfficeProvider.org_id == org_id, OfficeProvider.office_id == Office.id,
        Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id,
        or_(*conditions),
    ))


# ---------------------------------------------------------------------------
# Town and region
# ---------------------------------------------------------------------------

def location_predicate(org_id: str, locations: list):
    """The location clause, replacing the plain region/location text match
    with one that also reads an untouched linked office's town and its
    clinic's region mapping."""
    loc_l = [loc.lower() for loc in locations]
    old_rule = or_(func.lower(Office.region).in_(loc_l), func.lower(Office.location).in_(loc_l))

    untouched_location = _untouched("location")
    town_rule = and_(
        Office.facility_id.isnot(None), untouched_location, Office.town_id.isnot(None),
        exists().where(and_(
            Town.org_id == org_id, Town.id == Office.town_id, func.lower(Town.name).in_(loc_l))),
    )

    region_blank = or_(Office.region.is_(None), Office.region == "")
    mapped_from_town = exists().where(and_(
        Town.org_id == org_id, Town.id == Office.town_id,
        exists().where(and_(
            LocationMapping.org_id == org_id,
            func.lower(LocationMapping.town) == func.lower(Town.name),
            func.lower(LocationMapping.region).in_(loc_l),
        )),
    ))
    mapped_from_text = exists().where(and_(
        LocationMapping.org_id == org_id,
        func.lower(LocationMapping.town) == func.lower(Office.location),
        func.lower(LocationMapping.region).in_(loc_l),
    ))
    region_rule = and_(
        Office.facility_id.isnot(None), region_blank,
        or_(and_(untouched_location, mapped_from_town), and_(~untouched_location, mapped_from_text)),
    )
    return or_(old_rule, town_rule, region_rule)


@dataclass(frozen=True)
class DerivedValues:
    specialty: str = ""
    town: str = ""
    region: str = ""


def derived_values_for(db: Session, org_id: str, offices: list) -> dict:
    """{office_id: DerivedValues | None} -- null for an office with no place
    link (display only). One query for the practice specialties, one for the
    towns and location mappings this page's offices might need."""
    linked = [o for o in offices if o.facility_id is not None]
    if not linked:
        return {o.id: None for o in offices}

    practice_ids = {o.practice_id for o in linked if o.practice_id is not None}
    practice_specialty = {}
    if practice_ids:
        rows = (
            db.query(Practice.id, Specialty.name)
            .outerjoin(Specialty, and_(Specialty.org_id == Practice.org_id, Specialty.id == Practice.specialty_id))
            .filter(Practice.org_id == org_id, Practice.id.in_(practice_ids))
            .all()
        )
        practice_specialty = {pid: name or "" for pid, name in rows}

    town_ids = {o.town_id for o in linked if o.town_id is not None}
    towns_by_id = {}
    if town_ids:
        towns_by_id = {
            t.id: t for t in db.query(Town).filter(Town.org_id == org_id, Town.id.in_(town_ids)).all()
        }
    mappings = {
        m.town.lower(): m.region
        for m in db.query(LocationMapping).filter(LocationMapping.org_id == org_id).all()
    }
    # An office known by another name of its town shows that place's card
    # ("Jamaica Plain (Boston)"); the region still reads the town.
    from .geo_filter import place_cards
    cards = place_cards(db, [o.place_alias_id for o in linked])

    out: dict = {}
    for o in offices:
        if o.facility_id is None:
            out[o.id] = None
            continue
        touched_location = bool((o.touched_fields or {}).get("location"))
        if not touched_location:
            town_name = towns_by_id[o.town_id].name if o.town_id in towns_by_id else ""
        else:
            town_name = o.location or ""
        region = o.region or ""
        if not region:
            region = mappings.get(town_name.lower(), "")
        specialty = o.specialty or practice_specialty.get(o.practice_id, "")
        town_name = cards.get(o.place_alias_id) or town_name
        out[o.id] = DerivedValues(specialty=specialty, town=town_name, region=region)
    return out


# ---------------------------------------------------------------------------
# SpecialtyMatch per office
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SpecialtyMatchValue:
    tier: int
    reason: str
    label: str
    people: tuple = ()
    people_count: int = 0


def office_extras_for(db: Session, org_id: str, specialty: str, office_ids: list) -> dict:
    """{office_id: {"specialty_match": SpecialtyMatchValue | None,
    "derived": DerivedValues | None, "specialties": [{name, main}] | None}}
    for a page of offices, filled after the page query. `specialties` is
    filled only for an organization with `specialty_links` on; the others'
    entries carry None there."""
    office_ids = list(office_ids)
    if not office_ids:
        return {}
    offices = db.query(Office).filter(Office.org_id == org_id, Office.id.in_(office_ids)).all()
    derived = derived_values_for(db, org_id, offices)
    widen = specialty_links.release1_search_applies(db, org_id)
    # With a specialty the label passes below already read the page's office
    # links, practice mains and practice links, so the lists assemble from
    # those rows with no duplicate query; without one `office_lists` reads them
    # (one query per kind).
    spec_lists = specialty_lists.office_lists(db, org_id, offices) if widen and not specialty else None

    matches: dict = {o.id: None for o in offices}
    if specialty:
        names = names_for(specialty, widen=widen)
        norm_names = {normalise(n) for n in names}
        offices_by_id = {o.id: o for o in offices}

        practice_ids = {o.practice_id for o in offices if o.practice_id is not None}
        practice_specialty_name = {}
        if practice_ids:
            rows = (
                db.query(Practice.id, Specialty.name)
                .outerjoin(Specialty, and_(Specialty.org_id == Practice.org_id, Specialty.id == Practice.specialty_id))
                .filter(Practice.org_id == org_id, Practice.id.in_(practice_ids))
                .all()
            )
            practice_specialty_name = {pid: name or "" for pid, name in rows}

        # Each page practice's live links (main first), for the blank-text extras
        # branch below and for the per-office lists -- one query, widen only,
        # shared by both instead of one query each.
        practice_page_links: dict = {}
        practice_link_labels: dict = {}
        if widen and practice_ids:
            for pid, linked_name, is_main in (
                db.query(PracticeSpecialty.practice_id, Specialty.name, PracticeSpecialty.is_main)
                .join(Specialty, and_(Specialty.org_id == PracticeSpecialty.org_id,
                                      Specialty.id == PracticeSpecialty.specialty_id))
                .filter(PracticeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                        PracticeSpecialty.ended_at.is_(None),
                        PracticeSpecialty.practice_id.in_(practice_ids))
                .order_by(PracticeSpecialty.practice_id, PracticeSpecialty.is_main.desc(),
                          PracticeSpecialty.position, Specialty.name)
                .all()
            ):
                practice_page_links.setdefault(pid, []).append({"name": linked_name, "main": bool(is_main)})
                if normalise(linked_name) in norm_names:
                    practice_link_labels.setdefault(pid, linked_name)

        office_label_rows = (
            db.query(OfficeTag.office_id, Tag.name)
            .join(Tag, and_(Tag.org_id == OfficeTag.org_id, Tag.id == OfficeTag.tag_id))
            .filter(OfficeTag.org_id == org_id, OfficeTag.office_id.in_(office_ids), Tag.is_active.is_(True))
            .all()
        )
        office_labels: dict = {}
        for oid, tag_name in office_label_rows:
            if normalise(tag_name) in norm_names:
                office_labels.setdefault(oid, tag_name)

        # The office's specialty links, read before the per-office loop's early
        # `continue`s, so an office found only through a link reports tier 0
        # (reason "main", the linked name as the label), the same tier
        # `specialty_predicates` gave it. Main link first, then by position.
        link_rows = (
            db.query(OfficeSpecialty.office_id, Specialty.name, OfficeSpecialty.is_main)
            .join(Specialty, and_(Specialty.org_id == OfficeSpecialty.org_id,
                                  Specialty.id == OfficeSpecialty.specialty_id))
            .filter(OfficeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    OfficeSpecialty.ended_at.is_(None),
                    OfficeSpecialty.office_id.in_(office_ids))
            .order_by(OfficeSpecialty.office_id, OfficeSpecialty.is_main.desc(), OfficeSpecialty.position,
                      Specialty.name)
            .all()
        )
        link_labels: dict = {}
        office_page_links: dict = {}
        for oid, linked_name, is_main in link_rows:
            office_page_links.setdefault(oid, []).append({"name": linked_name, "main": bool(is_main)})
            if normalise(linked_name) in norm_names:
                link_labels.setdefault(oid, linked_name)

        person_rows = (
            db.query(OfficeProvider.office_id, Tag.name, Provider.full_name, Provider.id)
            .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
            .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
            .join(Tag, and_(Tag.org_id == org_id, Tag.id == ProviderTag.tag_id))
            .filter(OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(office_ids), Tag.is_active.is_(True))
            .all()
        )
        person_labels: dict = {}
        for oid, tag_name, full_name, provider_id in person_rows:
            if normalise(tag_name) in norm_names:
                bucket = person_labels.setdefault(oid, {"names": {}, "label": tag_name})
                bucket["names"][provider_id] = full_name

        for oid in office_ids:
            office = offices_by_id.get(oid)
            if office is None:
                continue
            own_text = office.specialty or ""
            if own_text and normalise(own_text) in norm_names:
                matches[oid] = SpecialtyMatchValue(tier=0, reason="main", label=own_text)
                continue
            if not own_text:
                practice_name = practice_specialty_name.get(office.practice_id, "")
                if practice_name and normalise(practice_name) in norm_names:
                    matches[oid] = SpecialtyMatchValue(tier=0, reason="main", label=practice_name)
                    continue
                # The practice main name first (above); else the first practice link name
                # in the searched set (main first) -- tier 0, reason "main".
                if widen:
                    link_name = practice_link_labels.get(office.practice_id)
                    if link_name:
                        matches[oid] = SpecialtyMatchValue(tier=0, reason="main", label=link_name)
                        continue
            if oid in link_labels:
                matches[oid] = SpecialtyMatchValue(tier=0, reason="main", label=link_labels[oid])
                continue
            if oid in office_labels:
                matches[oid] = SpecialtyMatchValue(tier=1, reason="office_label", label=office_labels[oid])
                continue
            token = _matched_token(office.subspecialty, norm_names)
            if token is not None:
                matches[oid] = SpecialtyMatchValue(tier=1, reason="listed", label=token)
                continue
            if oid in person_labels:
                bucket = person_labels[oid]
                names = sorted(bucket["names"].values())
                matches[oid] = SpecialtyMatchValue(
                    tier=2, reason="person_label", label=bucket["label"],
                    people=tuple(names[:3]), people_count=len(bucket["names"]),
                )

    if widen and specialty:
        # Assembled from the label rows above (office links, practice mains,
        # practice links) -- the `office_lists` rule with no duplicate query.
        practice_mains = {pid: name for pid, name in practice_specialty_name.items() if name}
        spec_lists = specialty_lists.assemble_office_lists(
            offices, office_page_links,
            specialty_lists.assemble_practice_lists(practice_ids, practice_page_links, practice_mains))
    return {oid: {"specialty_match": matches.get(oid), "derived": derived.get(oid),
                   "specialties": (spec_lists or {}).get(oid)} for oid in office_ids}


def _matched_token(raw: str, norm_names: set) -> Optional[str]:
    """The clinic's own written token whose normalized form stands for the
    searched specialty, or None. Mirrors `routers/specialties.py`'s
    `_tokens` (comma split, trimmed, non-empty)."""
    for token in (raw or "").split(","):
        token = token.strip()
        if token and normalise(token) in norm_names:
            return token
    return None


def group_practice_names_for(db: Session, org_id: str, offices: list) -> dict:
    """{office_id: {"group_name": str | None, "practice_name": str | None}}
    for a page of `offices`: the name of each office's group and practice in
    this organization, null for an office with none (an independent office has
    no group). One query per kind for the whole page, never one per row."""
    group_ids = {o.group_id for o in offices if o.group_id is not None}
    practice_ids = {o.practice_id for o in offices if o.practice_id is not None}
    group_names = {}
    if group_ids:
        group_names = dict(db.query(DirectoryGroup.id, DirectoryGroup.name).filter(
            DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(group_ids)).all())
    practice_names = {}
    if practice_ids:
        practice_names = dict(db.query(Practice.id, Practice.name).filter(
            Practice.org_id == org_id, Practice.id.in_(practice_ids)).all())
    return {
        o.id: {"group_name": group_names.get(o.group_id), "practice_name": practice_names.get(o.practice_id)}
        for o in offices
    }


# ---------------------------------------------------------------------------
# Layer matches
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LayerMatchRow:
    layer: str  # place | practice | group
    id: int
    name: str
    kind: str
    group_id: Optional[int]
    label: str


def layer_matches(db: Session, org_id: str, specialty: str) -> list:
    """Places, practices and organizations carrying their own active label
    that stands for `specialty`. `[]` with no specialty."""
    if not specialty:
        return []
    norm_names = {
        normalise(n)
        for n in names_for(specialty, widen=specialty_links.release1_search_applies(db, org_id))
    }
    if not norm_names:
        return []

    out: list = []

    place_rows = (
        db.query(Facility.id, Facility.name, Facility.kind, Facility.group_id, Tag.name)
        .join(FacilityTag, and_(FacilityTag.org_id == Facility.org_id, FacilityTag.facility_id == Facility.id))
        .join(Tag, and_(Tag.org_id == FacilityTag.org_id, Tag.id == FacilityTag.tag_id))
        .filter(Facility.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    seen_places = set()
    for fid, name, kind, group_id, tag_name in place_rows:
        if fid in seen_places or normalise(tag_name) not in norm_names:
            continue
        seen_places.add(fid)
        out.append(LayerMatchRow("place", fid, name, kind, group_id, tag_name))

    practice_rows = (
        db.query(Practice.id, Practice.name, Practice.group_id, Tag.name)
        .join(PracticeTag, and_(PracticeTag.org_id == Practice.org_id, PracticeTag.practice_id == Practice.id))
        .join(Tag, and_(Tag.org_id == PracticeTag.org_id, Tag.id == PracticeTag.tag_id))
        .filter(Practice.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    seen_practices = set()
    for pid, name, group_id, tag_name in practice_rows:
        if pid in seen_practices or normalise(tag_name) not in norm_names:
            continue
        seen_practices.add(pid)
        out.append(LayerMatchRow("practice", pid, name, "", group_id, tag_name))

    group_rows = (
        db.query(DirectoryGroup.id, DirectoryGroup.name, DirectoryGroup.kind, Tag.name)
        .join(GroupTag, and_(GroupTag.org_id == DirectoryGroup.org_id, GroupTag.group_id == DirectoryGroup.id))
        .join(Tag, and_(Tag.org_id == GroupTag.org_id, Tag.id == GroupTag.tag_id))
        .filter(DirectoryGroup.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    seen_groups = set()
    for gid, name, kind, tag_name in group_rows:
        if gid in seen_groups or normalise(tag_name) not in norm_names:
            continue
        seen_groups.add(gid)
        out.append(LayerMatchRow("group", gid, name, kind, None, tag_name))

    return out


REASON_BY_LAYER = {"place": "place_label", "practice": "practice_label", "group": "group_label"}


# ---------------------------------------------------------------------------
# The composed office filter, applied through `routers.offices` without
# copying it
# ---------------------------------------------------------------------------

class TooManyOfficesError(Exception):
    """Phase 1 matched more than PHASE1_OFFICE_CAP offices."""


def apply_directory_filters(db: Session, q, org_id: str, f):
    """`f` (an `OfficeQuery`) applied to `q` by the SAME functions `/offices`
    and `/offices/groups` run: `routers.offices._age_search` parses the age
    parameters -- the old `pedi_only`/`adult_only` flags mapped to the Child
    and Adult chips, `show_unknown` kept -- and refuses bad input with its
    fixed texts (a 400 raised from here reaches the caller unchanged); then
    `routers.offices.apply_office_filters` applies every clause, specialty
    matching, name/person and location rules included, with the age tier
    filter. Looked up through the module at call time, so there is one
    definition and no copy."""
    _aq, tier = _offices._age_search(db, org_id, f)
    return _offices.apply_office_filters(q, org_id, f, tier)


def _matched_offices(db: Session, org_id: str, f) -> list:
    """Phase 1's matched offices: id, group/facility/practice ids, name, and
    the match tier when a specialty is given. Raises TooManyOfficesError above
    PHASE1_OFFICE_CAP."""
    q = db.query(Office.id, Office.group_id, Office.facility_id, Office.practice_id, Office.provider_name)
    q = q.filter(Office.org_id == org_id)
    q = apply_directory_filters(db, q, org_id, f)
    if f.specialty:
        preds = specialty_predicates(
            org_id, f.specialty, widen=specialty_links.release1_search_applies(db, org_id))
        q = q.filter(preds.any_match)
        if preds.tier_case is not None:
            q = q.add_columns(preds.tier_case.label("tier"))

    if q.order_by(None).count() > PHASE1_OFFICE_CAP:
        raise TooManyOfficesError()

    out = []
    for row in q.all():
        if f.specialty:
            oid, gid, fid, pid, pname, tier = row
        else:
            oid, gid, fid, pid, pname = row
            tier = None
        out.append({"id": oid, "group_id": gid, "facility_id": fid, "practice_id": pid,
                     "provider_name": pname, "tier": tier})
    return out


def _practice_names(db: Session, org_id: str, practice_ids) -> dict:
    practice_ids = [p for p in practice_ids if p is not None]
    if not practice_ids:
        return {}
    return {
        p.id: p.name
        for p in db.query(Practice).filter(Practice.org_id == org_id, Practice.id.in_(practice_ids)).all()
    }


def _people_for_offices(db: Session, org_id: str, office_ids, specialty: str, limit: int = PEOPLE_PER_OFFICE) -> dict:
    """{office_id: ([PersonRef-shaped dict, ...] capped, total_count)}.

    For an organization with `specialty_links` on, each entry also carries
    the stored `npi` ("" when none) and `specialties` ([{name, main}]); the
    others' entries carry neither key."""
    office_ids = list(office_ids)
    if not office_ids:
        return {}
    widen = specialty_links.release1_search_applies(db, org_id)
    norm_names = (
        {normalise(n) for n in names_for(specialty, widen=widen)}
        if specialty else set()
    )

    rows = (
        db.query(OfficeProvider.office_id, Provider.id, Provider.full_name, Provider.credentials,
                 Provider.specialty_id, Provider.last_name, Provider.first_name, Provider.npi)
        .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
        .filter(OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(office_ids))
        .all()
    )
    carries = set()
    if norm_names:
        carry_rows = (
            db.query(OfficeProvider.office_id, Provider.id, Tag.name)
            .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
            .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
            .join(Tag, and_(Tag.org_id == org_id, Tag.id == ProviderTag.tag_id))
            .filter(OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(office_ids), Tag.is_active.is_(True))
            .all()
        )
        for oid, pid, tag_name in carry_rows:
            if normalise(tag_name) in norm_names:
                carries.add((oid, pid))

    specialty_ids = {r[4] for r in rows if r[4] is not None}
    specialty_names = {}
    if specialty_ids:
        specialty_names = {
            s.id: s.name
            for s in db.query(Specialty).filter(Specialty.org_id == org_id, Specialty.id.in_(specialty_ids)).all()
        }

    # The page providers' live links, one query, assembled with the main names
    # the reader above already holds -- the `provider_lists` rule with no
    # duplicate query.
    provider_lists_by_id: dict = {}
    if widen and rows:
        provider_page_links: dict = {}
        for pid, linked_name, is_main in (
            db.query(ProviderSpecialty.provider_id, Specialty.name, ProviderSpecialty.is_main)
            .join(Specialty, and_(Specialty.org_id == ProviderSpecialty.org_id,
                                  Specialty.id == ProviderSpecialty.specialty_id))
            .filter(ProviderSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    ProviderSpecialty.ended_at.is_(None),
                    ProviderSpecialty.provider_id.in_([r[1] for r in rows]))
            .order_by(ProviderSpecialty.provider_id, ProviderSpecialty.is_main.desc(),
                      ProviderSpecialty.position, Specialty.name)
            .all()
        ):
            provider_page_links.setdefault(pid, []).append({"name": linked_name, "main": bool(is_main)})
        provider_mains = {
            pid: specialty_names[sid] for (_, pid, _, _, sid, _, _, _) in rows
            if sid is not None and sid in specialty_names
        }
        provider_lists_by_id = specialty_lists.assemble_provider_lists(
            [r[1] for r in rows], provider_page_links, provider_mains)

    by_office: dict = {}
    for oid, pid, full_name, credentials, specialty_id, last_name, first_name, npi in rows:
        display = f"{full_name}, {credentials}" if credentials else full_name
        entry = {
            "id": pid, "display": display, "credentials": credentials or "",
            "specialty": specialty_names.get(specialty_id, ""), "carries_match": (oid, pid) in carries,
            "_sort": ((last_name or "").lower(), (first_name or "").lower()),
        }
        if widen:
            entry["npi"] = npi or ""
            entry["specialties"] = provider_lists_by_id.get(pid, [])
        by_office.setdefault(oid, []).append(entry)

    out = {}
    for oid, people in by_office.items():
        people.sort(key=lambda p: (0 if p["carries_match"] else 1, p["_sort"]))
        for p in people:
            p.pop("_sort", None)
        out[oid] = (people[:limit], len(people))
    return out


def _place_name(facility) -> str:
    """A place's display name: the building name, otherwise the street
    address."""
    return facility.name or facility.address_line


def _towns(db: Session, org_id: str, town_ids) -> dict:
    """{town id: name} for a facility's town line. A facility has no other
    name of its town; an office that has one shows its card instead
    (`derived_values_for`, `office_directory`)."""
    town_ids = [t for t in town_ids if t is not None]
    if not town_ids:
        return {}
    return {t.id: t.name for t in db.query(Town).filter(Town.org_id == org_id, Town.id.in_(town_ids)).all()}


def _office_node(o: Office, extra: dict, people, practice_name: str, context: bool,
                 matched_alias: Optional[str] = None) -> dict:
    people_list, people_count = people if people else ([], 0)
    match = (extra or {}).get("specialty_match")
    derived = (extra or {}).get("derived")
    match_out = None
    if match:
        match_out = {"tier": match.tier, "reason": match.reason, "label": match.label,
                     "people": list(match.people), "people_count": match.people_count}
    touched = o.touched_fields or {}
    own_address = bool(touched.get("location") or touched.get("address_line"))
    node = {
        "id": o.id, "name": o.provider_name,
        "practice": {"id": o.practice_id, "name": practice_name} if o.practice_id else None,
        "specialty": (derived.specialty if derived else None) or o.specialty or "",
        "phone": o.phone or "", "fax": o.fax or "", "website": o.website or "",
        "new_patients": o.new_patients, "is_closed": o.is_closed, "verified_at": o.verified_at,
        "match": match_out, "context": context,
        "location": o.location or "", "address_line": o.address_line or "", "own_address": own_address,
        "people": [_person_ref(p) for p in people_list],
        "people_count": people_count,
        # `office_extras_for` fills this per office for an organization with
        # `specialty_links` on; None (left out of the JSON by OfficeNode's wrap
        # serializer) otherwise.
        "specialties": (extra or {}).get("specialties"),
    }
    # Present only when a name search matched the office through one of its
    # aliases -- an office with none answers without the key (OfficeNode
    # leaves it out when it is null).
    if matched_alias is not None:
        node["matched_alias"] = matched_alias
    return node


def _context_offices_for_layer(db: Session, org_id: str, f, column, layer_id: int, exclude_ids: set, limit: int = CONTEXT_OFFICES_PER_LAYER):
    """A layer node's context offices: the same OfficeQuery, specialty
    blanked, limited to this layer, minus the matched set."""
    blanked = _BlankSpecialty(f)
    q = db.query(Office).filter(Office.org_id == org_id, column == layer_id)
    q = apply_directory_filters(db, q, org_id, blanked)
    if exclude_ids:
        q = q.filter(~Office.id.in_(exclude_ids))
    total = q.order_by(None).count()
    rows = q.order_by(Office.provider_name).limit(limit).all()
    return rows, total


_BLANKED_ATTRS = (
    "name", "search_field", "name_exact", "insurances", "subspecialties", "locations",
    "adult_only", "pedi_only", "spanish", "new_patients", "show_unknown", "include_closed",
    "age_from_months", "age_under_months",
    # The typed tag picks ride the same query; a context office keeps that
    # filter too (`tags` is read by getattr, so a query without it still
    # blanks cleanly).
    "tags",
)


class _BlankSpecialty:
    """A read-only OfficeQuery-shaped view with `specialty` cleared, for a
    layer node's context-office query (the same OfficeQuery with specialty
    blanked). The age parameters are carried too, so a context office passes
    the same age filter."""

    def __init__(self, f):
        for attr in _BLANKED_ATTRS:
            setattr(self, attr, getattr(f, attr, None))
        self.specialty = ""


def _passing_by_layer(db: Session, org_id: str, f, layer_rows: list) -> dict:
    """{(layer, id): {office ids}} -- for every layer in `layer_rows`, its
    offices passing every other filter (the OfficeQuery with specialty
    blanked, age included). One query for all the layers. A layer missing
    here has no such office, and is dropped: a layer result with no office
    passing the other filters is dropped."""
    ids = {"place": set(), "practice": set(), "group": set()}
    for lr in layer_rows:
        ids[lr.layer].add(lr.id)
    clauses = []
    if ids["place"]:
        clauses.append(Office.facility_id.in_(ids["place"]))
    if ids["practice"]:
        clauses.append(Office.practice_id.in_(ids["practice"]))
    if ids["group"]:
        clauses.append(Office.group_id.in_(ids["group"]))
    if not clauses:
        return {}
    q = db.query(Office.id, Office.facility_id, Office.practice_id, Office.group_id).filter(
        Office.org_id == org_id, or_(*clauses))
    q = apply_directory_filters(db, q, org_id, _BlankSpecialty(f))
    out: dict = {}
    for oid, fid, pid, gid in q.all():
        for layer, layer_id in (("place", fid), ("practice", pid), ("group", gid)):
            if layer_id is not None and layer_id in ids[layer]:
                out.setdefault((layer, layer_id), set()).add(oid)
    return out


def _live_layer_rows(db: Session, org_id: str, f, layer_rows: list):
    """(the layer rows with at least one office passing the other filters,
    their `_passing_by_layer` map)."""
    passing = _passing_by_layer(db, org_id, f, layer_rows)
    return [lr for lr in layer_rows if passing.get((lr.layer, lr.id))], passing


def build_search_tree(db: Session, org_id: str, f, limit: int, offset: int):
    """`GET /directory/search`'s tree: (entries, total_entries,
    total_site_count). Raises TooManyOfficesError above the phase-1 cap."""
    matched = _matched_offices(db, org_id, f)
    total_site_count = len(matched)
    matched_ids = {m["id"] for m in matched}

    groups: dict = {}
    standalone: list = []
    for m in matched:
        if m["group_id"] is not None:
            g = groups.setdefault(m["group_id"], {"tier": None, "office_ids": set()})
            g["office_ids"].add(m["id"])
            if m["tier"] is not None:
                g["tier"] = m["tier"] if g["tier"] is None else min(g["tier"], m["tier"])
        else:
            standalone.append(m)

    layer_rows_by_group: dict = {}
    passing: dict = {}
    if f.specialty:
        live_rows, passing = _live_layer_rows(db, org_id, f, layer_matches(db, org_id, f.specialty))
        for lr in live_rows:
            gid = lr.id if lr.layer == "group" else lr.group_id
            if gid is None:
                continue
            g = groups.setdefault(gid, {"tier": None, "office_ids": set()})
            g["tier"] = 3 if g["tier"] is None else min(g["tier"], 3)
            layer_rows_by_group.setdefault(gid, []).append(lr)

    group_ids = list(groups.keys())
    group_names = {}
    if group_ids:
        for gid, name in db.query(DirectoryGroup.id, DirectoryGroup.name).filter(
            DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(group_ids)
        ).all():
            group_names[gid] = name

    entry_keys = []
    for gid in group_ids:
        tier = groups[gid]["tier"] if groups[gid]["tier"] is not None else 3
        entry_keys.append((tier, (group_names.get(gid, "") or "").lower(), "group", gid))
    for m in standalone:
        tier = m["tier"] if m["tier"] is not None else 0
        entry_keys.append((tier, (m["provider_name"] or "").lower(), "office", m["id"]))
    entry_keys.sort(key=lambda k: (k[0], k[1], k[2], k[3]))

    total_entries = len(entry_keys)
    page_keys = entry_keys[offset: offset + limit]

    entries = _hydrate_page(db, org_id, f, page_keys, groups, standalone, layer_rows_by_group,
                            matched_ids, passing)
    return entries, total_entries, total_site_count


def matched_aliases_for(db: Session, org_id: str, group_ids, f) -> dict:
    """{group_id: alias} -- for each group on a page, the group alias a
    `provider_name` substring search matched through, for "Formerly <alias>":
    the first alias, in alias order, whose text holds the term, when the
    group's own name does not. The same `ilike` and the same legal-name
    exclusion as `provider_name_predicate`, so an alias shown here is one the
    search could match, and the legal name is never one of them. Empty for any
    other search. At most three queries for the whole page, however many
    groups it holds."""
    group_ids = [gid for gid in group_ids if gid is not None]
    if not group_ids or not f.name or f.name_exact:
        return {}
    searched = f.search_field if (f.search_field in SEARCHABLE or f.search_field == "person") else DEFAULT_SEARCH_FIELD
    if searched != "provider_name":
        return {}
    like = like_literal_contains(f.name)  # plain text
    name_hits = {
        gid for (gid,) in db.query(DirectoryGroup.id).filter(
            DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(group_ids),
            DirectoryGroup.name.ilike(like, escape=LIKE_ESCAPE),
        ).all()
    }
    remaining = [gid for gid in group_ids if gid not in name_hits]
    if not remaining:
        return {}
    q = db.query(GroupAlias.group_id, GroupAlias.alias).filter(
        GroupAlias.org_id == org_id, GroupAlias.group_id.in_(remaining),
        GroupAlias.alias.ilike(like, escape=LIKE_ESCAPE))
    excluded = excluded_alias_ids(db, org_id)
    if excluded:
        q = q.filter(~GroupAlias.id.in_(excluded))
    out: dict = {}
    for gid, alias in q.order_by(GroupAlias.group_id, GroupAlias.alias, GroupAlias.id).all():
        out.setdefault(gid, alias)
    return out


def office_matched_aliases_for(db: Session, org_id: str, office_ids, f) -> dict:
    """{office_id: alias} -- the office twin of
    `matched_aliases_for`: for each office on a page, the first office alias
    (in alias order) whose text holds a `provider_name` substring term, when
    the office's own name does not. The same `ilike` as
    `provider_name_predicate`'s alias clause, so an alias shown is one the
    search could match. Empty for any other search, and one query for the
    whole page."""
    office_ids = [oid for oid in office_ids if oid is not None]
    if not office_ids or not f.name or f.name_exact:
        return {}
    searched = f.search_field if (f.search_field in SEARCHABLE or f.search_field == "person") else DEFAULT_SEARCH_FIELD
    if searched != "provider_name":
        return {}
    like = like_literal_contains(f.name)  # plain text
    rows = (
        db.query(OfficeAlias.office_id, OfficeAlias.alias)
        .join(Office, and_(Office.org_id == OfficeAlias.org_id, Office.id == OfficeAlias.office_id))
        .filter(OfficeAlias.org_id == org_id, Office.org_id == org_id, OfficeAlias.office_id.in_(office_ids),
                OfficeAlias.alias.ilike(like, escape=LIKE_ESCAPE),
                ~Office.provider_name.ilike(like, escape=LIKE_ESCAPE))
        .order_by(OfficeAlias.office_id, OfficeAlias.alias, OfficeAlias.id)
        .all()
    )
    out: dict = {}
    for oid, alias in rows:
        out.setdefault(oid, alias)
    return out


def _node_order(node: dict):
    """Offices inside an entry: by (tier, context last, then name)."""
    tier = node["match"]["tier"] if node["match"] else 9
    return (tier, 1 if node["context"] else 0, (node["name"] or "").lower(), node["id"])


def _context_offices_for_places(db: Session, org_id: str, f, place_ids: set, exclude_ids: set,
                                limit: int = CONTEXT_OFFICES_PER_LAYER) -> dict:
    """{facility_id: ([office id, ...] first `limit` by name, total)} -- the
    context offices of every place-layer node on a page in ONE query: the
    same OfficeQuery with specialty blanked (age included), limited to those
    places, minus the matched set. Per place, the same rows
    `_context_offices_for_layer` answers for one place (ordered by name,
    then id)."""
    if not place_ids:
        return {}
    q = db.query(Office.id, Office.facility_id).filter(
        Office.org_id == org_id, Office.facility_id.in_(place_ids))
    q = apply_directory_filters(db, q, org_id, _BlankSpecialty(f))
    out: dict = {fid: ([], 0) for fid in place_ids}
    for oid, fid in q.order_by(Office.provider_name, Office.id).all():
        if oid in exclude_ids:
            continue
        ids, total = out[fid]
        if len(ids) < limit:
            ids.append(oid)
        out[fid] = (ids, total + 1)
    return out


def _hydrate_page(db: Session, org_id: str, f, page_keys: list, groups: dict, standalone: list,
                  layer_rows_by_group: dict, matched_ids: set, passing: dict) -> list:
    """The entries of one page, built with a fixed number of
    queries however many entries the page holds: every group, office,
    context office, place, town, person, practice name, match and alias the
    page needs is read once for the whole page, keyed by id, and scoped to
    `org_id` (the per-entry builder ran about twelve queries an entry). The
    JSON and its order are the per-entry builder's, entry for entry
    (tests/test_directory_search_batched.py)."""
    standalone_by_id = {m["id"]: m for m in standalone}
    page_group_ids = [eid for _, _, kind, eid in page_keys if kind == "group"]
    page_office_entry_ids = [eid for _, _, kind, eid in page_keys if kind == "office"]

    group_rows = {}
    if page_group_ids:
        group_rows = {
            g.id: g for g in db.query(DirectoryGroup).filter(
                DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(page_group_ids)).all()
        }

    matched_page_ids = set(page_office_entry_ids)
    for gid in page_group_ids:
        matched_page_ids |= groups[gid]["office_ids"]

    # The place-layer nodes on this page, and their context offices.
    place_layer_ids = {
        lr.id for gid in page_group_ids for lr in layer_rows_by_group.get(gid, []) if lr.layer == "place"
    }
    context = _context_offices_for_places(db, org_id, f, place_layer_ids, matched_ids)
    context_ids = {oid for ids, _total in context.values() for oid in ids}

    all_ids = matched_page_ids | context_ids
    offices_by_id = {}
    if all_ids:
        offices_by_id = {
            o.id: o for o in db.query(Office).filter(Office.org_id == org_id, Office.id.in_(all_ids))
            .order_by(Office.id).all()
        }
    ids_list = sorted(all_ids)
    extras = office_extras_for(db, org_id, f.specialty, ids_list) if ids_list else {}
    people_by_office = _people_for_offices(db, org_id, ids_list, f.specialty)
    practice_names = _practice_names(db, org_id, {o.practice_id for o in offices_by_id.values()})

    # Every place a page group shows: its matched offices' places and its
    # place-layer nodes.
    facility_ids_all = {o.facility_id for oid in matched_page_ids - set(page_office_entry_ids)
                        for o in [offices_by_id.get(oid)] if o is not None and o.facility_id is not None}
    facility_ids_all |= place_layer_ids
    facilities = {}
    if facility_ids_all:
        facilities = {
            fac.id: fac for fac in db.query(Facility).filter(
                Facility.org_id == org_id, Facility.id.in_(facility_ids_all)).all()
        }
    towns = _towns(db, org_id, [fac.town_id for fac in facilities.values()])
    aliases = matched_aliases_for(db, org_id, list(group_rows.keys()), f)
    office_aliases = office_matched_aliases_for(db, org_id, ids_list, f)

    entries = []
    for _tier, _, kind, eid in page_keys:
        if kind == "group":
            entries.append(_group_entry(
                eid, groups[eid], group_rows.get(eid), aliases.get(eid), layer_rows_by_group.get(eid, []),
                matched_ids, passing, offices_by_id, context, facilities, towns,
                extras, people_by_office, practice_names, office_aliases=office_aliases))
        else:
            entries.append(_office_entry(
                standalone_by_id[eid], offices_by_id.get(eid), extras, people_by_office, practice_names,
                office_aliases=office_aliases))
    return entries


def _group_entry(group_id: int, g: dict, group, matched_alias: Optional[str], layer_rows: list,
                 matched_ids: set, passing: dict, offices_by_id: dict, context: dict, facilities: dict,
                 towns: dict, extras: dict, people_by_office: dict, practice_names: dict,
                 office_aliases: Optional[dict] = None) -> dict:
    """One group entry, from the page's batched reads (no query here)."""
    office_aliases = office_aliases or {}
    office_ids = list(g["office_ids"])
    offices = [offices_by_id[oid] for oid in sorted(g["office_ids"]) if oid in offices_by_id]

    by_facility: dict = {}
    for o in offices:
        by_facility.setdefault(o.facility_id, []).append(o)

    layer_place_ids = {lr.id for lr in layer_rows if lr.layer == "place"}
    facility_ids = [fid for fid in by_facility if fid is not None] + [
        fid for fid in layer_place_ids if fid not in by_facility]

    def _context_total(layer: str, layer_id: int) -> int:
        return len(passing.get((layer, layer_id), set()) - matched_ids)

    def _nodes(rows, context_flag: bool) -> list:
        return [
            _office_node(o, extras.get(o.id, {}), people_by_office.get(o.id), practice_names.get(o.practice_id, ""),
                         context=context_flag, matched_alias=office_aliases.get(o.id))
            for o in rows
        ]

    places = []
    for fid in facility_ids:
        facility = facilities.get(fid)
        if facility is None:
            continue
        office_nodes = _nodes(by_facility.get(fid, []), context_flag=False)
        place_match = None
        context_total = 0
        if fid in layer_place_ids:
            lr = next(lr for lr in layer_rows if lr.layer == "place" and lr.id == fid)
            place_match = {"tier": 3, "reason": REASON_BY_LAYER["place"], "label": lr.label, "people": [], "people_count": 0}
            ctx_ids, context_total = context.get(fid, ([], 0))
            office_nodes += _nodes([offices_by_id[oid] for oid in ctx_ids if oid in offices_by_id], context_flag=True)
        if not office_nodes:
            # A place-layer node with no matched or context office is dropped.
            continue
        places.append({
            "id": facility.id, "name": _place_name(facility), "kind": facility.kind,
            "address_line": facility.address_line, "town": towns.get(facility.town_id, ""),
            "state": facility.state, "postal_code": facility.postal_code, "website": facility.website,
            "match": place_match, "context_total": context_total, "offices": office_nodes,
        })

    def _place_tier(p):
        matched_tiers = [o["match"]["tier"] for o in p["offices"] if o["match"] and not o["context"]]
        if matched_tiers:
            return min(matched_tiers)
        return 3 if p["match"] else 4
    places.sort(key=lambda p: (_place_tier(p), p["name"].lower()))

    # A matched office with a group and no place is a direct child of its
    # group, so every office counted in `office_matches` is a node of the tree.
    direct_offices = sorted(_nodes(by_facility.get(None, []), context_flag=False), key=_node_order)

    practice_matches = []
    for lr in layer_rows:
        if lr.layer != "practice":
            continue
        practice_matches.append({
            "id": lr.id, "name": lr.name,
            "match": {"tier": 3, "reason": REASON_BY_LAYER["practice"], "label": lr.label, "people": [], "people_count": 0},
            "context_total": _context_total("practice", lr.id),
        })

    best_tier = g["tier"] if g["tier"] is not None else 3
    group_match = None
    group_context_total = 0
    for lr in layer_rows:
        if lr.layer == "group":
            group_match = {"tier": 3, "reason": REASON_BY_LAYER["group"], "label": lr.label, "people": [], "people_count": 0}
            group_context_total = _context_total("group", lr.id)

    return {
        "kind": "group", "best_tier": best_tier, "office_matches": len(office_ids),
        "group": ({
            "id": group.id, "name": group.name, "kind": group.kind, "website": group.website,
            "matched_alias": matched_alias, "match": group_match,
            "context_total": group_context_total,
        } if group else None),
        "practice_matches": practice_matches, "places": places, "offices": direct_offices, "office": None,
    }


def _office_entry(m: dict, office, extras: dict, people_by_office: dict, practice_names: dict,
                  office_aliases: Optional[dict] = None) -> dict:
    """One standalone office entry, from the page's batched reads."""
    node = _office_node(
        office, extras.get(m["id"], {}), people_by_office.get(m["id"]),
        practice_names.get(office.practice_id, "") if office else "", context=False,
        matched_alias=(office_aliases or {}).get(m["id"]),
    )
    tier = m["tier"] if m["tier"] is not None else 0
    return {"kind": "office", "best_tier": tier, "office_matches": 1, "group": None,
            "practice_matches": [], "places": [], "offices": [], "office": node}


# ---------------------------------------------------------------------------
# Detail records: GroupRecord, PlaceRecord, PersonRecord, OfficeDirectory.
# Each returns None (never raises) when the id does not resolve in this
# organization, so the router can answer a uniform 404 -- an id from
# another organization and a missing id are indistinguishable.
# ---------------------------------------------------------------------------

def seal_sources(record):
    """A directory answer as a clinic caller reads it: the value, without
    where it came from.

    Every `source_url` -- a tag's, a person label's, each inherited tag's
    `origins[]` entry, and any added later at any depth -- is set to None,
    which the response schemas leave out of the JSON; an NPI citation keeps
    `registry` and `retrieved_at` ("matched in the national NPI registry"
    and its date: a public registry) and loses its `host`
    the same way. Walks the whole answer rather than naming the places, so a
    new nested record is sealed without anyone remembering it. Mutates and
    returns `record`."""
    if isinstance(record, list):
        for item in record:
            seal_sources(item)
    elif isinstance(record, dict):
        for key, value in record.items():
            if key == "source_url":
                record[key] = None
            elif key == "npi_citation" and isinstance(value, dict):
                value["host"] = None
            else:
                seal_sources(value)
    return record


def _inherited_tags_out(items) -> list:
    return [
        {
            "tag": {"id": it.tag.id, "type": it.tag.type, "name": it.tag.name,
                    "abbreviation": it.tag.abbreviation, "display": it.tag.display},
            "origins": [
                {"level": o.level, "people": o.people, "names": list(o.names), "source_url": o.source_url}
                for o in it.origins
            ],
        }
        for it in items
    ]


def _person_ref(p: dict) -> dict:
    """PersonRef-shaped dict, copying the `npi` and `specialties`
    keys when the people reader filled them."""
    out = {"id": p["id"], "display": p["display"], "credentials": p["credentials"],
           "specialty": p["specialty"], "carries_match": p["carries_match"]}
    if "npi" in p:
        out["npi"] = p["npi"]
    if "specialties" in p:
        out["specialties"] = p["specialties"]
    return out


def group_record(db: Session, org_id: str, group_id: int) -> Optional[dict]:
    group = db.query(DirectoryGroup).filter(DirectoryGroup.org_id == org_id, DirectoryGroup.id == group_id).first()
    if group is None:
        return None

    excluded = excluded_alias_ids(db, org_id)
    aliases = db.query(GroupAlias).filter(GroupAlias.org_id == org_id, GroupAlias.group_id == group_id).all()
    aliases_out = [
        {"alias": a.alias, "kind": a.kind, "in_use_until": a.in_use_until}
        for a in aliases if a.id not in excluded
    ]

    practices = db.query(Practice).filter(Practice.org_id == org_id, Practice.group_id == group_id).all()
    practice_ids = [p.id for p in practices]
    specialty_ids = {p.specialty_id for p in practices if p.specialty_id is not None}
    specialty_names = {}
    if specialty_ids:
        specialty_names = {
            s.id: s.name
            for s in db.query(Specialty).filter(Specialty.org_id == org_id, Specialty.id.in_(specialty_ids)).all()
        }
    office_counts_by_practice = dict(
        db.query(Office.practice_id, func.count(Office.id))
        .filter(Office.org_id == org_id, Office.group_id == group_id, Office.is_closed.is_(False),
                reserved_read.shown(org_id))
        .group_by(Office.practice_id).all()
    )
    contact_lines_by_practice: dict = {}
    if practice_ids:
        for cl in db.query(ContactLine).filter(
            ContactLine.org_id == org_id, ContactLine.practice_id.in_(practice_ids)
        ).all():
            contact_lines_by_practice.setdefault(cl.practice_id, []).append(
                {"label": cl.label, "phone": cl.phone, "fax": cl.fax})
    practice_tags = directory_tags.practice_tags_for(db, org_id, practice_ids)
    # Each practice's specialties; None (left out of the JSON) for an
    # organization with `specialty_links` off. One query.
    practice_lists_by_id = specialty_lists.practice_lists(db, org_id, practice_ids)

    practices_out = [{
        "id": p.id, "name": p.name, "specialty": specialty_names.get(p.specialty_id, ""),
        "website": p.website, "office_count": office_counts_by_practice.get(p.id, 0),
        "contact_lines": contact_lines_by_practice.get(p.id, []),
        "tags": _inherited_tags_out(practice_tags.get(p.id, [])),
        "specialties": (practice_lists_by_id or {}).get(p.id),
    } for p in practices]

    facilities = db.query(Facility).filter(Facility.org_id == org_id, Facility.group_id == group_id).all()
    office_counts_by_facility = dict(
        db.query(Office.facility_id, func.count(Office.id))
        .filter(Office.org_id == org_id, Office.group_id == group_id, Office.is_closed.is_(False),
                reserved_read.shown(org_id))
        .group_by(Office.facility_id).all()
    )
    towns = _towns(db, org_id, [f.town_id for f in facilities])
    places_out = [{
        "id": fac.id, "name": _place_name(fac), "kind": fac.kind, "address_line": fac.address_line,
        "town": towns.get(fac.town_id, ""), "state": fac.state, "postal_code": fac.postal_code,
        "office_count": office_counts_by_facility.get(fac.id, 0),
    } for fac in facilities[:500]]

    group_tags = directory_tags.group_tags_for(db, org_id, [group_id])

    return {
        "id": group.id, "name": group.name, "kind": group.kind, "website": group.website,
        "verified_at": group.verified_at, "aliases": aliases_out, "practices": practices_out,
        "places": places_out, "places_total": len(facilities),
        "tags": _inherited_tags_out(group_tags.get(group_id, [])),
    }


def place_record(db: Session, org_id: str, facility_id: int) -> Optional[dict]:
    facility = db.query(Facility).filter(Facility.org_id == org_id, Facility.id == facility_id).first()
    if facility is None:
        return None
    group = db.query(DirectoryGroup).filter(
        DirectoryGroup.org_id == org_id, DirectoryGroup.id == facility.group_id).first()

    offices = db.query(Office).filter(Office.org_id == org_id, Office.facility_id == facility_id,
                                      reserved_read.shown(org_id)).all()
    office_ids = [o.id for o in offices]
    practice_names = _practice_names(db, org_id, {o.practice_id for o in offices})
    people = _people_for_offices(db, org_id, office_ids, "", limit=PEOPLE_PER_PLACE)
    contact_lines_by_office: dict = {}
    if office_ids:
        for cl in db.query(ContactLine).filter(
            ContactLine.org_id == org_id, ContactLine.office_id.in_(office_ids)
        ).all():
            contact_lines_by_office.setdefault(cl.office_id, []).append(
                {"label": cl.label, "phone": cl.phone, "fax": cl.fax})
    office_tags = directory_tags.office_tags_for(db, org_id, office_ids)
    # Each office's specialties; None (left out of the JSON) for an
    # organization with `specialty_links` off.
    office_lists_by_id = specialty_lists.office_lists(db, org_id, offices) if offices else None

    offices_out = []
    for o in offices:
        pl, pc = people.get(o.id, ([], 0))
        offices_out.append({
            "id": o.id, "name": o.provider_name,
            "practice": {"id": o.practice_id, "name": practice_names.get(o.practice_id, "")} if o.practice_id else None,
            "specialty": o.specialty or "", "phone": o.phone or "", "fax": o.fax or "", "website": o.website or "",
            "new_patients": o.new_patients, "is_closed": o.is_closed, "verified_at": o.verified_at,
            "contact_lines": contact_lines_by_office.get(o.id, []),
            "people": [_person_ref(p) for p in pl], "people_count": pc,
            "tags": _inherited_tags_out(office_tags.get(o.id, [])),
            "specialties": (office_lists_by_id or {}).get(o.id),
        })

    place_tags = directory_tags.place_tags_for(db, org_id, [facility_id])
    town_name = _towns(db, org_id, [facility.town_id]).get(facility.town_id, "")
    return {
        "id": facility.id, "name": _place_name(facility), "kind": facility.kind,
        "address_line": facility.address_line, "town": town_name, "state": facility.state,
        "postal_code": facility.postal_code, "website": facility.website, "verified_at": facility.verified_at,
        "group": {"id": group.id, "name": group.name} if group else {"id": 0, "name": ""},
        "offices": offices_out, "tags": _inherited_tags_out(place_tags.get(facility_id, [])),
    }


def _host_of(url: str) -> str:
    try:
        host = urlparse(url or "").netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _cited_specialties(db: Session, org_id: str, provider_id: int) -> str:
    """A person with no main specialty (the master's link script sets one
    only when their cites resolve to exactly one canonical name, so a person
    printing two is left blank): the specialties their own
    citations print (`directory_sources.field = 'specialty'`) that this
    organization's active catalog holds, by the name rule and the reviewed
    alias list, alphabetical, joined with ", ". A printed name the catalog
    does not hold is left out -- so a reserved specialty the copy tools kept
    out of an organization's catalog never shows here either. "" when the
    person has no such cite (every clinic-entered person: one query, no
    change)."""
    cited = [
        value for (value,) in db.query(DirectorySource.value).filter(
            DirectorySource.org_id == org_id, DirectorySource.provider_id == provider_id,
            DirectorySource.field == "specialty",
        ).all()
        if (value or "").strip()
    ]
    if not cited:
        return ""
    catalog = [
        name for (name,) in db.query(Specialty.name).filter(
            Specialty.org_id == org_id, Specialty.is_active.is_(True)).all()
    ]
    spoken_for: dict = {}
    held = not specialty_links.release1_search_applies(db, org_id)
    for name in catalog:
        for n in names_for(name, held=held) | {name}:
            spoken_for.setdefault(normalise(n), set()).add(name)
    found = set()
    for value in cited:
        found |= spoken_for.get(normalise(value), set())
    return ", ".join(sorted(found, key=str.lower))


def person_record(db: Session, org_id: str, provider_id: int) -> Optional[dict]:
    provider = db.query(Provider).filter(Provider.org_id == org_id, Provider.id == provider_id).first()
    if provider is None:
        return None

    specialty_name = ""
    if provider.specialty_id is not None:
        s = db.query(Specialty).filter(Specialty.org_id == org_id, Specialty.id == provider.specialty_id).first()
        specialty_name = s.name if s else ""
    if not specialty_name:
        specialty_name = _cited_specialties(db, org_id, provider_id)

    npi_citation = None
    if provider.npi:
        rows = db.query(DirectorySource).filter(
            DirectorySource.org_id == org_id, DirectorySource.provider_id == provider_id,
            DirectorySource.field == "npi",
        ).all()
        _epoch = datetime.min.replace(tzinfo=timezone.utc)
        registry_rows = [r for r in rows if _host_of(r.source_url) == "npiregistry.cms.hhs.gov"]
        if registry_rows:
            best = max(registry_rows, key=lambda r: r.retrieved_at or _epoch)
            npi_citation = {"host": "npiregistry.cms.hhs.gov", "retrieved_at": best.retrieved_at, "registry": True}
        elif rows:
            best = max(rows, key=lambda r: r.retrieved_at or _epoch)
            npi_citation = {"host": _host_of(best.source_url), "retrieved_at": best.retrieved_at, "registry": False}

    licenses = [
        {"state": l.state, "number": l.number, "status": l.status, "checked_at": l.checked_at}
        for l in db.query(ProviderLicense).filter(
            ProviderLicense.org_id == org_id, ProviderLicense.provider_id == provider_id).all()
    ]
    affiliations = [
        {"kind": a.kind, "name": a.name, "group_id": a.group_id, "facility_id": a.facility_id}
        for a in db.query(ProviderAffiliation).filter(
            ProviderAffiliation.org_id == org_id, ProviderAffiliation.provider_id == provider_id).all()
    ]

    office_rows = (
        db.query(Office)
        .join(OfficeProvider, and_(OfficeProvider.org_id == org_id, OfficeProvider.office_id == Office.id))
        .filter(Office.org_id == org_id, OfficeProvider.provider_id == provider_id, reserved_read.shown(org_id))
        .all()
    )
    facility_ids = {o.facility_id for o in office_rows if o.facility_id is not None}
    facilities = (
        {f.id: f for f in db.query(Facility).filter(Facility.org_id == org_id, Facility.id.in_(facility_ids)).all()}
        if facility_ids else {}
    )
    towns = _towns(db, org_id, [f.town_id for f in facilities.values()])
    group_ids = {o.group_id for o in office_rows if o.group_id is not None}
    groups = (
        {g.id: g for g in db.query(DirectoryGroup).filter(
            DirectoryGroup.org_id == org_id, DirectoryGroup.id.in_(group_ids)).all()}
        if group_ids else {}
    )
    works_at = []
    for o in office_rows:
        place = None
        if o.facility_id in facilities:
            fac = facilities[o.facility_id]
            place = {"id": fac.id, "name": _place_name(fac), "town": towns.get(fac.town_id, "")}
        group = groups.get(o.group_id)
        works_at.append({
            "office_id": o.id, "office_name": o.provider_name, "is_closed": o.is_closed,
            "place": place, "group": {"id": group.id, "name": group.name} if group else None,
        })

    tag_rows = (
        db.query(Tag, ProviderTag.source_url)
        .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.tag_id == Tag.id))
        .filter(ProviderTag.provider_id == provider_id, Tag.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    tags_out = [
        {"tag": {"id": t.id, "type": t.tag_type, "name": t.name, "abbreviation": t.abbreviation,
                  "display": directory_tags.chip(t).display}, "source_url": src or ""}
        for t, src in tag_rows
    ]

    # The person's specialties; None (left out of the JSON) for an
    # organization with `specialty_links` off.
    provider_lists_by_id = specialty_lists.provider_lists(db, org_id, [provider.id])

    display = f"{provider.full_name}, {provider.credentials}" if provider.credentials else provider.full_name
    return {
        "id": provider.id, "full_name": provider.full_name, "first_name": provider.first_name,
        "last_name": provider.last_name, "credentials": provider.credentials, "display": display,
        "specialty": specialty_name, "bio_url": provider.bio_url, "npi": provider.npi,
        "npi_citation": npi_citation, "verified_at": provider.verified_at,
        "licenses": licenses, "affiliations": affiliations, "works_at": works_at, "tags": tags_out,
        "specialties": (provider_lists_by_id or {}).get(provider.id),
    }


def office_directory(db: Session, org_id: str, office_id: int) -> Optional[dict]:
    office = db.query(Office).filter(Office.org_id == org_id, Office.id == office_id,
                                     reserved_read.shown(org_id)).first()
    if office is None:
        return None
    group = (
        db.query(DirectoryGroup).filter(DirectoryGroup.org_id == org_id, DirectoryGroup.id == office.group_id).first()
        if office.group_id else None
    )
    practice = (
        db.query(Practice).filter(Practice.org_id == org_id, Practice.id == office.practice_id).first()
        if office.practice_id else None
    )
    facility = (
        db.query(Facility).filter(Facility.org_id == org_id, Facility.id == office.facility_id).first()
        if office.facility_id else None
    )
    place = None
    if facility is not None:
        town_name = _towns(db, org_id, [facility.town_id]).get(facility.town_id, "")
        if office.place_alias_id:
            from .geo_filter import place_cards
            town_name = place_cards(db, [office.place_alias_id]).get(office.place_alias_id) or town_name
        place = {"id": facility.id, "name": _place_name(facility), "town": town_name}

    people = _people_for_offices(db, org_id, [office_id], "", limit=PEOPLE_PER_PLACE)
    people_list, people_count = people.get(office_id, ([], 0))
    contact_lines = [
        {"label": cl.label, "phone": cl.phone, "fax": cl.fax}
        for cl in db.query(ContactLine).filter(
            ContactLine.org_id == org_id, ContactLine.office_id == office_id).all()
    ]
    office_tags = directory_tags.office_tags_for(db, org_id, [office_id])
    return {
        "office_id": office.id,
        "group": {"id": group.id, "name": group.name} if group else None,
        "practice": {"id": practice.id, "name": practice.name} if practice else None,
        "place": place,
        "people": [_person_ref(p) for p in people_list], "people_count": people_count,
        "contact_lines": contact_lines, "tags": _inherited_tags_out(office_tags.get(office_id, [])),
    }


# ---------------------------------------------------------------------------
# GET /directory/layer-matches
# ---------------------------------------------------------------------------

_LAYER_COLUMN = {"place": Office.facility_id, "practice": Office.practice_id, "group": Office.group_id}
_LAYER_PARENT_FIELD = {"place": "facility_id", "practice": "practice_id", "group": "group_id"}


def build_layer_matches(db: Session, org_id: str, f, limit: int, offset: int):
    """`GET /directory/layer-matches`: (list of LayerMatch-shaped dicts,
    total_count). `[]` with no specialty. Bad age input is refused (with
    `/offices`' fixed texts) with or without one, and a layer with no office
    passing the other filters is dropped before the page and the total."""
    _offices._age_search(db, org_id, f)
    if not f.specialty:
        return [], 0
    rows, _passing = _live_layer_rows(db, org_id, f, layer_matches(db, org_id, f.specialty))
    total = len(rows)
    page = rows[offset: offset + limit]
    if not page:
        return [], total

    matched = _matched_offices(db, org_id, f)
    matched_ids = {m["id"] for m in matched}

    out = []
    for lr in page:
        column = _LAYER_COLUMN[lr.layer]
        parent_field = _LAYER_PARENT_FIELD[lr.layer]
        ctx_rows, ctx_total = _context_offices_for_layer(db, org_id, f, column, lr.id, matched_ids)
        extras = office_extras_for(db, org_id, f.specialty, [r.id for r in ctx_rows])
        people = _people_for_offices(db, org_id, [r.id for r in ctx_rows], f.specialty)
        practice_names = _practice_names(db, org_id, {r.practice_id for r in ctx_rows})
        office_nodes = [
            _office_node(r, extras.get(r.id, {}), people.get(r.id), practice_names.get(r.practice_id, ""), context=True)
            for r in ctx_rows
        ]
        offices_in_results = sum(1 for m in matched if m.get(parent_field) == lr.id)

        group_ref = None
        if lr.layer in ("place", "practice") and lr.group_id is not None:
            g = db.query(DirectoryGroup).filter(DirectoryGroup.org_id == org_id, DirectoryGroup.id == lr.group_id).first()
            if g:
                group_ref = {"id": g.id, "name": g.name}
        place_ref = None
        if lr.layer == "place":
            fac = db.query(Facility).filter(Facility.org_id == org_id, Facility.id == lr.id).first()
            if fac:
                town_name = _towns(db, org_id, [fac.town_id]).get(fac.town_id, "")
                place_ref = {"address_line": fac.address_line, "town": town_name}

        out.append({
            "layer": lr.layer, "id": lr.id, "name": lr.name, "kind": lr.kind,
            "group": group_ref, "place": place_ref,
            "match": {"tier": 3, "reason": REASON_BY_LAYER[lr.layer], "label": lr.label,
                      "people": [], "people_count": 0},
            "offices": office_nodes, "offices_total": ctx_total, "offices_in_results": offices_in_results,
        })
    return out, total
