"""The per-clinic typed-tags switch: one column `organizations.typed_tags`,
read by two decision points (`tag_search.links_apply`, `/me`).

Reads only; `resolve_token` flushes when it creates, never commits. The only
name normalizer anywhere here is `vocabulary.normalise`.
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import specialty_links, vocabulary
from .models import OfficeSubspecialty, OfficeTag, Organization, Subspecialty, Tag
from .unique_clash import TAG_KEYS, insert_or_refind, refind_tag


def org_row(db: Session, org_id: str):
    """The org's `Organization` row, read once per session: `db.get` the
    first time, then a strong reference in `db.info` (the session's
    identity map is weak, so without it each decision point's `db.get` would
    re-read the row -- one statement each). The cached object is used only while
    it is still in the session, otherwise it is re-read. Every decision point
    calls this first, so the options route and `/me` read the row once."""
    rows = db.info.setdefault("rfx_org_rows", {})
    org = rows.get(org_id)
    if org is None or org not in db:
        # Missing, expunged, closed away or rolled back: re-read, and never
        # cache a None (the org may be created later).
        org = db.get(Organization, org_id)
        if org is None:
            rows.pop(org_id, None)
        else:
            rows[org_id] = org
    return org


def typed_tags_on(db: Session, org_id: str) -> bool:
    """Whether the typed-tags switch is on for `org_id`: the org exists, is
    not the core, and has `typed_tags` set. Read from the `Organization` row
    the access checks already load (`org_row`, identity map → 0 new statements)."""
    org = org_row(db, org_id)
    if org is None:
        return False
    if org.kind == "core":
        return False
    return org.typed_tags is True


def tags_only(db: Session, org_id: str) -> bool:
    """Whether the org searches typed tags without specialty links: the
    switch on, and `release1_search_applies` still off. An organization with
    `specialty_links` on reads the linked search instead -- the fold stops."""
    return typed_tags_on(db, org_id) and not specialty_links.release1_search_applies(
        db, org_id)


def resolve_name(name: str) -> tuple[str, str, str] | None:
    """The library tag `(canonical, kind, key)` `name` spells, or None: the
    first non-reserved `vocabulary.lookup_token` hit whose kind is a tag kind
    (`specialty` is never a hit — the token rule walks the five tag kinds
    only — so a specialty-like name resolves to its fallback tag kind)."""
    for hit in vocabulary.lookup_token(name):
        if hit.reserved:
            continue
        if hit.kind in vocabulary.TOKEN_KINDS:
            return (hit.canonical, hit.kind, hit.key)
    return None


def resolve_token(db: Session, org_id: str, token: str, *, create: bool = False):
    """The org's tag for one office-text token, or None. A vocabulary hit
    reads the org's tag by `vocab_key` (created as the library row --
    canonical name and kind, the vocabulary's short form as `abbreviation`
    when it has one, no catalog link -- when `create`); otherwise the org's
    active tag of the same normalized name (the clinic marks); otherwise None.
    Flushes only when creating; never commits."""
    for hit in vocabulary.lookup_token(token):
        if hit.reserved or hit.kind not in vocabulary.TOKEN_KINDS:
            continue
        tag = db.query(Tag).filter(
            Tag.org_id == org_id, Tag.vocab_key == hit.key).order_by(Tag.id).first()
        if tag is None and create:
            tag = Tag(org_id=org_id, name=hit.canonical, tag_type=hit.kind,
                      vocab_key=hit.key, subspecialty_id=None,
                      abbreviation=hit.abbreviation or "")
            # A concurrent save may create the same tag first.
            tag = insert_or_refind(db, tag, TAG_KEYS,
                                   lambda: refind_tag(db, org_id, hit.key, hit.kind, hit.canonical))  # noqa: B023  (called within this iteration)
        return tag
    want = vocabulary.normalise(token)
    if not want:
        return None
    for tag in db.query(Tag).filter(
            Tag.org_id == org_id, Tag.is_active.is_(True)).order_by(Tag.id).all():
        if vocabulary.normalise(tag.name) == want:
            return tag
    return None


def _split_cell(raw) -> list[str]:
    """The comma-split, trimmed, non-empty tokens of a subspecialty cell."""
    return [t.strip() for t in (raw or "").split(",") if t.strip()]


def sync_office_tags(db: Session, org_id: str, office, previous_text) -> bool:
    """Re-link `office`'s tags from its new subspecialty text, given the cell
    from BEFORE the write.

    Wanted = the new text's tokens resolved without creating first: a
    vocabulary hit reads the org's tag by `vocab_key`, else the org's active
    tag of the same normalized name (the clinic marks). When neither finds a
    tag but the token names a library tag, the org's tags of that type and
    (case-insensitive) canonical name decide: exactly one reuses that row
    (a key-less tag already holding the library name is linked, never
    rewritten); two or more skip the token; none creates the library
    row. Clinic-made links (`source_url == ''` and `source_class == ''`)
    whose tag matches (by `vocab_key` or normalized name, as
    `_apply_subspecialty`) a token of `previous_text` are deleted ONLY when
    neither the new text NOR the office's `office_subspecialties` catalog
    links still name the tag; wanted links missing are added.
    `previous_text` None deletes nothing.

    Never writes text, catalog, `office_subspecialties`, specialty links or
    touch stamps; never deletes a link with a source; flushes, never commits.
    Returns whether any link was added or deleted. Call only when
    `tags_only(db, org_id)` and the cell changed."""
    new_tokens = _split_cell(office.subspecialty)
    prev_tokens = [] if previous_text is None else _split_cell(previous_text)
    wanted: set[int] = set()
    for token in new_tokens:
        tag = resolve_token(db, org_id, token, create=False)
        if tag is None:
            hit = resolve_name(token)
            if hit is not None:
                canonical, kind, _key = hit
                same = db.query(Tag).filter(
                    Tag.org_id == org_id, Tag.tag_type == kind,
                    func.lower(Tag.name) == canonical.lower()).all()
                if len(same) == 1:
                    # The org's own row already spells the library name (a
                    # key-less tag a rename carried there): link it, and
                    # write nothing to it -- creating beside it would trip
                    # `uq_tags_org_type_name`.
                    tag = same[0]
                elif not same:
                    tag = resolve_token(db, org_id, token, create=True)
                # Two or more same-name rows: ambiguous — skip the token.
        if tag is not None:
            wanted.add(tag.id)
    prev_keys: set[str] = set()
    prev_names: set[str] = set()
    for token in prev_tokens:
        prev_names.add(vocabulary.normalise(token))
        for entry in vocabulary.lookup_token(token):
            prev_keys.add(entry.key)
    new_keys: set[str] = set()
    new_names = {vocabulary.normalise(token) for token in new_tokens}
    for token in new_tokens:
        for entry in vocabulary.lookup_token(token):
            new_keys.add(entry.key)
    # The office's catalog links name tags too (the same second
    # source the catch-up reads: text words ∪ catalog-link names). A link
    # survives while either source still names its tag.
    catalog_keys: set[str] = set()
    catalog_names: set[str] = set()
    sub_ids = [row.subspecialty_id for row in db.query(OfficeSubspecialty).filter(
        OfficeSubspecialty.office_id == office.id).all()]
    if sub_ids:
        for sub in db.query(Subspecialty).filter(
                Subspecialty.org_id == org_id,
                Subspecialty.id.in_(sub_ids)).all():
            if sub.vocab_key is not None:
                catalog_keys.add(sub.vocab_key)
            catalog_names.add(vocabulary.normalise(sub.name))
    existing = db.query(OfficeTag).filter(
        OfficeTag.org_id == org_id, OfficeTag.office_id == office.id).all()
    tag_by_id = {}
    if existing:
        tag_by_id = {
            tag.id: tag for tag in db.query(Tag).filter(
                Tag.org_id == org_id,
                Tag.id.in_([link.tag_id for link in existing])).all()}
    changed = False
    for link in existing:
        if link.tag_id in wanted:
            continue
        if link.source_url != "" or link.source_class != "":
            continue
        tag = tag_by_id.get(link.tag_id)
        if tag is None:
            continue
        # Gone from the cell: matched a previous token (by key or name)
        # that the new cell no longer holds. Anything else — a tag that
        # was never in the cell — survives.
        matches_prev = (
            (tag.vocab_key is not None and tag.vocab_key in prev_keys)
            or vocabulary.normalise(tag.name) in prev_names)
        still_here = (
            (tag.vocab_key is not None and tag.vocab_key in new_keys)
            or vocabulary.normalise(tag.name) in new_names
            or (tag.vocab_key is not None and tag.vocab_key in catalog_keys)
            or vocabulary.normalise(tag.name) in catalog_names)
        if not matches_prev or still_here:
            continue
        db.delete(link)
        changed = True
    have = {link.tag_id for link in existing}
    for tid in wanted - have:
        db.add(OfficeTag(org_id=org_id, office_id=office.id, tag_id=tid,
                         source_url="", source_class=""))
        changed = True
    db.flush()
    return changed
