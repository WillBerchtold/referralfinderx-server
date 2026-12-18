"""Typed tag options and picks.

One rule names a value's type (`type_of`), one rule parses the wire picks
(`parse_tag_picks`), one rule matches a pick against an office (the text
substring when the type agrees, Tag links only where linked specialty search
applies), and one batched query builds the search options
(`search_tag_options`, at most 6 statements, counts closed offices in).
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from . import clinic_tags, reserved_read, vocabulary
from .models import (
    TAG_TYPES,
    Office,
    OfficeProvider,
    OfficeTag,
    Provider,
    ProviderTag,
    Subspecialty,
    Tag,
)

PICK_TYPES = ("any",) + tuple(TAG_TYPES)


TAG_MESSAGE = (
    "Each tag must read type:name, with type one of: any, subspecialty, "
    "procedure, condition, test, service."
)
TOO_MANY_MESSAGE = "Pick at most 20 tags."
MAX_PICKS = 20
MAX_NAME_LENGTH = 200


LIKE_ESCAPE = "\\"


def like_contains(value: str) -> str:
    """The `%value%` ILIKE pattern, today's rule: `%` and `_` stay
    wildcards. Only the backslash changes: Postgres reads it as the
    escape character, and a trailing one raised an error (a 500), so it
    is doubled here and every caller passes `escape=LIKE_ESCAPE`. A
    value without a backslash gives the same pattern, and the same
    results, as before."""
    return "%" + value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2) + "%"


def like_literal_contains(value: str) -> str:
    """The `%value%` pattern with the value taken as
    plain text -- `%`, `_` and the escape character itself are all escaped, so
    a typed `%` or `_` matches only itself. For the directory's free-text
    search (offices and directory_search); callers pass
    `escape=LIKE_ESCAPE`. `like_contains` above keeps the tag rule."""
    escaped = (value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
               .replace("%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_"))
    return "%" + escaped + "%"


def _norm(name: str) -> str:
    return vocabulary.normalise(name)


def _resolve(name: str, tags_by_norm: dict[str, set[str]],
             catalog_norms: set[str]) -> str | None:
    """The type rule, over already-fetched org data: the
    vocabulary's `lookup_token` kind; else the shared type of the org's
    active Tags of that normalized name; else `subspecialty` for an
    active catalog row; else None (untyped)."""
    hits = vocabulary.lookup_token(name)
    if hits:
        return hits[0].kind
    shared = tags_by_norm.get(_norm(name), set())
    if len(shared) == 1:
        return next(iter(shared))
    if _norm(name) in catalog_norms:
        return "subspecialty"
    return None


def _org_tag_data(db: Session, org_id: str):
    """The org's tag vocabulary in one place: types by normalized name
    over its active Tags, normalized names plus spellings of its active
    Subspecialty rows, the active Tags keyed by id, each active Tag's
    vocabulary key, and each (name, type)'s short form. Two queries,
    org-bound."""
    tags_by_norm: dict[str, set[str]] = {}
    active: dict[int, tuple[str, str]] = {}
    active_spelling: dict[tuple[str, str], str] = {}
    active_key: dict[int, str | None] = {}
    active_abbr: dict[tuple[str, str], str] = {}
    for (row_id, name, tag_type, vocab_key, abbreviation) in db.query(
            Tag.id, Tag.name, Tag.tag_type, Tag.vocab_key,
            Tag.abbreviation).filter(
            Tag.org_id == org_id, Tag.is_active.is_(True)).all():
        tags_by_norm.setdefault(_norm(name), set()).add(tag_type)
        active[row_id] = (_norm(name), tag_type)
        active_spelling.setdefault((_norm(name), tag_type), name)
        active_key[row_id] = vocab_key
        if abbreviation:
            active_abbr.setdefault((_norm(name), tag_type), abbreviation)
    catalog_names = [
        name for (name,) in db.query(Subspecialty.name).filter(
            Subspecialty.org_id == org_id,
            Subspecialty.is_active.is_(True)).all()
    ]
    catalog_norms = {_norm(name) for name in catalog_names}
    return (tags_by_norm, catalog_norms, catalog_names, active,
            active_spelling, active_key, active_abbr)


def type_of(db: Session, org_id: str, name: str) -> str | None:
    """The type of one value, for options and picks alike."""
    tags_by_norm, catalog_norms, _names, _active, _spell, _key, _abbr = (
        _org_tag_data(db, org_id))
    return _resolve(name, tags_by_norm, catalog_norms)


def links_apply(db: Session, org_id: str) -> bool:
    """Whether typed Tag links apply for this org -- the one place a
    per-clinic tags switch goes.

    Linked specialty search (`release1_search_applies`) or the per-clinic
    typed-tags switch an organization with links off gets
    (`clinic_tags.typed_tags_on`) -- never at the
    two callers (`scope=search` options, `tags=` picks) -- so both answers
    change together and each option's count stays what its pick returns.
    Holds the org row for the two checks (`clinic_tags.org_row`, kept for
    the session's life: the session's identity map is weak, so without a
    strong reference each check's `db.get` would re-read the row)."""
    from .specialty_links import release1_search_applies
    clinic_tags.org_row(db, org_id)
    return release1_search_applies(db, org_id) or clinic_tags.typed_tags_on(
        db, org_id)


def parse_tag_picks(values: list[str]) -> list[tuple[str, str]]:
    """[(type, name)] off the wire. Each value reads `<type>:<name>`,
    split on the FIRST `:` only, so a name may itself hold one; an
    untyped option is always sent as `any:<name>`. A refusal is a 400
    in fixed plain words, never the value."""
    picks = []
    for value in values or []:
        head, sep, tail = (value or "").partition(":")
        name = tail.strip()
        if not sep or head not in PICK_TYPES or not 1 <= len(name) <= MAX_NAME_LENGTH:
            raise HTTPException(400, TAG_MESSAGE)
        picks.append((head, name))
    if len(picks) > MAX_PICKS:
        raise HTTPException(400, TOO_MANY_MESSAGE)
    return picks


def _normalise_sql(col):
    """The SQL twin of `vocabulary.normalise`, mirroring
    `directory_search._normalise_name_sql`: lower-cased, runs of spaces
    collapsed, trimmed."""
    expr = func.lower(func.coalesce(col, ""))
    for _ in range(5):
        expr = func.replace(expr, "  ", " ")
    return func.trim(expr)


def _office_tag_match(org_id: str, norm_name: str, tag_type: str):
    """An office holding the pick through its own Tag (copy of the
    office-label `exists` shape in `directory_search`)."""
    clauses = [
        OfficeTag.org_id == org_id,
        OfficeTag.office_id == Office.id,
        Tag.org_id == OfficeTag.org_id,
        Tag.id == OfficeTag.tag_id,
        Tag.is_active.is_(True),
        _normalise_sql(Tag.name) == norm_name,
    ]
    if tag_type != "any":
        clauses.append(Tag.tag_type == tag_type)
    return exists().where(and_(*clauses))


def _person_tag_match(org_id: str, norm_name: str, tag_type: str):
    """An office holding the pick through one of its people's Tags
    (copy of the person-label `exists` shape in `directory_search`)."""
    clauses = [
        OfficeProvider.org_id == org_id,
        OfficeProvider.office_id == Office.id,
        Provider.org_id == org_id,
        Provider.id == OfficeProvider.provider_id,
        ProviderTag.org_id == org_id,
        ProviderTag.provider_id == Provider.id,
        Tag.org_id == org_id,
        Tag.id == ProviderTag.tag_id,
        Tag.is_active.is_(True),
        _normalise_sql(Tag.name) == norm_name,
    ]
    if tag_type != "any":
        clauses.append(Tag.tag_type == tag_type)
    return exists().where(and_(*clauses))


def _clause_for_pick(org_id: str, pick: tuple[str, str], widen: bool,
                     tags_by_norm, catalog_norms):
    """One pick's match over already-fetched org data: the text
    substring when the type agrees (`any` always does, so nothing
    `subspecialties=` finds today is lost), or -- where Tag links apply
    -- a Tag link of the same normalized name (of that type, unless the
    pick is `any`)."""
    tag_type, name = pick
    norm_name = _norm(name)
    text_ok = (tag_type == "any"
               or _resolve(name, tags_by_norm, catalog_norms) == tag_type)
    clauses = []
    if text_ok:
        clauses.append(Office.subspecialty.ilike(
            like_contains(name), escape=LIKE_ESCAPE))
    if widen:
        clauses.append(or_(
            _office_tag_match(org_id, norm_name, tag_type),
            _person_tag_match(org_id, norm_name, tag_type),
        ))
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return or_(*clauses)


def pick_clause(db: Session, org_id: str, pick: tuple[str, str], widen: bool):
    """One pick's match: the text substring when the type agrees (`any`
    always does, so nothing `subspecialties=` finds today is lost), or
    -- for organizations with links on only -- a Tag link of the same normalized
    name (of that type, unless the pick is `any`)."""
    return pick_clauses(db, org_id, [pick], widen)[0]


def pick_clauses(db: Session, org_id: str, picks: list[tuple[str, str]],
                 widen: bool) -> list:
    """Every pick's match clause in one go: `_org_tag_data` once, each
    pick resolved with `_resolve`. A pick with no match is None, kept in
    place so the caller can tell a refusal (fewer clauses than picks)
    from an empty pick list."""
    tags_by_norm, catalog_norms, _names, _active, _spell, _key, _abbr = (
        _org_tag_data(db, org_id))
    return [_clause_for_pick(org_id, pick, widen, tags_by_norm,
                             catalog_norms)
            for pick in picks]


def _pick_text_ids(office_texts, value: str, pick_type: str,
                   tags_by_norm, catalog_norms) -> set[int]:
    """Office ids whose subspecialty text holds the pick, under the
    pick's own text rule: `any` always reads text, a concrete type only
    when it agrees with the value's type. The needle matches the way the
    route's `ILIKE %name%` does (the SQL is today's rule and stays): `%`
    and `_` are wildcards, everything else is literal (a backslash too,
    as `like_contains` doubles it), case-insensitive, `.` crossing a line
    break as ILIKE's wildcards do; a NULL subspecialty matches nothing."""
    if pick_type != "any" and _resolve(value, tags_by_norm,
                                      catalog_norms) != pick_type:
        return set()
    needle = "".join(
        ".*" if c == "%" else "." if c == "_" else re.escape(c)
        for c in value.strip())
    text_like = re.compile(needle, re.IGNORECASE | re.DOTALL).search
    return {oid for (oid, raw) in office_texts
            if raw is not None and text_like(raw)}


def _reserved_token(token: str) -> bool:
    """A typed token the library reserves (and no
    standard tag spells) is hidden from the filter options.
    The office keeps its text; only the option goes."""
    if clinic_tags.resolve_name(token) is not None:
        return False
    if any(h.reserved for h in vocabulary.lookup_token(token)):
        return True
    # A reserved SPECIALTY spelling typed into the tag cell (old data) is hidden the same way.
    return any((e := vocabulary.entry(k)) is not None and e.reserved
               for k, _ in vocabulary.lookup("specialty", token))


def reserved_checker():
    """`_reserved_token` once per distinct token
    within one options build -- a fresh cache per build, so a vocabulary
    reload between requests is always seen."""
    seen: dict[str, bool] = {}

    def check(token: str) -> bool:
        if token not in seen:
            seen[token] = _reserved_token(token)
        return seen[token]

    return check


def search_tag_options(db: Session, org_id: str, *, tag_type: str | None = None,
                       widen: bool = False,
                       held_rows: list[dict] | None = None) -> list[dict]:
    """The `scope=search` options: text tokens typed by
    `type_of`, every active catalog row as `subspecialty`, every active
    Tag linked to an office or to a person at one --
    one option per (name, type), counts closed offices in, sorted by
    value then type. At most 6 statements, all org-bound, none per
    option. An organization with links off gets the plain values and counts with types:
    the caller passes them as `held_rows` (its own `_merged` merge, so
    the two cannot drift)."""
    tags_by_norm, catalog_norms, catalog_names, active, active_spelling, active_key, active_abbr = (
        _org_tag_data(db, org_id))
    if not widen:
        if held_rows is None:
            office_texts = db.query(Office.id, Office.subspecialty).filter(
                Office.org_id == org_id, reserved_read.shown(org_id)).all()
            held_rows = _merged_rows(office_texts, catalog_names)
        return _held_options(
            held_rows, tags_by_norm, catalog_norms, tag_type=tag_type)
    office_texts = db.query(Office.id, Office.subspecialty).filter(
        Office.org_id == org_id, reserved_read.shown(org_id)).all()
    # A hidden (reserved) office lends no option a count.
    shown_offices = select(Office.id).where(Office.org_id == org_id, reserved_read.shown(org_id))

    # An organization with links off and the typed-tags switch on gets the fold instead
    # of the linked shape below: no catalog-only options, and old text
    # spellings folded into their linked tag. The check reads the org row
    # through `clinic_tags.org_row` (held for the session's life), so no
    # local reference is needed here.
    fold = clinic_tags.tags_only(db, org_id)

    # (norm, type) -> value; first spelling met wins in the order
    # catalog, tag, text.
    values: dict[tuple[str, str | None], str] = {}
    if not fold:
        for name in catalog_names:
            values.setdefault((_norm(name), "subspecialty"), name)
    tag_offices: dict[tuple[str, str], set[int]] = {}
    office_links = select(
        OfficeTag.tag_id, OfficeTag.office_id, literal(0)).where(
        OfficeTag.org_id == org_id, OfficeTag.office_id.in_(shown_offices))
    person_links = select(
        ProviderTag.tag_id, OfficeProvider.office_id, literal(1)).join(
        OfficeProvider,
        and_(OfficeProvider.org_id == ProviderTag.org_id,
             OfficeProvider.provider_id == ProviderTag.provider_id),
    ).where(ProviderTag.org_id == org_id, OfficeProvider.office_id.in_(shown_offices))
    linked: dict[int, set[int]] = {}
    office_linked: dict[int, set[int]] = {}
    for (row_tag_id, office_id, _src) in db.execute(
            union_all(office_links, person_links)).all():
        if row_tag_id in active:
            linked.setdefault(row_tag_id, set()).add(office_id)
            if _src == 0:
                office_linked.setdefault(row_tag_id, set()).add(office_id)
    for row_id, (norm_name, kind) in active.items():
        if row_id not in linked:
            # A tag nothing links is no filter option (the
            # office pickers' plain list still names it).
            continue
        key = (norm_name, kind)
        values.setdefault(key, active_spelling[key])
        tag_offices.setdefault(key, set()).update(linked[row_id])
    reserved = reserved_checker()
    for (_office_id, raw) in office_texts:
        for token in [t.strip() for t in (raw or "").split(",") if t.strip()]:
            if reserved(token):
                continue
            values.setdefault(
                (_norm(token),
                 _resolve(token, tags_by_norm, catalog_norms)), token)
    if fold:
        _fold_spellings(values, active, active_spelling, active_key, linked,
                        office_linked, office_texts, tags_by_norm, catalog_norms)

    options = []
    for (norm_name, kind), value in values.items():
        if tag_type is not None and kind != tag_type:
            continue
        text_ids = _pick_text_ids(
            office_texts, value, kind if kind is not None else "any",
            tags_by_norm, catalog_norms)
        link_ids: set[int] = set()
        if kind is None:
            for (t_norm, _t_kind), oids in tag_offices.items():
                if t_norm == norm_name:
                    link_ids.update(oids)
        else:
            link_ids = tag_offices.get((norm_name, kind), set())
        option: dict[str, Any] = {"value": value, "count": len(text_ids | link_ids),
                  "type": kind}
        # The short form when the option has one -- the linked tag's
        # own, else the vocabulary's -- so typing "PT" finds Physical
        # Therapy. Left out when empty.
        abbr = _option_abbreviation(
            (norm_name, kind), value, active_abbr)
        if abbr:
            option["abbreviation"] = abbr
        options.append(option)
    # A same-name copy that finds no office while another type of
    # that name does is a dead duplicate (e.g. a catalog row named like a
    # linked service tag): left out. A lone zero-count option stays.
    found = {_norm(o["value"]) for o in options if o["count"]}
    options = [o for o in options
               if o["count"] or _norm(o["value"]) not in found]
    return _sort_options(options)


def _option_abbreviation(key: tuple[str, str | None], value: str,
                         active_abbr: dict[tuple[str, str], str]) -> str:
    """The short form for one `scope=search` option: its linked tag's
    `abbreviation` when set, else the vocabulary's short form for the
    value's own name, else "" (the caller leaves the key out). Reads the
    in-process vocabulary only -- no new statement."""
    norm_name, kind = key
    if kind is not None:
        abbr = active_abbr.get((norm_name, kind))
        if abbr:
            return abbr
        resolved = clinic_tags.resolve_name(value)
        if resolved is not None:
            entry = vocabulary.entry(resolved[2])
            if entry is not None and entry.abbreviation:
                return entry.abbreviation
    return ""


def _whole_token_holders(office_texts, spelling: str) -> set[int]:
    """Office ids holding `spelling` as a whole comma-separated token -- the
    `directory_search._token_probe` rule, in Python over rows already fetched:
    comma-split, `vocabulary.normalise` each, equal to `normalise(spelling)`
    (never ILIKE, so a `Sleep Study` office is not a holder of `Sleep`).
    Closed offices count: they hold the token too."""
    want = _norm(spelling)
    holders = set()
    for office_id, raw in office_texts:
        for token in (raw or "").split(","):
            if token.strip() and _norm(token) == want:
                holders.add(office_id)
                break
    return holders


def _fold_spellings(values, active, active_spelling, active_key, linked,
                    office_linked, office_texts, tags_by_norm,
                    catalog_norms) -> None:
    """The fold for an organization with links off and the switch on, over rows already
    fetched (no new statement): a text spelling S whose (normalized, type)
    key is not itself a linked tag's key is left out when its target tag T
    exists and is linked -- T is the linked tag whose `vocab_key` equals
    `clinic_tags.resolve_name(S)`'s key (the first non-reserved vocabulary
    hit of a tag kind) -- and every whole-token holder of S is in T's
    pick result (T's office-tag links plus the text ILIKE of T's own name
    when T's type agrees). Otherwise S stays as the linked search builds it."""
    linked_keys = {active[row_id] for row_id in linked}
    by_vocab_key: dict[str, int] = {}
    for row_id in linked:
        vocab_key = active_key.get(row_id)
        if vocab_key is not None:
            by_vocab_key.setdefault(vocab_key, row_id)
    drop = []
    for (norm_name, kind), spelling in values.items():
        if kind is None or (norm_name, kind) in linked_keys:
            continue
        resolved = clinic_tags.resolve_name(spelling)
        target = by_vocab_key.get(resolved[2]) if resolved is not None else None
        if target is None:
            continue
        holders = _whole_token_holders(office_texts, spelling)
        tag_norm, tag_kind = active[target]
        pick = set(office_linked.get(target, ())) | _pick_text_ids(
            office_texts, active_spelling[(tag_norm, tag_kind)], tag_kind,
            tags_by_norm, catalog_norms)
        if holders and holders <= pick:
            drop.append((norm_name, kind))
    for key in drop:
        del values[key]


def _merged_rows(office_texts, catalog_names) -> list[dict]:
    """The plain merge for a direct caller with no rows of its own: the
    same values and counts `routers/specialties` `_merged` builds (the
    loop copies its overwrite order so the two stay the same)."""
    counts: Counter = Counter()
    for (_office_id, raw) in office_texts:
        counts.update(
            [t.strip() for t in (raw or "").split(",") if t.strip()])
    merged: dict[str, dict] = {}
    for value, n in counts.items():
        merged[value.lower()] = {"value": value, "count": n}
    # `_merged` keys the catalog on the plain lower-case name, not the
    # normalized one: mirrored exactly so the two stay the same.
    catalog = {name.lower(): name for name in catalog_names}
    for key, name in catalog.items():
        if key not in merged:
            merged[key] = {"value": name, "count": 0}
    return sorted(merged.values(), key=lambda r: r["value"].lower())


def _held_options(held_rows, tags_by_norm, catalog_norms,
                  tag_type: str | None = None) -> list[dict]:
    """The plain values and counts, each typed by `type_of`: no tag-link
    options. `held_rows` is the caller's `_merged` merge, so this only
    adds the type, filters on `tag_type`, and sorts."""
    options = []
    reserved = reserved_checker()
    for row in held_rows:
        if _norm(row["value"]) not in catalog_norms and reserved(row["value"]):
            continue
        kind = _resolve(row["value"], tags_by_norm, catalog_norms)
        if tag_type is not None and kind != tag_type:
            continue
        options.append({"value": row["value"], "count": row["count"],
                        "type": kind})
    return _sort_options(options)


def _sort_options(options: list[dict]) -> list[dict]:
    """By value (case-insensitive), then type in `TAG_TYPES` order,
    untyped last."""
    order = {name: i for i, name in enumerate(TAG_TYPES)}
    options.sort(key=lambda o: (o["value"].lower(),
                                order.get(o["type"], len(order))))
    return options
