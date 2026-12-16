"""Normalize-on-save: office saves speak the vocabulary (beside `phone.canonicalize_fields`).

A known spelling becomes the canonical name, the office's specialty links
and subspecialty/tag links follow, and a request can name several
specialties. Two phases, like the phone rule: `normalize_office_fields`
rewrites a fields dict (finding or creating NON-reserved canonical catalog
rows by key, nothing else written); `apply_office_vocabulary` writes the
links for one office. Callers run both inside the existing
`release1_search_applies` check -- an organization with `specialty_links` off keeps the plain behavior.
`kept_terms` is the empty keep list.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import specialty_links, vocabulary
from .models import (
    OfficeSubspecialty,
    OfficeTag,
    Specialty,
    Subspecialty,
    Tag,
)
from .schemas import clean_specialties
from .unique_clash import TAG_KEYS, insert_or_refind, refind_tag

#: The new payload/body key naming the whole specialty list, first = main.
SPECIALTIES_KEY = "specialties"

#: 400 in plain words when both the single specialty and the list are sent
#: and they disagree on the main. Names only the key,
#: never a typed value.
MAIN_FIRST_MESSAGE = "The main specialty must be the first in the list."


@dataclass
class Normalized:
    """A fields dict rewritten to canonicals, with its link plan."""

    fields: dict
    #: Resolved main-first catalog ids when the request named `specialties`;
    #: None when it did not (an old build's single `specialty`).
    specialty_ids: Optional[list[int]] = None
    #: The resolved main catalog id when the request named `specialties`:
    #: the first name's row, or None when the first name yields no id
    #: (unknown or reserved) -- then the text stays typed, `specialty_id`
    #: stays null with no main link, and the later ids link non-main.
    specialty_main_id: Optional[int] = None
    #: Old build: the one `specialty` name (canonical when known).
    main_only: Optional[str] = None
    #: Old build naming a vocabulary name with two or more keyless
    #: same-name rows: the text stays typed, the main link is cleared like
    #: an unknown name with no row, and no link is added (the backfill
    #: links nothing until the rows are merged).
    main_duplicate: bool = False
    #: Old build typing a joint ("PT/OT"): the further ids to append.
    appended_ids: list[int] = field(default_factory=list)
    #: The subspecialty cell, token by token: `(token, entry)`; `entry` is
    #: None for a kept, unknown or reserved token.
    tokens: list[tuple[str, Optional["vocabulary.Entry"]]] = field(default_factory=list)
    #: Kept as typed: `[{"field": ..., "value": ...}]`.
    unknown: list[dict] = field(default_factory=list)
    #: Reserved canonicals, kept as typed, never linked, never created.
    reserved: list[dict] = field(default_factory=list)
    #: The office's subspecialty cell before this write (the callers set it
    #: from the office; None for a new office). Tag deletion is scoped to it:
    #: only a link whose tag matches a gone previous token goes.
    previous_subspecialty: Optional[str] = None


def kept_terms(db: Session, org_id: str) -> set[str]:
    """Spellings this organization keeps as typed (none today)."""
    return set()


def validate_specialties(value) -> Optional[list[str]]:
    """The cleaned `specialties` list -- the one rule in
    `schemas.clean_specialties`, shared so the two can never drift."""
    return clean_specialties(value)


def check_specialties_pair(specialty, specialties: Optional[list]) -> None:
    """Both `specialty` and `specialties` sent with the single name
    disagreeing with the list's first name answers 400 (ValueError here;
    the callers translate)."""
    if isinstance(specialty, str) and specialties is not None:
        first = specialties[0] if specialties else ""
        if vocabulary.normalise(specialty) != vocabulary.normalise(first):
            raise ValueError(MAIN_FIRST_MESSAGE)


#: The office fields whose save keys or creates the clinic's catalog rows (`normalize_office_fields`).
_CATALOG_FIELDS = frozenset({"specialty", "subspecialty", SPECIALTIES_KEY})


def names_catalog_field(value) -> bool:
    """Whether `value` -- an office body's field names, or a change request's payload (its `sites` and any
    `specialty.<i>` key included) -- names a field whose save keys or creates catalog rows. Such a save takes
    the clinic's list lock (`snapshots.lock_clinic_list`) first, so it never interleaves an Undo; a save
    that names none never reaches the catalog and does not wait on the lock."""
    if isinstance(value, dict):
        return any(str(k).split(".")[0] in _CATALOG_FIELDS or names_catalog_field(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(isinstance(v, str) and v.split(".")[0] in _CATALOG_FIELDS or names_catalog_field(v)
                   for v in value)
    return False


def _specialty_by_key(db: Session, org_id: str, key: str) -> Optional[Specialty]:
    return db.query(Specialty).filter(
        Specialty.org_id == org_id, Specialty.vocab_key == key).first()


def _key_or_create_specialty(
        db: Session, org_id: str, key: str, canonical: str) -> Optional[Specialty]:
    """The org's catalog row for `key`: found by key, else the one keyless
    same-name row (then keyed), else created `name=canonical`. Two or more
    keyless same-name rows answer None -- the backfill keys and links
    nothing until they are merged, so neither does this path. Never called
    for a reserved entry."""
    found = _specialty_by_key(db, org_id, key)
    if found is not None:
        return found
    same = db.query(Specialty).filter(
        Specialty.org_id == org_id,
        func.lower(Specialty.name) == canonical.lower(),
        Specialty.vocab_key.is_(None),
    ).order_by(Specialty.is_active.desc(), Specialty.id).all()
    if len(same) == 1:
        same[0].vocab_key = key
        db.flush()
        return same[0]
    if not same:
        # A concurrent save may create the same key first.
        return insert_or_refind(db, Specialty(org_id=org_id, name=canonical, vocab_key=key),
                                "uq_specialties_org_vocab_key", lambda: _specialty_by_key(db, org_id, key))
    return None


def _resolve_specialty_name(
        db: Session, org_id: str, name: str, field_name: str,
        unknown: list[dict], reserved: list[dict],
        use_row_name: bool = False) -> tuple[str, list[int], bool]:
    """`(rewritten name, catalog ids, unlinked duplicate)` for one specialty
    spelling: the clinic's own catalog row by key (found, keyed, or created
    -- never for a reserved entry, kept as typed with no link and listed in
    `reserved`), so a steward's rename or merge survivor wins over the
    vocabulary's spelling; a joint expands in order; an unknown name is never
    created -- linked only when the org already holds that name, and always
    listed in `unknown`. A vocabulary name with two or more keyless
    same-name rows links nothing (like the backfill) and is listed in
    `unknown`; `unlinked duplicate` is true when it linked nothing for that
    reason. `use_row_name` (the `specialties` list path only) saves a name
    resolved through `resolve_specialty` with the row's own `name`; the old
    single-field path keeps text as typed."""
    hits = vocabulary.lookup("specialty", name)
    if hits:
        # The rewrite is the first usable (non-reserved) row's own name.
        ids: list[int] = []
        rewritten: Optional[str] = None
        duplicate = False
        for key, canonical in hits:
            entry = vocabulary.entry(key)
            if entry is not None and entry.reserved:
                continue
            row = _key_or_create_specialty(db, org_id, key, canonical)
            if row is None:
                duplicate = True
                continue
            if row.id not in ids:
                ids.append(row.id)
            if rewritten is None:
                rewritten = row.name
        if not ids:
            # The whole name yielded nothing: a duplicate flags unknown
            # (kept typed, reviewed like one), any other miss is reserved.
            if duplicate:
                unknown.append({"field": field_name, "value": name.strip()})
            else:
                reserved.append({"field": field_name, "value": name.strip()})
            return name.strip(), [], duplicate
        return rewritten if rewritten is not None else name.strip(), ids, False
    existing = specialty_links.resolve_specialty(db, org_id, name)
    unknown.append({"field": field_name, "value": name.strip()})
    if existing is None:
        return name.strip(), [], False
    if use_row_name:
        return existing.name, [existing.id], False
    return name.strip(), [existing.id], False


def _split_cell(raw: str) -> list[str]:
    return [t.strip() for t in (raw or "").split(",") if t.strip()]


def normalize_office_fields(db: Session, org_id: str, fields: dict) -> Normalized:
    """Rewrite `fields`' `specialty` / `specialties` / `subspecialty` to
    canonicals, resolving catalog rows as `_resolve_specialty_name` does
    (finding or creating NON-reserved rows by key; nothing else written).
    Raises ValueError in plain words when the list shape or the main-first
    rule is refused -- the callers answer 400."""
    out = dict(fields)
    unknown: list[dict] = []
    reserved: list[dict] = []
    specialty_ids: Optional[list[int]] = None
    specialty_main_id: Optional[int] = None
    main_only: Optional[str] = None
    main_duplicate: bool = False
    appended_ids: list[int] = []
    tokens: list[tuple[str, Optional["vocabulary.Entry"]]] = []

    raw_specialty = fields.get("specialty")
    raw_specialties = fields.get(SPECIALTIES_KEY)
    cleaned: Optional[list[str]] = None
    if raw_specialties is not None:
        cleaned = validate_specialties(raw_specialties)
    check_specialties_pair(raw_specialty, cleaned)

    if cleaned is not None:
        ids: list[int] = []
        rewritten: list[str] = []
        first_ids: Optional[list[int]] = None
        for name in cleaned:
            text, part_ids, _dup = _resolve_specialty_name(
                db, org_id, name, SPECIALTIES_KEY, unknown, reserved,
                use_row_name=True)
            rewritten.append(text)
            if first_ids is None:
                first_ids = list(part_ids)
            for sid in part_ids:
                if sid not in ids:
                    ids.append(sid)
        specialty_ids = ids
        # The first name is the main: only its row mains the links. When it
        # yields no id the text stays typed with no main link; later names
        # that resolve link non-main.
        specialty_main_id = first_ids[0] if first_ids else None
        out[SPECIALTIES_KEY] = rewritten
        out["specialty"] = rewritten[0] if rewritten else ""
    elif isinstance(raw_specialty, str):
        if not raw_specialty.strip():
            main_only = ""
            out["specialty"] = ""
        else:
            text, ids, dup = _resolve_specialty_name(
                db, org_id, raw_specialty, "specialty", unknown, reserved)
            out["specialty"] = text
            main_only = text
            main_duplicate = dup
            appended_ids = ids[1:]

    raw_sub = fields.get("subspecialty")
    if isinstance(raw_sub, str):
        kept = {vocabulary.normalise(k) for k in kept_terms(db, org_id)}
        rewritten_tokens: list[str] = []
        seen: set[str] = set()
        for token in _split_cell(raw_sub):
            if vocabulary.normalise(token) in kept:
                tokens.append((token, None))
                rewritten_tokens.append(token)
                continue
            hits = vocabulary.lookup_token(token)
            if hits:
                entry = hits[0]
                tokens.append((token, entry))
                # A reserved name is kept as typed, never rewritten.
                # A name with two or more keyless same-name rows is kept
                # as typed too: nothing is created or linked for it until
                # the rows are merged, like the backfill.
                if entry.reserved:
                    rewritten_tokens.append(token)
                    reserved.append({"field": "subspecialty", "value": token})
                elif _duplicate_keyless(db, org_id, entry):
                    rewritten_tokens.append(token)
                    unknown.append({"field": "subspecialty", "value": token})
                else:
                    rewritten_tokens.append(entry.canonical)
            else:
                tokens.append((token, None))
                rewritten_tokens.append(token)
                unknown.append({"field": "subspecialty", "value": token})
        deduped: list[str] = []
        for text in rewritten_tokens:
            if vocabulary.normalise(text) not in seen:
                seen.add(vocabulary.normalise(text))
                deduped.append(text)
        out["subspecialty"] = ", ".join(deduped)

    return Normalized(
        fields=out, specialty_ids=specialty_ids,
        specialty_main_id=specialty_main_id if cleaned is not None else None,
        main_only=main_only, main_duplicate=main_duplicate,
        appended_ids=appended_ids, tokens=tokens, unknown=unknown,
        reserved=reserved)


def _subspecialty_by_key(db: Session, org_id: str, key: str) -> Optional[Subspecialty]:
    return db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id, Subspecialty.vocab_key == key).first()


def _parent_specialty_id(db: Session, org_id: str, entry: "vocabulary.Entry") -> Optional[int]:
    if not entry.parents:
        return None
    row = _specialty_by_key(db, org_id, entry.parents[0])
    return row.id if row is not None else None


def _key_or_create_subspecialty(
        db: Session, org_id: str, entry: "vocabulary.Entry") -> Optional[Subspecialty]:
    """The org's subspecialty catalog row for `entry.key`: found by key, else
    the one keyless same-name row (then keyed), else created with
    `specialty_id` = the org's row for the entry's main parent key (else
    null). Two or more keyless same-name rows answer None -- like the
    backfill, nothing is created or linked until they are merged. Never
    called for a reserved entry."""
    found = _subspecialty_by_key(db, org_id, entry.key)
    if found is not None:
        return found
    same = db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id,
        func.lower(Subspecialty.name) == entry.canonical.lower(),
        Subspecialty.vocab_key.is_(None),
    ).order_by(Subspecialty.is_active.desc(), Subspecialty.id).all()
    if len(same) == 1:
        same[0].vocab_key = entry.key
        db.flush()
        return same[0]
    if not same:
        row = Subspecialty(
            org_id=org_id, name=entry.canonical, vocab_key=entry.key,
            specialty_id=_parent_specialty_id(db, org_id, entry))
        # A concurrent save may create the same key first.
        return insert_or_refind(db, row, "uq_subspecialties_org_vocab_key",
                                lambda: _subspecialty_by_key(db, org_id, entry.key))
    return None


def _duplicate_keyless(db: Session, org_id: str, entry: "vocabulary.Entry") -> bool:
    """Whether `entry`'s catalog has two or more keyless same-name rows in
    `org_id` (the backfill's merge-first shape): the save then creates and
    links nothing for the token, like the backfill."""
    if entry.kind == "subspecialty":
        if _subspecialty_by_key(db, org_id, entry.key) is not None:
            return False
        return db.query(Subspecialty).filter(
            Subspecialty.org_id == org_id,
            func.lower(Subspecialty.name) == entry.canonical.lower(),
            Subspecialty.vocab_key.is_(None),
        ).count() >= 2
    if db.query(Tag).filter(
            Tag.org_id == org_id, Tag.vocab_key == entry.key).first() is not None:
        return False
    return db.query(Tag).filter(
        Tag.org_id == org_id, Tag.tag_type == entry.kind,
        func.lower(Tag.name) == entry.canonical.lower(),
        Tag.vocab_key.is_(None),
    ).count() >= 2


def _same_name_subspecialty(db: Session, org_id: str, token: str) -> Optional[Subspecialty]:
    return db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id,
        func.lower(Subspecialty.name) == token.strip().lower(),
    ).order_by(Subspecialty.is_active.desc(), Subspecialty.id).first()


def _find_or_create_tag(
        db: Session, org_id: str, entry: "vocabulary.Entry",
        sub_row_id: Optional[int]) -> Optional[Tag]:
    """The org's tag for `entry.key` (`tag_type` = kind; a subspecialty tag's
    `subspecialty_id` = the catalog row of the same key). Two or more
    keyless same-name rows answer None -- like the backfill, nothing is
    created or linked until they are merged. Never called for a reserved
    entry."""
    tag = db.query(Tag).filter(
        Tag.org_id == org_id, Tag.vocab_key == entry.key).first()
    if tag is None:
        same = db.query(Tag).filter(
            Tag.org_id == org_id, Tag.tag_type == entry.kind,
            func.lower(Tag.name) == entry.canonical.lower(),
        ).order_by(Tag.id).all()
        if len([t for t in same if t.vocab_key is None]) >= 2:
            return None
        if len(same) == 1 and same[0].vocab_key is None:
            tag = same[0]
            tag.vocab_key = entry.key
        elif same:
            tag = same[0]
        else:
            tag = Tag(org_id=org_id, tag_type=entry.kind,
                      name=entry.canonical, vocab_key=entry.key,
                      abbreviation=entry.abbreviation or "")
            # A concurrent save may create the same tag first.
            tag = insert_or_refind(db, tag, TAG_KEYS, lambda: refind_tag(db, org_id, entry.key, entry.kind,
                                                                         entry.canonical))
    if entry.kind == "subspecialty" and sub_row_id is not None:
        tag.subspecialty_id = sub_row_id
    db.flush()
    return tag


def _previous_cell_keys_and_names(n: Normalized) -> tuple[set[str], set[str]]:
    """The previous subspecialty cell's token keys and normalized names --
    what tag deletion is scoped to."""
    keys: set[str] = set()
    names: set[str] = set()
    for token in _split_cell(n.previous_subspecialty or ""):
        names.add(vocabulary.normalise(token))
        for entry in vocabulary.lookup_token(token):
            keys.add(entry.key)
    return keys, names


def _apply_subspecialty(db: Session, org_id: str, office, n: Normalized) -> None:
    """Rebuild `OfficeSubspecialty` from the cell and `OfficeTag` from the
    mapped tokens. Only clinic-made `OfficeTag` rows (`source_url == ''` and
    `source_class == ''`) are deleted, and only when their tag matches (by
    `vocab_key` or normalized name) a token of the previous cell that is
    missing from the new cell; a harvest or copied tag link with a source,
    and a tag that was never in the cell, are never touched."""
    wanted_subs: set[int] = set()
    wanted_tags: set[int] = set()
    mapped_keys: set[str] = set()
    # The office's existing subspecialty names: a word with two or more
    # keyless same-name rows keeps the links whose name matches the word.
    kept_names: dict[int, str] = {}
    kept_ids = [
        link.subspecialty_id for link in db.query(OfficeSubspecialty).filter(
            OfficeSubspecialty.office_id == office.id).all()]
    if kept_ids:
        kept_names = {
            row.id: row.name for row in db.query(Subspecialty).filter(
                Subspecialty.org_id == org_id,
                Subspecialty.id.in_(kept_ids)).all()}
    for token, entry in n.tokens:
        if entry is not None and not entry.reserved:
            mapped_keys.add(entry.key)
            if _duplicate_keyless(db, org_id, entry):
                # Merge-first rows: nothing is created or linked for the
                # token (its text stays as typed); the office's existing
                # links whose name matches the word or its canonical name
                # survive.
                word = vocabulary.normalise(token)
                canon = vocabulary.normalise(entry.canonical)
                for sid, sname in kept_names.items():
                    if vocabulary.normalise(sname) in (word, canon):
                        wanted_subs.add(sid)
                continue
            if entry.kind == "subspecialty":
                row = _key_or_create_subspecialty(db, org_id, entry)
                if row is None:
                    continue
                wanted_subs.add(row.id)
                tag = _find_or_create_tag(db, org_id, entry, row.id)
                if tag is not None:
                    wanted_tags.add(tag.id)
            else:
                tag = _find_or_create_tag(db, org_id, entry, None)
                if tag is not None:
                    wanted_tags.add(tag.id)
        else:
            # Unknown or kept token (a kept token takes this same link path;
            # it is only the rewrite and the unknown flag it skips): the
            # org's existing same-name row only, never created. A reserved
            # token takes no link and no tag.
            if entry is None:
                row = _same_name_subspecialty(db, org_id, token)
                if row is not None:
                    wanted_subs.add(row.id)

    existing_subs = db.query(OfficeSubspecialty).filter(
        OfficeSubspecialty.office_id == office.id).all()
    for link in existing_subs:
        if link.subspecialty_id not in wanted_subs:
            db.delete(link)
    have_subs = {link.subspecialty_id for link in existing_subs}
    for sid in wanted_subs - have_subs:
        db.add(OfficeSubspecialty(office_id=office.id, subspecialty_id=sid))
    db.flush()

    current_norms = {vocabulary.normalise(token) for token, _ in n.tokens}
    current_norms |= {
        vocabulary.normalise(t) for t in _split_cell(n.fields.get("subspecialty", ""))}
    new_keys = {entry.key for _, entry in n.tokens if entry is not None}
    prev_keys, prev_names = _previous_cell_keys_and_names(n)
    existing_tags = db.query(OfficeTag).filter(
        OfficeTag.org_id == org_id, OfficeTag.office_id == office.id).all()
    tag_by_id = {}
    if existing_tags:
        tag_by_id = {
            tag.id: tag for tag in db.query(Tag).filter(
                Tag.org_id == org_id,
                Tag.id.in_([link.tag_id for link in existing_tags])).all()}
    for link in existing_tags:
        if link.tag_id in wanted_tags:
            continue
        if link.source_url != "" or link.source_class != "":
            continue
        tag = tag_by_id.get(link.tag_id)
        if tag is None:
            continue
        # Gone from the cell: matched a previous token (by key or name)
        # that the new cell no longer holds. Anything else -- a tag that
        # was never in the cell -- survives.
        matches_prev = (
            (tag.vocab_key is not None and tag.vocab_key in prev_keys)
            or vocabulary.normalise(tag.name) in prev_names)
        still_here = (
            (tag.vocab_key is not None and tag.vocab_key in new_keys)
            or vocabulary.normalise(tag.name) in current_norms)
        if not matches_prev or still_here:
            continue
        db.delete(link)
    have_tags = {link.tag_id for link in existing_tags}
    for tid in wanted_tags - have_tags:
        db.add(OfficeTag(org_id=org_id, office_id=office.id, tag_id=tid))
    db.flush()


def _specialty_state(db: Session, org_id: str, office) -> tuple:
    """The office's live specialty links (main first), text and main id --
    what decides whether a save changed anything."""
    return (
        [link.specialty_id for link in specialty_links.links_for(db, org_id, office)],
        getattr(office, "specialty", None),
        getattr(office, "specialty_id", None),
    )


def _tag_state(db: Session, org_id: str, office) -> tuple:
    """The office's live subspecialty and tag link sets -- what decides
    whether a save changed anything."""
    subs = sorted(
        link.subspecialty_id for link in db.query(OfficeSubspecialty).filter(
            OfficeSubspecialty.office_id == office.id).all())
    tags = sorted(
        link.tag_id for link in db.query(OfficeTag).filter(
            OfficeTag.org_id == org_id, OfficeTag.office_id == office.id).all())
    return (subs, tags)


def apply_office_vocabulary(db: Session, org_id: str, office, n: Normalized) -> set[str]:
    """Write the office's links for `n` (the office must belong to `org_id`;
    flushed when it has no id yet). Returns the touch keys actually changed:
    `specialties` only when the live links or main text moved, `tags` only
    when the subspecialty or tag link sets moved -- an unchanged resend
    stamps nothing, so the field stays open to harvest upkeep."""
    if office.id is None:
        db.flush()
    touched: set[str] = set()
    reserved_fields = {item["field"] for item in n.reserved}
    if n.specialty_ids is not None:
        before = _specialty_state(db, org_id, office)
        ids = list(n.specialty_ids)
        # The main is the first name's row only: None when the first name
        # yields no id, so the typed text stays with no main link and the
        # later ids link non-main.
        main_id = n.specialty_main_id
        specialty_links.set_specialty_ids(db, org_id, office, ids, main_id=main_id)
        # The main column follows the main link; the text is the rewritten
        # main (the row's own name when known, typed otherwise).
        office.specialty = n.fields.get("specialty", "")
        if _specialty_state(db, org_id, office) != before:
            touched.add("specialties")
    elif n.main_only is not None and "specialty" in reserved_fields:
        # Reserved canonical: kept as typed, never linked -- not even when
        # the org already holds that name. The main link is cleared like an
        # unknown name with no row; every other link is kept.
        before = _specialty_state(db, org_id, office)
        specialty_links.set_main_specialty(db, org_id, office, "")
        office.specialty = n.fields.get("specialty", "")
        if _specialty_state(db, org_id, office) != before:
            touched.add("specialties")
    elif n.main_only is not None:
        # Old builds: only `specialty` -- the main is replaced, every other
        # link (a harvest-found one included) is kept.
        before = _specialty_state(db, org_id, office)
        if n.main_duplicate:
            # Ambiguous catalog rows: the typed text stays, the main link
            # is cleared like an unknown name with no row, and no link is
            # added -- every other link is kept.
            specialty_links.set_main_specialty(db, org_id, office, "")
            office.specialty = n.fields.get("specialty", n.main_only)
        else:
            specialty_links.set_main_specialty(
                db, org_id, office, n.fields.get("specialty", n.main_only))
            for sid in n.appended_ids:
                specialty_links.add_specialty_id(db, org_id, office, sid)
        if _specialty_state(db, org_id, office) != before:
            touched.add("specialties")
    if "subspecialty" in n.fields:
        before_tags = _tag_state(db, org_id, office)
        _apply_subspecialty(db, org_id, office, n)
        if _tag_state(db, org_id, office) != before_tags:
            touched.add("tags")
    return touched


# ---------------------------------------------------------------------------
# Office writes take standard specialty names.
# A NEW name that is neither on the standard list nor a keyed catalog row of
# this clinic is refused with 400 `unknown_specialty`, naming the field only
# (never the typed text). A name every target office already holds passes
# unchanged. Approval is not checked: a request submitted earlier
# approves as it always did. A status for a HIDDEN insurance plan
# is refused with 400 `hidden_plan` unless every target office already has an
# answer for that plan (then the plain behavior is kept).
# ---------------------------------------------------------------------------

UNKNOWN_SPECIALTY = "unknown_specialty"
HIDDEN_PLAN = "hidden_plan"


def is_standard_specialty(db: Session, org_id: str, name: str) -> bool:
    """On the standard list: a vocabulary spelling (a joint or a reserved
    name included -- the save path already handles both), or this clinic's
    catalog row carrying a vocabulary key (a steward's rename of one)."""
    if vocabulary.lookup("specialty", name):
        return True
    row = specialty_links.resolve_specialty(db, org_id, name)
    return row is not None and row.vocab_key is not None


def _held_specialty_names(db: Session, org_id: str, office) -> set[str]:
    """The office's specialty text and its live linked rows' names."""
    held = {vocabulary.normalise(office.specialty or "")}
    ids = [link.specialty_id for link in specialty_links.links_for(db, org_id, office)]
    if ids:
        held.update(vocabulary.normalise(name) for (name,) in db.query(Specialty.name).filter(
            Specialty.org_id == org_id, Specialty.id.in_(ids)).all())
    held.discard("")
    return held


def refuse_new_unknown_specialties(db: Session, org_id: str, fields: dict, offices) -> None:
    """400 `unknown_specialty` for the first `specialty` / `specialties` name
    that is not standard and not held by every office in `offices` (empty
    for a new office: nothing is held). Shapes are left to the callers'
    own checks: a non-string name is skipped here. Then the subspecialty
    cell, by the same rule (`refuse_new_unknown_subspecialties`)."""
    offices = list(offices or [])
    sent: list[tuple[str, str]] = []
    if isinstance(fields.get("specialty"), str):
        sent.append(("specialty", fields["specialty"]))
    listed = fields.get(SPECIALTIES_KEY)
    if isinstance(listed, list):
        sent.extend((SPECIALTIES_KEY, n) for n in listed if isinstance(n, str))
    held_sets = None
    for field_name, name in sent:
        norm = vocabulary.normalise(name)
        if not norm or is_standard_specialty(db, org_id, name):
            continue
        if held_sets is None:
            held_sets = [_held_specialty_names(db, org_id, o) for o in offices]
        if held_sets and all(norm in held for held in held_sets):
            continue
        from fastapi import HTTPException  # local: this module stays importable without the web layer
        raise HTTPException(400, {"code": UNKNOWN_SPECIALTY, "field": field_name})
    refuse_new_unknown_subspecialties(db, org_id, fields, offices)


UNKNOWN_SUBSPECIALTY = "unknown_subspecialty"


def is_standard_subspecialty(db: Session, org_id: str, token: str) -> bool:
    """On the standard list: a vocabulary spelling of any tag kind, or
    this clinic's subspecialty row carrying a vocabulary key."""
    if vocabulary.lookup_token(token) or vocabulary.load().token_known(token):
        return True
    row = _same_name_subspecialty(db, org_id, token)
    return row is not None and row.vocab_key is not None


def _held_subspecialty_tokens(db: Session, org_id: str, office) -> set[str]:
    """The office's subspecialty cell tokens and its linked rows' names."""
    held = {vocabulary.normalise(t) for t in _split_cell(office.subspecialty or "")}
    ids = [link.subspecialty_id for link in db.query(OfficeSubspecialty).filter(
        OfficeSubspecialty.office_id == office.id).all()]
    if ids:
        held.update(vocabulary.normalise(name) for (name,) in db.query(Subspecialty.name).filter(
            Subspecialty.org_id == org_id, Subspecialty.id.in_(ids)).all())
    held.discard("")
    return held


def refuse_new_unknown_subspecialties(db: Session, org_id: str, fields: dict, offices) -> None:
    """The same rule for the subspecialty cell: 400 `unknown_subspecialty` (field only)
    for a token that is not standard and not held by every office in
    `offices` (none for a new office)."""
    raw = fields.get("subspecialty")
    if not isinstance(raw, str):
        return
    offices = list(offices or [])
    held_sets = None
    kept = None
    for token in _split_cell(raw):
        if is_standard_subspecialty(db, org_id, token):
            continue
        if kept is None:
            kept = {vocabulary.normalise(k) for k in kept_terms(db, org_id)}
        if vocabulary.normalise(token) in kept:
            continue  # the clinic's own keep list (kept as typed by design)
        if held_sets is None:
            held_sets = [_held_subspecialty_tokens(db, org_id, o) for o in offices]
        if held_sets and all(vocabulary.normalise(token) in held for held in held_sets):
            continue
        from fastapi import HTTPException
        raise HTTPException(400, {"code": UNKNOWN_SUBSPECIALTY, "field": "subspecialty"})


def refuse_hidden_plans(db: Session, org_id: str, plan_names, office_ids) -> None:
    """400 `hidden_plan` when a named plan is hidden and not every office in
    `office_ids` (none for a new office) already has an answer for it. An
    unknown name is left to the callers' own refusal."""
    from .models import InsurancePlan, OfficeInsuranceStatus

    names = [n for n in (plan_names or []) if isinstance(n, str)]
    if not names:
        return
    hidden = db.query(InsurancePlan.id).filter(
        InsurancePlan.org_id == org_id, InsurancePlan.name.in_(names),
        InsurancePlan.hidden.is_(True)).all()
    ids = list(dict.fromkeys(office_ids or []))
    for (plan_id,) in hidden:
        answered = db.query(OfficeInsuranceStatus.office_id).filter(
            OfficeInsuranceStatus.plan_id == plan_id,
            OfficeInsuranceStatus.office_id.in_(ids)).distinct().count() if ids else 0
        if not ids or answered < len(ids):
            from fastapi import HTTPException
            raise HTTPException(400, {"code": HIDDEN_PLAN, "field": "insurance"})
