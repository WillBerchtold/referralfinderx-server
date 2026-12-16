"""Labels follow a specialty only when it is renamed.

No column links a tag to a specialty, so a specialty catalog operation has to
decide, case by case, what happens to the labels that used to stand for it:

- **A pure rename** (`rename_specialty` onto a name no other specialty or
  office text already has) is the same thing under a new name -- every label
  of the old name follows (`follow_rename`).
- **Anything that joins or retires a name** (a merge, a delete, or a rename
  onto a name the clinic already has) leaves every label exactly where it
  is: Allergy care at an ENT office is not ENT. `left_behind` is the read-only
  half of that -- it is what the catalog's preview and the mutators' own
  response both call "what stays" (`same_named` / `left_as_is`).

This module owns `AffectedOffices` and the response shapes that extend it, so `app/schemas.py` stays untouched.

"""
from __future__ import annotations

import hashlib
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import clinic_tags, directory_search, specialty_links, touch
from .models import (
    FacilityTag, GroupTag, Office, OfficeTag, PracticeTag, ProviderTag,
    Specialty, Subspecialty, SubspecialtySpecialty, Tag,
)


# ─── Response shapes ─────────────────────────────────────────────────────

class AffectedOffices(BaseModel):
    count: int
    offices: list[dict]


class TagCount(BaseModel):
    id: int
    type: str
    name: str
    offices: int
    people: int
    places: int
    practices: int
    groups: int


class SubspecialtySummary(BaseModel):
    id: int
    name: str
    offices: int


class ScopedSubspecialty(BaseModel):
    id: int
    name: str
    # "moved" (to the specialty that took the offices), "cleared" (a plain
    # delete left no live parent) or "kept" (another live parent remains)
    # once a merge/delete result marks it; null on the preview, which only
    # lists which subspecialties are scoped under the value.
    parent: Optional[str] = None


class NamedGroup(BaseModel):
    """`same_named`, `carried` and `left_as_is` all share this shape."""
    tags: list[TagCount] = []
    subspecialty: Optional[SubspecialtySummary] = None
    listed_names: list[str] = []
    scoped: list[ScopedSubspecialty] = []


class SpecialtyAffectedOut(AffectedOffices):
    same_named: NamedGroup


# ─── The name rule's code ────────────────────────────────────────────────

def name_key(name: str) -> str:
    """The first 16 hex characters of the SHA-256 of `name`, normalized as
    the name rule normalises it. A code, never the word itself -- a nudge
    item stores this, never the retired name."""
    normalised = directory_search.normalise(name)
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]


# ─── Shared helpers ───────────────────────────────────────────────────────

def _tokens(raw: str) -> list[str]:
    return [t.strip() for t in (raw or "").split(",") if t.strip()]


def _replace_token(raw: str, old_value: str, new_value: str) -> tuple[str, bool]:
    """The same single-token replace `routers/specialties.py` uses, kept as a
    local copy so this module never imports the router (which imports this
    module) and creates a cycle."""
    tokens = _tokens(raw)
    if old_value.lower() not in [t.lower() for t in tokens]:
        return raw or "", False
    replaced = []
    for t in tokens:
        if t.lower() == old_value.lower():
            if new_value:
                replaced.append(new_value)
        else:
            replaced.append(t)
    seen, deduped = set(), []
    for t in replaced:
        if t.lower() not in seen:
            seen.add(t.lower())
            deduped.append(t)
    return ", ".join(deduped), True


def _tag_count(db: Session, tag: Tag) -> TagCount:
    from .models import OfficeTag  # local import: keeps the module import list short above

    offices_n = db.query(OfficeTag.office_id).filter(
        OfficeTag.org_id == tag.org_id, OfficeTag.tag_id == tag.id
    ).distinct().count()
    people_n = db.query(ProviderTag.provider_id).filter(
        ProviderTag.org_id == tag.org_id, ProviderTag.tag_id == tag.id
    ).distinct().count()
    places_n = db.query(FacilityTag.facility_id).filter(
        FacilityTag.org_id == tag.org_id, FacilityTag.tag_id == tag.id
    ).distinct().count()
    practices_n = db.query(PracticeTag.practice_id).filter(
        PracticeTag.org_id == tag.org_id, PracticeTag.tag_id == tag.id
    ).distinct().count()
    groups_n = db.query(GroupTag.group_id).filter(
        GroupTag.org_id == tag.org_id, GroupTag.tag_id == tag.id
    ).distinct().count()
    return TagCount(
        id=tag.id, type=tag.tag_type, name=tag.name,
        offices=offices_n, people=people_n, places=places_n,
        practices=practices_n, groups=groups_n,
    )


def _count_offices_with_token(db: Session, org_id: str, name: str) -> int:
    return db.query(Office.id).filter(
        Office.org_id == org_id, directory_search._token_probe(Office.subspecialty, name)
    ).count()


# ─── left_behind: what a merge/delete/rename-onto-existing leaves ────────

def left_behind(db: Session, org_id: str, retired_names: list[str]) -> NamedGroup:
    """Every active tag and the clinic's own subspecialty catalog row whose
    name stands for one of `retired_names` (the name rule), each with its
    counts; the reviewed-list names that stand for any of them in this
    organization; and the subspecialties currently scoped under one of the
    retired specialty rows (before it moves or clears). Read-only.
    """
    wanted_keys = set()
    reviewed_names: set[str] = set()
    held = not specialty_links.release1_search_applies(db, org_id)
    for retired in retired_names:
        for candidate in directory_search.names_for(retired, held=held):
            wanted_keys.add(directory_search.normalise(candidate))
            if directory_search.normalise(candidate) != directory_search.normalise(retired):
                reviewed_names.add(candidate)

    tags: list[TagCount] = []
    if wanted_keys:
        for tag in db.query(Tag).filter(Tag.org_id == org_id, Tag.is_active.is_(True)).all():
            if directory_search.normalise(tag.name) in wanted_keys:
                tags.append(_tag_count(db, tag))

    subspecialty = None
    if wanted_keys:
        for row in db.query(Subspecialty).filter(
            Subspecialty.org_id == org_id, Subspecialty.is_active.is_(True)
        ).all():
            if directory_search.normalise(row.name) in wanted_keys:
                subspecialty = SubspecialtySummary(
                    id=row.id, name=row.name,
                    offices=_count_offices_with_token(db, org_id, row.name),
                )
                break

    scoped: list[ScopedSubspecialty] = []
    specialty_ids = [
        sid for (sid,) in db.query(Specialty.id).filter(
            Specialty.org_id == org_id, func.lower(Specialty.name).in_(
                [n.strip().lower() for n in retired_names]
            ),
        ).all()
    ]
    if specialty_ids:
        seen: set[int] = set()
        for row in db.query(Subspecialty).filter(
            Subspecialty.org_id == org_id, Subspecialty.specialty_id.in_(specialty_ids)
        ).order_by(Subspecialty.id).all():
            scoped.append(ScopedSubspecialty(id=row.id, name=row.name))
            seen.add(row.id)
        # Scoped is the main column UNION the live parent links -- a subspecialty
        # scoped only through its links is still scoped under the retired row.
        # Ended links do not scope.
        linked = {
            sid for (sid,) in db.query(SubspecialtySpecialty.subspecialty_id).filter(
                SubspecialtySpecialty.org_id == org_id,
                SubspecialtySpecialty.specialty_id.in_(specialty_ids),
                SubspecialtySpecialty.ended_at.is_(None)).all()
        }
        extra = sorted(linked - seen)
        if extra:
            for row in db.query(Subspecialty).filter(
                Subspecialty.org_id == org_id, Subspecialty.id.in_(extra)
            ).order_by(Subspecialty.id).all():
                scoped.append(ScopedSubspecialty(id=row.id, name=row.name))

    return NamedGroup(
        tags=tags, subspecialty=subspecialty,
        listed_names=sorted(reviewed_names), scoped=scoped,
    )


def retext_offices_to_main_link(db: Session, org_id: str, office_ids) -> None:
    """After a specialty delete or merge, the office text follows the live
    main link.

    The route's exact-match bulk text write stays as is for offices with no
    live link. Then every office in the op's `office_ids` with a live main
    link gets `specialty` = that link's catalog name and `specialty_id` =
    its id; an office left with live links and no main gets its first live
    link promoted (the `links_for` order: main first, then `position`, then
    catalog id). An organization with `specialty_links` off keeps the plain
    bulk result (its saves write no links, so there is nothing to follow).
    """
    if not office_ids or not specialty_links.save_paths_write_links(db, org_id):
        return
    for office in db.query(Office).filter(
            Office.org_id == org_id, Office.id.in_(list(office_ids))).all():
        live = specialty_links.links_for(db, org_id, office)
        if not live:
            continue
        if not live[0].is_main:
            live[0].is_main = True
        specialty_links._write_main_column(db, org_id, office, live[0].specialty_id)
    db.flush()


# ─── follow_rename: what a pure rename carries ───────────────────────────

def check_rename_collision(db: Session, org_id: str, old_name: str, new_name: str) -> None:
    """Refuses (409/400) before anything is written when a pure rename of
    `old_name` to `new_name` cannot carry every label along. Called before
    `create_snapshot` -- the snapshot itself writes, so a route checks
    whatever it can refuse for first. In a tags-only org a keyed tag is
    never carried, so it never refuses."""
    if "," in new_name:
        raise HTTPException(
            400,
            f"A subspecialty name cannot contain a comma, so {old_name} cannot follow this "
            "rename. Rename it without the comma.",
        )
    old_tags = db.query(Tag).filter(
        Tag.org_id == org_id, func.lower(Tag.name) == old_name.strip().lower(),
    ).all()
    # In a tags-only org a keyed tag keeps its library
    # name (`follow_rename` skips it), so its clash refuses nothing.
    # Resolved lazily -- a rename with no keyed tag of the old name costs
    # no new statement.
    skip_keyed = None
    for tag in old_tags:
        if tag.vocab_key:
            if skip_keyed is None:
                skip_keyed = clinic_tags.tags_only(db, org_id)
            if skip_keyed:
                continue
        clash = db.query(Tag).filter(
            Tag.org_id == org_id, Tag.tag_type == tag.tag_type,
            func.lower(Tag.name) == new_name.strip().lower(), Tag.id != tag.id,
        ).first()
        if clash is not None:
            raise HTTPException(
                409,
                f"{old_name} and {new_name} are both labels. Joining two labels is not in the "
                f"app yet, so this change would stop offices labelled {old_name} being found. "
                "Ask ReferralFinderX to join the labels first.",
            )
    old_sub = db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id, func.lower(Subspecialty.name) == old_name.strip().lower(),
    ).first()
    if old_sub is not None:
        sub_clash = db.query(Subspecialty).filter(
            Subspecialty.org_id == org_id, func.lower(Subspecialty.name) == new_name.strip().lower(),
            Subspecialty.id != old_sub.id,
        ).first()
        if sub_clash is not None:
            raise HTTPException(
                409,
                f"{new_name} is already a subspecialty here. Join the two in the Subspecialties "
                "list first, then rename.",
            )


def follow_rename(db: Session, org_id: str, old_name: str, new_name: str, user, at=None) -> NamedGroup:
    """Applies the carry -- call `check_rename_collision` first, and only once
    the specialty catalog row itself already carries `new_name`. Every tag of
    `old_name`, of any type, is renamed to `new_name`; the clinic's own
    subspecialty of `old_name`, if there is one, is renamed too (its catalog
    row and every office's token, each stamped `subspecialty`, as `_apply_token_op` does). Returns what was carried, in the
    same shape `left_behind` returns."""
    at = at or touch.now()
    # In a `tags_only` org a tag with a `vocab_key` keeps its library name --
    # the rename does not carry it. Key-less tags and every org with specialty
    # links keep the plain rule.
    tags_only = clinic_tags.tags_only(db, org_id)
    carried_tags: list[TagCount] = []
    old_tags = db.query(Tag).filter(
        Tag.org_id == org_id, func.lower(Tag.name) == old_name.strip().lower(),
    ).all()
    for tag in old_tags:
        if tags_only and tag.vocab_key:
            continue
        tag.name = new_name.strip()
        carried_tags.append(_tag_count(db, tag))

    carried_sub = None
    old_sub = db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id, func.lower(Subspecialty.name) == old_name.strip().lower(),
    ).first()
    if old_sub is not None:
        old_sub.name = new_name.strip()
        n = 0
        for office in db.query(Office).filter(Office.org_id == org_id).all():
            previous_subspecialty = office.subspecialty
            new_raw, changed = _replace_token(office.subspecialty, old_name, new_name)
            if changed:
                office.subspecialty = new_raw
                touch.mark_touched(db, office, "subspecialty", user, None, at=at)
                if tags_only:
                    clinic_tags.sync_office_tags(db, org_id, office, previous_subspecialty)
                n += 1
        carried_sub = SubspecialtySummary(id=old_sub.id, name=old_sub.name, offices=n)

    return NamedGroup(tags=carried_tags, subspecialty=carried_sub, listed_names=[], scoped=[])
