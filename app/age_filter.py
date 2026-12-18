"""Ages seen: the search tiers, the one ages write, and the tag helper.

- `parse_age_query` reads the two search parameters in code, so every
  refusal is a 400 in fixed plain words that never holds the value.
- `age_tier` builds the one SQL `CASE`; the routes select it as the labelled
  column `age_tier` and read `age_match` from it, never recomputing it in
  Python.
- `load_clinician_ranges` is the one batched query for a page's counted
  clinicians, with the same counted-person predicate as the `CASE`.
- `set_age_ranges` is the only writer of an office's or a person's ranges:
  it compares set by set, rewrites only the sets that change, and stamps the
  two touched keys.
- `repoint_age_range_tags` and `refuse_tag_delete` keep a program row from
  ever becoming an office-wide one.
- `office_age_extras` builds every age string `OfficeOut` carries, for a
  whole page at once.

Every string here comes from `app/ages.py`'s formatter or is a fixed
sentence; none is built from a submitted value.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, exists, func, literal, null, or_, true
from sqlalchemy.orm import Session, aliased

from . import ages, touch
from .models import (
    AgeRange,
    DirectorySource,
    Office,
    OfficeProvider,
    Organization,
    Provider,
    Status,
    Tag,
    User,
)

# ---------------------------------------------------------------------------
# Fixed words
# ---------------------------------------------------------------------------

NOT_WHOLE = "Enter the age as a whole number."
NINETY_UP = "Ages from 90 up are searched as 90 or older."
BAD_RANGE = "That age range is not valid."
BOTH_FLAGS = "Choose Child or Adult, not both."
CLEAR_ONLY_EMPTY = "Clear all ages sends an empty list."
CLEAR_ON_CREATE = "A new office has no ages to clear."
PEDI_FROZEN = "The Pedi mark is no longer edited. Set the ages seen instead."
UNKNOWN_PROGRAM = "The program is not recognized."
SAVED_FILTER_EXACT_AGE = "Saved searches keep Child or Adult only, never an exact age."
AGES_NOT_REMAPPED = "Ages are not corrected here. Reject the request, or edit the office directly."
PROGRAM_NOT_FOUND = "That program was not found."

# The payload keys that carry ages. Never an insurance plan, never a new
# value, never remapped.
AGE_PAYLOAD_KEYS = ("age_ranges", "age_ranges_cleared")

MAX_QUERY_MONTHS = 1080  # "90 or older"

# The chips: exact values no age search sends.
CHILD = (0, 216)
ADULT = (216, None)
CORE_SPANS = {"child": (60, 156), "adult": (300, 780)}

# The Pedi-yes mark reads as "sees children": ages under 18, [0, 216). Age 18
# is the first adult age, so an exact search for 18 does not count a
# mark-only Pedi-yes office as likely.
PEDI_YES_TOP = 216

# Tier numbers.
TIER_NAMES = {
    0: "match", 1: "likely", 2: "partial", 3: "via_clinician",
    4: "clinician_conflict", 5: "not_recorded", 6: "marked_not_pediatric",
}
SHOWN_WITHOUT_UNKNOWN = 3   # Show unknown off keeps tiers 0 to 3

NOT_RECORDED = "Ages not recorded"
NOT_RECORDED_SET = "Not recorded"
VARIES = "Varies by location"
LEGACY_TEXT = {
    Status.accepted: "Sees children · ages not confirmed",
    Status.declined: "Does not see children · ages not confirmed",
}

# The presets, by key, in the editor's two orders. "birth_through_18" is not
# offered. The broad ranges are Children under 18 (0, 216) and Adults 18 and
# over (216, null), which meet at 18 and join into All ages on an editor
# save. (0, 228) stays a legal custom range and still reads "Birth through
# 18"; nothing refuses it.
PRESET_RANGES = {
    "children_under_18": (0, 216),
    "birth_through_21": (0, 264),
    "all_ages": (0, None),
    "adults_18_and_over": (216, None),
    "adults_65_and_over": (780, None),
}
PRESETS_PEDIATRIC = [
    "children_under_18", "birth_through_21", "all_ages",
    "adults_18_and_over", "adults_65_and_over",
]
PRESETS_OTHER = [
    "all_ages", "adults_18_and_over", "adults_65_and_over", "children_under_18",
    "birth_through_21",
]
# A one-tap "Adults 18 and over" is offered first.
_ADULTS_FIRST_KINDS = {"ages_pedi_no_mark", "ages_list_no_children"}


def presets_for(specialty: str, kind: Optional[str] = None, others: tuple = ()) -> list[str]:
    """The ordered preset keys: a specialty name holding "Pediatric" (any
    case) leads with Children under 18; any other with All ages. A nudge that
    offers "Adults 18 and over" first moves it to the front; one about a
    pediatric office with no ages leads with Children under 18. `others`
    carries the office's other live names (its link names); any of them holding
    "Pediatric" leads with Children under 18 too."""
    names = [specialty or "", *[o or "" for o in others]]
    if kind == "ages_pediatric_no_ages" or any("pediatric" in n.lower() for n in names):
        order = list(PRESETS_PEDIATRIC)
    else:
        order = list(PRESETS_OTHER)
    if kind in _ADULTS_FIRST_KINDS:
        order.remove("adults_18_and_over")
        order.insert(0, "adults_18_and_over")
    return order


# ---------------------------------------------------------------------------
# Small shared readers
# ---------------------------------------------------------------------------


def is_tenant(db: Session, org_id: str) -> bool:
    kind = db.query(Organization.kind).filter(Organization.id == org_id).scalar()
    return kind != "core"


def _status(value) -> Status:
    """A mark as a Status; NULL and anything unrecognized read as unknown."""
    if isinstance(value, Status):
        return value
    try:
        return Status(value)
    except ValueError:
        return Status.unknown


def _overlaps(m: int, u: Optional[int], qf: int, qu: Optional[int]) -> bool:
    """Python twin of the SQL overlap test, for labels built from rows
    already loaded (never for the tier itself)."""
    return (qu is None or m < qu) and (u is None or u > qf)


# ---------------------------------------------------------------------------
# The query
# ---------------------------------------------------------------------------

_DIGITS = re.compile(r"[0-9]+", re.ASCII)


@dataclass(frozen=True)
class AgeQuery:
    from_months: int
    under_months: Optional[int]

    @property
    def chip(self) -> Optional[str]:
        pair = (self.from_months, self.under_months)
        if pair == CHILD:
            return "child"
        if pair == ADULT:
            return "adult"
        return None


def _months(raw: str) -> int:
    if not _DIGITS.fullmatch(raw):
        raise HTTPException(400, NOT_WHOLE)
    if len(raw) > 4 or int(raw) > MAX_QUERY_MONTHS:
        raise HTTPException(400, NINETY_UP)
    return int(raw)


def parse_age_query(
    age_from_months: Optional[str], age_under_months: Optional[str],
    adult_only: bool = False, pedi_only: bool = False,
) -> Optional[AgeQuery]:
    """The age range Q the search asks about, or None without one. Parsed
    here, not by `Query(ge=, le=)`, so a refusal is a 400 in plain words
    rather than a 422 in pydantic's; no message ever holds the value."""
    if adult_only and pedi_only:
        raise HTTPException(400, BOTH_FLAGS)
    has_from = age_from_months not in (None, "")
    has_under = age_under_months not in (None, "")
    if has_from or has_under:
        frm = _months(age_from_months) if has_from else None
        under = _months(age_under_months) if has_under else None
        if frm is None or (under is not None and under <= frm):
            raise HTTPException(400, BAD_RANGE)
        return AgeQuery(frm, under)
    if pedi_only:
        return AgeQuery(*CHILD)
    if adult_only:
        return AgeQuery(*ADULT)
    return None


# ---------------------------------------------------------------------------
# The tiers
# ---------------------------------------------------------------------------


def _overlap_clause(r, q: AgeQuery):
    """`(Q.under IS NULL OR r.min < Q.under) AND (r.under IS NULL OR r.under > Q.from)`,
    with Q's own NULL guard resolved in Python (Q is a pair of known ints)."""
    lower = true() if q.under_months is None else r.min_age_months < q.under_months
    return and_(lower, or_(r.under_age_months.is_(None), r.under_age_months > q.from_months))


def _own(r):
    return and_(r.org_id == Office.org_id, r.office_id == Office.id)


def _cover_clause(span: tuple[int, int]):
    """One set's rows joined end to end cover the span: one row of the set
    covers the span's start, and every row of that set ending inside the span
    is followed by a row of the same set starting where it ends. Two sets
    never join."""
    s, e = span
    r1, r2, r3 = aliased(AgeRange), aliased(AgeRange), aliased(AgeRange)
    same_set = lambda a, b: and_(  # noqa: E731
        a.org_id == b.org_id, a.office_id == b.office_id,
        func.coalesce(a.tag_id, 0) == func.coalesce(b.tag_id, 0))
    follower = exists().where(same_set(r3, r2), r3.min_age_months == r2.under_age_months)
    gap = exists().where(
        same_set(r2, r1), r2.under_age_months > s, r2.under_age_months < e, ~follower)
    return exists().where(
        _own(r1), r1.min_age_months <= s,
        or_(r1.under_age_months.is_(None), r1.under_age_months > s), ~gap)


def _counted_clinician_overlap(q: AgeQuery, tenant: bool):
    op, p, pr = aliased(OfficeProvider), aliased(Provider), aliased(AgeRange)
    clauses = [
        op.org_id == Office.org_id, op.office_id == Office.id,
        p.org_id == Office.org_id, p.id == op.provider_id,
        pr.org_id == Office.org_id, pr.provider_id == p.id,
        _overlap_clause(pr, q),
    ]
    if tenant:
        clauses.append(_counted_person(p))
    return exists().where(and_(*clauses))


def _counted_person(p):
    """In a tenant, a person's row counts for an office only while the
    office's ages are untouched or the person's own are. The key tests are
    pinned in the `as_string()` form."""
    return or_(
        Office.touched_fields["age_ranges"].as_string().is_(None),
        p.touched_fields["age_ranges"].as_string().isnot(None),
    )


def _legacy_untouched():
    return Office.touched_fields["age_ranges_office_wide"].as_string().is_(None)


# The pinned forms, spelled out once more on their own so a reader (and the
# pinning test) sees exactly the three expressions the `CASE` uses:
# `_counted_person` above builds the second pair for an aliased Provider;
# `Provider.touched_fields["age_ranges"].as_string().isnot(None)` is that
# same test on the unaliased class.
PINNED_KEY_TESTS = (
    'Office.touched_fields["age_ranges_office_wide"].as_string().is_(None)',
    'Office.touched_fields["age_ranges"].as_string().is_(None)',
    'Provider.touched_fields["age_ranges"].as_string().isnot(None)',
)


def age_tier(q: AgeQuery, tenant: bool):
    """The one `CASE`: the first line that fits wins; NULL is hidden. `tenant`
    switches the legacy term and the counted-person rule on (neither applies in
    the core)."""
    r_any, r_ow = aliased(AgeRange), aliased(AgeRange)
    own_overlap = exists().where(_own(r_any), _overlap_clause(r_any, q))
    ow_rows = exists().where(_own(r_ow), r_ow.tag_id.is_(None))
    chip = q.chip
    clinician = _counted_clinician_overlap(q, tenant)

    whens: list = []
    # 1 match: an own row overlaps Q; for a chip, one own set covers the core span.
    whens.append((_cover_clause(CORE_SPANS[chip]) if chip else own_overlap, literal(0)))
    if tenant:
        legacy = and_(~ow_rows, _legacy_untouched())
        likely = []
        if q.from_months < PEDI_YES_TOP and chip != "adult":
            likely.append(Office.pedi == Status.accepted)
        if q.from_months >= 216:
            likely.append(Office.pedi == Status.declined)
        # 2 likely: the clinic's own mark points the right way.
        if likely:
            whens.append((and_(legacy, or_(*likely)), literal(1)))
    # 3 partial: chip only, an own row overlaps but no set covers.
    if chip:
        whens.append((own_overlap, literal(2)))
    # 4 marked_not_pediatric: a recorded "no" beats every clinician.
    if tenant and q.under_months is not None and q.under_months <= 216:
        whens.append((and_(legacy, Office.pedi == Status.declined), literal(6)))
    # 5 via_clinician, 6 clinician_conflict, 7 hidden.
    whens.append((and_(~ow_rows, clinician), literal(3)))
    whens.append((clinician, literal(4)))
    whens.append((ow_rows, null()))
    return case(*whens, else_=literal(5))


def tier_name(tier) -> Optional[str]:
    return None if tier is None else TIER_NAMES.get(int(tier))


def tier_filter(tier_expr, show_unknown: bool):
    """Show unknown off keeps tiers 0 to 3; on, every tier but hidden."""
    if show_unknown:
        return tier_expr.isnot(None)
    return and_(tier_expr.isnot(None), tier_expr <= SHOWN_WITHOUT_UNKNOWN)


# ---------------------------------------------------------------------------
# Loading a page, with no N+1 queries
# ---------------------------------------------------------------------------


def load_clinician_ranges(db: Session, org_id: str, office_ids: Iterable[int]) -> dict:
    """{office_id: [{"provider_id", "full_name", "ranges": [(m, u), ...]}]} for
    the counted clinicians of each office -- one query per page, every
    `org_id` filter in view."""
    ids = list(office_ids)
    if not ids:
        return {}
    tenant = is_tenant(db, org_id)
    q = (
        db.query(OfficeProvider.office_id, Provider.id, Provider.full_name,
                 AgeRange.min_age_months, AgeRange.under_age_months)
        .join(Office, and_(Office.org_id == OfficeProvider.org_id, Office.id == OfficeProvider.office_id))
        .join(Provider, and_(Provider.org_id == OfficeProvider.org_id, Provider.id == OfficeProvider.provider_id))
        .join(AgeRange, and_(AgeRange.org_id == Provider.org_id, AgeRange.provider_id == Provider.id))
        .filter(OfficeProvider.org_id == org_id, Office.org_id == org_id, Provider.org_id == org_id,
                AgeRange.org_id == org_id, OfficeProvider.office_id.in_(ids))
    )
    if tenant:
        q = q.filter(or_(
            Office.touched_fields["age_ranges"].as_string().is_(None),
            Provider.touched_fields["age_ranges"].as_string().isnot(None),
        ))
    out: dict[int, dict[int, dict]] = {}
    for office_id, pid, name, m, u in q.all():
        entry = out.setdefault(office_id, {}).setdefault(
            pid, {"provider_id": pid, "full_name": name or "", "ranges": []})
        entry["ranges"].append((m, u))
    return {
        oid: sorted(
            ({**e, "ranges": sorted(e["ranges"], key=lambda r: (r[0], r[1] is None, r[1] or 0))}
             for e in people.values()),
            key=lambda e: (e["full_name"].lower(), e["provider_id"]))
        for oid, people in out.items()
    }


def _own_rows(db: Session, org_id: str, office_ids: list[int]) -> dict[int, list[AgeRange]]:
    out: dict[int, list[AgeRange]] = {}
    if not office_ids:
        return out
    for r in (db.query(AgeRange)
              .filter(AgeRange.org_id == org_id, AgeRange.office_id.in_(office_ids))
              .all()):
        out.setdefault(r.office_id, []).append(r)
    return out


def tag_names_for(db: Session, org_id: str, tag_ids: Iterable[int]) -> dict[int, str]:
    ids = {t for t in tag_ids if t is not None}
    if not ids:
        return {}
    return {tid: name for tid, name in
            db.query(Tag.id, Tag.name).filter(Tag.org_id == org_id, Tag.id.in_(ids)).all()}


def tag_types_for(db: Session, org_id: str, tag_ids: Iterable[int]) -> dict[int, str]:
    """id -> `tag_type`, the same shape as `tag_names_for`:
    `AgeRangeOut.tag_type` names the exact tag a program row came from,
    alongside `tag_id`, so a client can send it back to that tag without
    matching it by name."""
    ids = {t for t in tag_ids if t is not None}
    if not ids:
        return {}
    return {tid: ttype for tid, ttype in
            db.query(Tag.id, Tag.tag_type).filter(Tag.org_id == org_id, Tag.id.in_(ids)).all()}


def _range_out(
    m: int, u: Optional[int], program: Optional[str] = None, origin: str = "",
    tag_id: Optional[int] = None, tag_type: Optional[str] = None,
) -> dict:
    """`AgeRangeOut`'s dict. `tag_id`/`tag_type` name the exact tag a program
    row came from, both null for an office-wide row or a lead with no tag
    context of its own."""
    return {"min_age_months": m, "under_age_months": u, "program": program,
            "tag_id": tag_id, "tag_type": tag_type, "origin": origin,
            "text": ages.format_age_range(m, u)}


def _sort_key(pair) -> tuple:
    m, u = pair[0], pair[1]
    return (m, u is None, u or 0)


def _with_program(text: str, program: Optional[str]) -> str:
    return f"{text} ({program})" if program else text


def describe_rows(triples: list[tuple], tag_names: dict[int, str]) -> str:
    """Every row of a set list in words, office-wide first then each
    program's with its name, " · " between; "Not recorded" for none. Used
    for a request's before and after and history."""
    if not triples:
        return NOT_RECORDED_SET
    ordered = sorted(triples, key=lambda t: (t[2] is not None, _sort_key(t)))
    return " · ".join(
        _with_program(ages.format_age_range(m, u), tag_names.get(t) if t is not None else None)
        for m, u, t in ordered)


@dataclass
class _OfficeAges:
    office: Office
    own: list = field(default_factory=list)
    clinicians: list = field(default_factory=list)
    tag_names: dict = field(default_factory=dict)
    tenant: bool = True

    @property
    def office_wide(self) -> list:
        return sorted(((r.min_age_months, r.under_age_months) for r in self.own if r.tag_id is None),
                      key=_sort_key)

    @property
    def programs(self) -> list:
        return sorted(((r.min_age_months, r.under_age_months, r.tag_id) for r in self.own
                       if r.tag_id is not None), key=_sort_key)

    @property
    def legacy(self) -> Optional[Status]:
        """The legacy term's mark when it applies: a tenant, no office-wide rows,
        `age_ranges_office_wide` untouched, and a mark of yes or no. None
        otherwise."""
        if not self.tenant or self.office_wide:
            return None
        if "age_ranges_office_wide" in (self.office.touched_fields or {}):
            return None
        mark = _status(self.office.pedi)
        return mark if mark in (Status.accepted, Status.declined) else None

    def ages_text(self) -> str:
        """The cell sentence."""
        ow = self.office_wide
        if ow:
            return ages.format_ranges(ow)
        progs = self.programs
        legacy = self.legacy
        if progs:
            text = " · ".join(
                _with_program(ages.format_age_range(m, u), self.tag_names.get(t)) for m, u, t in progs)
            if legacy is not None:
                return f"{text} · {LEGACY_TEXT[legacy]}"
            return f"{text}; other programs not recorded"
        if legacy is not None:
            return LEGACY_TEXT[legacy]
        distinct = sorted({r for c in self.clinicians for r in c["ranges"]}, key=_sort_key)
        if distinct:
            return "Clinicians: " + ages.format_ranges(distinct)
        return NOT_RECORDED

    def conflict_word(self) -> str:
        cited = any(r.source_url for r in self.own if r.tag_id is None)
        return "page" if cited else "record"


def _people_words(people: list[dict]) -> str:
    first = people[0]["full_name"]
    rest = len(people) - 1
    if rest <= 0:
        return first
    return f"{first} and {rest} other" + ("" if rest == 1 else "s")


def age_match_text(info: _OfficeAges, tier_label: Optional[str], q: Optional[AgeQuery]) -> Optional[str]:
    """The search row label."""
    if q is None or tier_label is None:
        return None
    hits = [c for c in info.clinicians
            if any(_overlaps(m, u, q.from_months, q.under_months) for m, u in c["ranges"])]
    if tier_label == "likely":
        mark = info.legacy
        text = LEGACY_TEXT.get(mark, "") if mark is not None else ""
        if hits and text:
            text += " · also through " + _people_words(hits)
        return text or None
    if tier_label == "partial":
        return "Sees part of this age group"
    if tier_label == "via_clinician" and hits:
        return f"Through {_people_words(hits)} · confirm at this office"
    if tier_label == "clinician_conflict" and hits:
        return (f"Through {_people_words(hits)} · the office's own {info.conflict_word()} says "
                f"{ages.format_ranges(info.office_wide)}")
    if tier_label == "marked_not_pediatric":
        return "Marked not pediatric · ages not confirmed"
    return None


def _ages_note(info: _OfficeAges) -> Optional[str]:
    """Where seeded ages came from (`ages_note`), or None."""
    origins = [r.origin for r in info.own if r.tag_id is None and r.origin]
    if origins:
        origin = origins[0]
        if origin == "clinic_notes":
            head = "From this office's notes"
        else:
            head = "From the office's Pedi mark"
            if _status(info.office.pedi) != Status.accepted:
                head += ", since changed"
        return f"{head} · not confirmed"
    return None


def office_age_extras(
    db: Session, org_id: str, offices: list[Office], user: User,
    tiers: Optional[dict[int, Any]] = None, q: Optional[AgeQuery] = None,
) -> dict[int, dict]:
    """{office_id: {...}} with every age field `OfficeOut` carries, for a
    whole page in a fixed number of queries."""
    ids = [o.id for o in offices]
    if not ids:
        return {}
    tenant = is_tenant(db, org_id)
    own = _own_rows(db, org_id, ids)
    clinicians = load_clinician_ranges(db, org_id, ids)
    tag_ids = [r.tag_id for rows in own.values() for r in rows]
    tag_names = tag_names_for(db, org_id, tag_ids)
    tag_types = tag_types_for(db, org_id, tag_ids)
    tiers = tiers or {}

    out = {}
    for o in offices:
        info = _OfficeAges(office=o, own=own.get(o.id, []), clinicians=clinicians.get(o.id, []),
                           tag_names=tag_names, tenant=tenant)
        label = tier_name(tiers.get(o.id)) if q is not None else None
        rows = sorted(info.own, key=lambda r: (r.min_age_months, r.under_age_months is None,
                                               r.under_age_months or 0, r.tag_id or 0))
        out[o.id] = {
            "age_ranges": [_range_out(r.min_age_months, r.under_age_months,
                                      tag_names.get(r.tag_id) if r.tag_id is not None else None,
                                      r.origin or "", tag_id=r.tag_id,
                                      tag_type=tag_types.get(r.tag_id) if r.tag_id is not None else None)
                           for r in rows],
            "clinician_age_ranges": [
                {"provider_id": c["provider_id"], "full_name": c["full_name"],
                 "ranges": [_range_out(m, u) for m, u in c["ranges"]]} for c in info.clinicians],
            "ages_text": info.ages_text(),
            "ages_note": _ages_note(info),
            "age_match": label,
            "age_match_text": age_match_text(info, label, q),
        }
    return out


def office_ages_texts(db: Session, org_id: str, offices: list[Office]) -> dict[int, str]:
    """`ages_text` alone, for a page of offices (the worklist's rows)."""
    ids = [o.id for o in offices]
    if not ids:
        return {}
    tenant = is_tenant(db, org_id)
    own = _own_rows(db, org_id, ids)
    clinicians = load_clinician_ranges(db, org_id, ids)
    tag_names = tag_names_for(db, org_id, (r.tag_id for rows in own.values() for r in rows))
    return {o.id: _OfficeAges(office=o, own=own.get(o.id, []), clinicians=clinicians.get(o.id, []),
                              tag_names=tag_names, tenant=tenant).ages_text() for o in offices}


# ---------------------------------------------------------------------------
# The payload
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgePayload:
    triples: list            # [(min, under, tag_id)] checked, canonical order
    clear_all: bool


def _refuse(message: str):
    raise HTTPException(400, message)


def check_age_payload(
    db: Session, org_id: str, fields: dict, *, allow_clear: bool = True,
) -> Optional[AgePayload]:
    """The age keys of a payload or a body, checked before anything is
    written, or None when neither key is present. Every refusal is a 400 in
    plain words (never a 422, never the value).

    A program row is written by its `tag_id` alone -- `ages.validate_ranges`
    (below, through `triples`) reads only that key off each item; nothing here
    ever matches a program by name, so a client that sends
    `AgeRangeOut.tag_id` back for that row lands on the exact tag it came
    from, and any other key an item carries (a stale `program` name echoed
    back, for one) is inert."""
    has_ranges = "age_ranges" in fields
    has_flag = "age_ranges_cleared" in fields
    if not has_ranges and not has_flag:
        return None
    ranges = fields.get("age_ranges")
    clear_all = False
    if has_flag:
        if not allow_clear:
            _refuse(CLEAR_ON_CREATE)
        if fields.get("age_ranges_cleared") is not True or not has_ranges or ranges != []:
            _refuse(CLEAR_ONLY_EMPTY)
        clear_all = True
    try:
        # The editor's save paths join ranges that overlap or touch inside one set
        # first (Children under 18 plus Adults 18 and over is All ages), then the
        # strict check runs on the joined list, so its maximum of 4 is judged after
        # the join.
        joined = ages.join_ranges(ranges)
        triples = ages.validate_ranges(
            [{"min_age_months": m, "under_age_months": u, "tag_id": t} for m, u, t in joined])
    except ages.AgeRangeValidationError as e:
        _refuse(str(e))
    tag_ids = {t for _, _, t in triples if t is not None}
    if tag_ids:
        found = {tid for (tid,) in db.query(Tag.id).filter(Tag.org_id == org_id, Tag.id.in_(tag_ids))}
        if found != tag_ids:
            _refuse(UNKNOWN_PROGRAM)
    return AgePayload(triples=sorted(triples, key=lambda t: (_sort_key(t), t[2] or 0)),
                      clear_all=clear_all)


def payload_shape(triples: list) -> list[dict]:
    """The request payload's own shape, sorted: one shape for requests and
    direct edits."""
    return [{"min_age_months": m, "under_age_months": u, "tag_id": t}
            for m, u, t in sorted(triples, key=lambda t: (t[2] is not None, t[2] or 0, _sort_key(t)))]


def _sets(triples: Iterable[tuple]) -> dict[Optional[int], list[tuple]]:
    out: dict[Optional[int], list[tuple]] = {}
    for m, u, t in triples:
        out.setdefault(t, []).append((m, u))
    return {k: sorted(v, key=_sort_key) for k, v in out.items()}


def canonical_sets(triples: Iterable[tuple]) -> dict:
    return {k: v for k, v in _sets(triples).items() if v}


# ---------------------------------------------------------------------------
# The one writer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SetResult:
    changed: bool
    office_wide_changed: bool
    payload: list


def _subject_filter(subject):
    if isinstance(subject, Office):
        return AgeRange.office_id == subject.id
    return AgeRange.provider_id == subject.id


def set_age_ranges(db: Session, subject, ranges, user, clear_all: bool = False) -> SetResult:
    """Replace a subject's ranges set by set. Refuses in the core
    first; validates again; leaves every unchanged set's rows as they are
    (origin, citation fields and created_at kept); replaces each changed set
    delete-first; stamps `age_ranges` through `touch.mark_touched` with
    `office_wide`, and `age_ranges_office_wide` through the bare stamp, only
    when the untagged set read before the write differs from the new one or
    `clear_all` is set. A resend that changes no set writes, stamps and
    closes nothing. Does not commit."""
    touch.refuse_core_write(db, subject.org_id)
    payload = check_age_payload(
        db, subject.org_id,
        {"age_ranges": ranges, **({"age_ranges_cleared": True} if clear_all else {})})
    new_triples = payload.triples

    old_rows = (db.query(AgeRange)
                .filter(AgeRange.org_id == subject.org_id, _subject_filter(subject))
                .all())
    old_sets = canonical_sets((r.min_age_months, r.under_age_months, r.tag_id) for r in old_rows)
    new_sets = canonical_sets(new_triples)
    changed_keys = {k for k in set(old_sets) | set(new_sets) if old_sets.get(k) != new_sets.get(k)}
    office_wide_changed = (None in changed_keys) or clear_all

    if not changed_keys and not clear_all:
        return SetResult(changed=False, office_wide_changed=False, payload=payload_shape(new_triples))

    for key in changed_keys:
        q = db.query(AgeRange).filter(AgeRange.org_id == subject.org_id, _subject_filter(subject))
        q = q.filter(AgeRange.tag_id.is_(None) if key is None else AgeRange.tag_id == key)
        q.delete(synchronize_session=False)
    db.flush()
    subject_kw = ({"office_id": subject.id} if isinstance(subject, Office)
                  else {"provider_id": subject.id})
    for key in changed_keys:
        for m, u in new_sets.get(key, []):
            db.add(AgeRange(org_id=subject.org_id, min_age_months=m, under_age_months=u, tag_id=key,
                            source_url="", source_class="", origin="", **subject_kw))
    db.flush()
    if isinstance(subject, Office):
        db.expire(subject, ["age_ranges"])

    at = touch.now()
    touch.mark_touched(db, subject, "age_ranges", user, office_wide=office_wide_changed, at=at)
    if isinstance(subject, Office) and office_wide_changed:
        touch.stamp(subject, "age_ranges_office_wide", at=at)
    return SetResult(changed=True, office_wide_changed=office_wide_changed,
                     payload=payload_shape(new_triples))


# ---------------------------------------------------------------------------
# The Pedi mark after the seed
# ---------------------------------------------------------------------------


def check_pedi_edit(office_mark, sent) -> bool:
    """For a direct edit or an update request: True when `sent` equals the
    office's mark (the key is then dropped without a word), a 400 when it
    would change it."""
    if _status(sent) != _status(office_mark):
        raise HTTPException(400, PEDI_FROZEN)
    return True


def check_pedi_new_office(sent) -> None:
    """For a direct create or an add-office request: a yes or no is a 400; an
    unknown (every form's default) is dropped by the caller."""
    if _status(sent) in (Status.accepted, Status.declined):
        raise HTTPException(400, PEDI_FROZEN)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------


def _subject_name(db: Session, row: AgeRange) -> str:
    if row.office_id is not None:
        name = db.query(Office.provider_name).filter(
            Office.org_id == row.org_id, Office.id == row.office_id).scalar()
    else:
        name = db.query(Provider.full_name).filter(
            Provider.org_id == row.org_id, Provider.id == row.provider_id).scalar()
    return name or "one office"


def repoint_age_range_tags(db: Session, org_id: str, old_ids: Iterable[int], survivor_id: int) -> None:
    """Move every range naming an old tag to the survivor, inside the
    caller's merge transaction, before the merge deletes anything. A row
    whose bounds the survivor's set on that subject already holds folds into
    it; any other row moves; a row that would overlap a different row of the
    survivor's set refuses the whole merge with 409 before anything is
    written. The moved or folded rows' citation tokens are re-keyed to the
    survivor's program. A `tag_id` is never cleared. Does not commit."""
    old = [t for t in dict.fromkeys(old_ids) if t != survivor_id]
    wanted = set(old) | {survivor_id}
    tags = {t.id: t for t in db.query(Tag).filter(Tag.org_id == org_id, Tag.id.in_(wanted)).all()}
    if set(tags) != wanted:
        raise HTTPException(404, PROGRAM_NOT_FOUND)
    if not old:
        return
    survivor = tags[survivor_id]

    moving = (db.query(AgeRange)
              .filter(AgeRange.org_id == org_id, AgeRange.tag_id.in_(old))
              .order_by(AgeRange.id).all())
    subjects = {(r.office_id, r.provider_id) for r in moving}
    held: dict[tuple, list[tuple]] = {s: [] for s in subjects}
    for r in (db.query(AgeRange)
              .filter(AgeRange.org_id == org_id, AgeRange.tag_id == survivor_id).all()):
        key = (r.office_id, r.provider_id)
        if key in held:
            held[key].append((r.min_age_months, r.under_age_months))

    plan: list[tuple[AgeRange, str]] = []      # (row, "fold" | "move")
    for r in moving:
        key = (r.office_id, r.provider_id)
        bounds = (r.min_age_months, r.under_age_months)
        if bounds in held[key]:
            plan.append((r, "fold"))
            continue
        if any(_overlaps(bounds[0], bounds[1], m, u) for m, u in held[key]):
            raise HTTPException(
                409, f"These programs hold different ages at {_subject_name(db, r)}. Settle the ages first.")
        held[key].append(bounds)
        plan.append((r, "move"))

    for r, _action in plan:
        old_tag = tags[r.tag_id]
        old_token = ages.canonical_range_token(r.min_age_months, r.under_age_months,
                                               tag_type=old_tag.tag_type, tag_name=old_tag.name)
        new_token = ages.canonical_range_token(r.min_age_months, r.under_age_months,
                                               tag_type=survivor.tag_type, tag_name=survivor.name)
        cite = db.query(DirectorySource).filter(
            DirectorySource.org_id == org_id, DirectorySource.field == "age_range",
            DirectorySource.value == old_token,
            (DirectorySource.office_id == r.office_id) if r.office_id is not None
            else (DirectorySource.provider_id == r.provider_id))
        cite.update({DirectorySource.value: new_token}, synchronize_session=False)
    for r, action in plan:
        if action == "fold":
            db.delete(r)
    db.flush()
    for r, action in plan:
        if action == "move":
            r.tag_id = survivor_id
    db.flush()


def refuse_tag_delete(db: Session, org_id: str, tag_id: int) -> None:
    """Any code that deletes a tag calls this first: 409 while a range
    names it. The NO ACTION key (`fk_age_ranges_tag_id`) is the backstop,
    not the message."""
    n = (db.query(func.count(func.distinct(func.coalesce(AgeRange.office_id, -AgeRange.provider_id))))
         .filter(AgeRange.org_id == org_id, AgeRange.tag_id == tag_id).scalar()) or 0
    if n:
        raise HTTPException(
            409, f"This program still holds ages seen at {n} offices. Move or clear them first.")


# ---------------------------------------------------------------------------
# Saved filters
# ---------------------------------------------------------------------------

_EXACT_AGE_KEYS = {"age_from_months", "age_under_months", "patient_age"}
_BANDS = {"child", "adult"}


def _holds_exact_age(value, depth: int = 0) -> bool:
    if depth > 20:
        return True
    if isinstance(value, dict):
        for k, v in value.items():
            if k in _EXACT_AGE_KEYS:
                return True
            if k == "age_band" and v is not None and v not in _BANDS:
                return True
            if _holds_exact_age(v, depth + 1):
                return True
    elif isinstance(value, list):
        return any(_holds_exact_age(v, depth + 1) for v in value)
    return False


def refuse_exact_age_filter(filters) -> None:
    """400 in fixed words for a saved filter holding an exact age: an age
    parameter, a `patient_age`, or an `age_band` other than "child" or
    "adult" (a null band is no age at all and is kept)."""
    if _holds_exact_age(filters):
        raise HTTPException(400, SAVED_FILTER_EXACT_AGE)
