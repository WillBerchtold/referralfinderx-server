"""Inherited tags, computed in app code.

Four readers -- `office_tags_for`, `place_tags_for`, `practice_tags_for` and
`group_tags_for` -- follow the `inherited_*_tags` views' own rules exactly,
without reading a database view:

- the test suite runs on SQLite, where the views do not exist;
- `array_agg` is not portable;
- a page needs names and source URLs the views do not carry;
- keeping the API off the views means no later "fix" grants them.

The views stay for QA; their grants (the REVOKE, and the
`views_open_to_anon` check) are untouched. No module in `app/` reads a view
(a string scan finds no `inherited_` name outside comments).

**Active tags only** -- the one deliberate difference from the views, which
do not filter on `is_active`.

**Tags read upward**: a closed office still shows its own
tags (its people's and its own `office_tags`), but lends nothing upward -- a
closed office's facts are left out of every reader here except
`office_tags_for`, which is asked about that office directly.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_
from sqlalchemy.orm import Session

from .models import (
    Facility,
    FacilityTag,
    GroupTag,
    Office,
    OfficeProvider,
    OfficeTag,
    Practice,
    PracticeTag,
    Provider,
    ProviderTag,
    Tag,
)

# Display order for a page that groups tags by type.
TAG_TYPE_ORDER = {"subspecialty": 0, "service": 1, "procedure": 2, "test": 3, "condition": 4}


@dataclass(frozen=True)
class TagChip:
    id: int
    type: str
    name: str
    abbreviation: str
    display: str


@dataclass(frozen=True)
class TagOrigin:
    level: str  # person | office | place | practice | group
    people: int = 0
    names: tuple = ()
    source_url: str = ""


@dataclass(frozen=True)
class InheritedTag:
    tag: TagChip
    origins: tuple  # TagOrigin, ...


def chip(tag: Tag) -> TagChip:
    display = f"{tag.name} ({tag.abbreviation})" if tag.abbreviation else tag.name
    return TagChip(id=tag.id, type=tag.tag_type, name=tag.name, abbreviation=tag.abbreviation, display=display)


def _active_tags_by_id(db: Session, org_id: str, tag_ids) -> dict:
    tag_ids = sorted(set(tag_ids))
    if not tag_ids:
        return {}
    rows = (
        db.query(Tag)
        .filter(Tag.org_id == org_id, Tag.id.in_(tag_ids), Tag.is_active.is_(True))
        .all()
    )
    return {t.id: t for t in rows}


class _Accumulator:
    """subject_id -> tag_id -> level -> {provider_ids, names, source_url}.
    One instance per reader call."""

    def __init__(self):
        self._data: dict = {}

    def add(self, subject_id, tag_id, level, provider_id=None, name="", source_url=""):
        bucket = (
            self._data.setdefault(subject_id, {})
            .setdefault(tag_id, {})
            .setdefault(level, {"providers": set(), "names": set(), "source_url": ""})
        )
        if provider_id is not None:
            bucket["providers"].add(provider_id)
            if name:
                bucket["names"].add(name)
        if source_url:
            bucket["source_url"] = source_url

    def tag_ids(self):
        return [tid for by_tag in self._data.values() for tid in by_tag]

    def finish(self, tags_by_id: dict, own_level: str, subject_ids) -> dict:
        out: dict = {sid: [] for sid in subject_ids}
        for subject_id, by_tag in self._data.items():
            entries = []
            for tag_id, by_level in by_tag.items():
                tag = tags_by_id.get(tag_id)
                if tag is None:  # inactive, or resolved to another org
                    continue
                origins = []
                for level, data in by_level.items():
                    names = tuple(sorted(data["names"])[:3])
                    origins.append(TagOrigin(
                        level=level,
                        people=len(data["providers"]),
                        names=names,
                        source_url=data["source_url"] if level == own_level else "",
                    ))
                origins.sort(key=lambda o: o.level)
                entries.append(InheritedTag(tag=chip(tag), origins=tuple(origins)))
            entries.sort(key=lambda e: (TAG_TYPE_ORDER.get(e.tag.type, 9), e.tag.name.lower(), e.tag.id))
            out[subject_id] = entries
        return out


def _person_facts(db: Session, org_id: str, office_ids):
    """(office_id, tag_id, provider_id, full_name) for every tag a linked
    person of one of `office_ids` carries -- the same fact
    `inherited_office_tags` reads at person level. `office_ids` may include
    closed offices; the caller decides whether to pass them."""
    if not office_ids:
        return []
    return (
        db.query(OfficeProvider.office_id, ProviderTag.tag_id, Provider.id, Provider.full_name)
        .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
        .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
        .filter(OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(office_ids))
        .all()
    )


def _office_facts(db: Session, org_id: str, office_ids):
    """(office_id, tag_id, source_url) for each office's own office_tags row."""
    if not office_ids:
        return []
    return (
        db.query(OfficeTag.office_id, OfficeTag.tag_id, OfficeTag.source_url)
        .filter(OfficeTag.org_id == org_id, OfficeTag.office_id.in_(office_ids))
        .all()
    )


def _open_offices_by_parent(db: Session, org_id: str, parent_ids, parent_column):
    """[(office_id, parent_id)] for every open office of `parent_ids`."""
    if not parent_ids:
        return []
    rows = (
        db.query(Office.id, parent_column)
        .filter(Office.org_id == org_id, parent_column.in_(parent_ids), Office.is_closed.is_(False))
        .all()
    )
    return [(r[0], r[1]) for r in rows]


def _add_office_and_person_facts(db: Session, org_id: str, accum: _Accumulator, offices_by_parent):
    office_ids = [oid for oid, _ in offices_by_parent]
    parent_of = dict(offices_by_parent)
    for office_id, tag_id, provider_id, full_name in _person_facts(db, org_id, office_ids):
        accum.add(parent_of[office_id], tag_id, "person", provider_id=provider_id, name=full_name)
    for office_id, tag_id, _source_url in _office_facts(db, org_id, office_ids):
        accum.add(parent_of[office_id], tag_id, "office")  # office-level source is not "own" above office


def office_tags_for(db: Session, org_id: str, office_ids) -> dict:
    """{office_id: [InheritedTag]}. A closed office still shows its own tags
    (its people's and its own office_tags), same as inherited_office_tags."""
    office_ids = list(office_ids)
    accum = _Accumulator()
    for office_id, tag_id, provider_id, full_name in _person_facts(db, org_id, office_ids):
        accum.add(office_id, tag_id, "person", provider_id=provider_id, name=full_name)
    for office_id, tag_id, source_url in _office_facts(db, org_id, office_ids):
        accum.add(office_id, tag_id, "office", source_url=source_url)
    tags_by_id = _active_tags_by_id(db, org_id, accum.tag_ids())
    return accum.finish(tags_by_id, own_level="office", subject_ids=office_ids)


def place_tags_for(db: Session, org_id: str, facility_ids) -> dict:
    """{facility_id: [InheritedTag]}: the open offices at the place (person
    and office level), plus this place's own facility_tags."""
    facility_ids = list(facility_ids)
    accum = _Accumulator()
    offices_by_parent = _open_offices_by_parent(db, org_id, facility_ids, Office.facility_id)
    _add_office_and_person_facts(db, org_id, accum, offices_by_parent)
    if facility_ids:
        own = (
            db.query(FacilityTag.facility_id, FacilityTag.tag_id, FacilityTag.source_url)
            .filter(FacilityTag.org_id == org_id, FacilityTag.facility_id.in_(facility_ids))
            .all()
        )
        for facility_id, tag_id, source_url in own:
            accum.add(facility_id, tag_id, "place", source_url=source_url)
    tags_by_id = _active_tags_by_id(db, org_id, accum.tag_ids())
    return accum.finish(tags_by_id, own_level="place", subject_ids=facility_ids)


def practice_tags_for(db: Session, org_id: str, practice_ids) -> dict:
    """{practice_id: [InheritedTag]}: the practice's open offices (person and
    office level), plus practice_tags -- never facility_tags."""
    practice_ids = list(practice_ids)
    accum = _Accumulator()
    offices_by_parent = _open_offices_by_parent(db, org_id, practice_ids, Office.practice_id)
    _add_office_and_person_facts(db, org_id, accum, offices_by_parent)
    if practice_ids:
        own = (
            db.query(PracticeTag.practice_id, PracticeTag.tag_id, PracticeTag.source_url)
            .filter(PracticeTag.org_id == org_id, PracticeTag.practice_id.in_(practice_ids))
            .all()
        )
        for practice_id, tag_id, source_url in own:
            accum.add(practice_id, tag_id, "practice", source_url=source_url)
    tags_by_id = _active_tags_by_id(db, org_id, accum.tag_ids())
    return accum.finish(tags_by_id, own_level="practice", subject_ids=practice_ids)


def group_tags_for(db: Session, org_id: str, group_ids) -> dict:
    """{group_id: [InheritedTag]}: open offices (person and office level),
    plus the facility_tags of its places, plus the practice_tags of its
    practices, plus group_tags."""
    group_ids = list(group_ids)
    accum = _Accumulator()
    offices_by_parent = _open_offices_by_parent(db, org_id, group_ids, Office.group_id)
    _add_office_and_person_facts(db, org_id, accum, offices_by_parent)
    if group_ids:
        facility_rows = (
            db.query(Facility.id, Facility.group_id)
            .filter(Facility.org_id == org_id, Facility.group_id.in_(group_ids))
            .all()
        )
        facility_group = {fid: gid for fid, gid in facility_rows}
        if facility_group:
            own_place = (
                db.query(FacilityTag.facility_id, FacilityTag.tag_id, FacilityTag.source_url)
                .filter(FacilityTag.org_id == org_id, FacilityTag.facility_id.in_(facility_group))
                .all()
            )
            for facility_id, tag_id, _source_url in own_place:
                accum.add(facility_group[facility_id], tag_id, "place")  # not the group's own level

        practice_rows = (
            db.query(Practice.id, Practice.group_id)
            .filter(Practice.org_id == org_id, Practice.group_id.in_(group_ids))
            .all()
        )
        practice_group = {pid: gid for pid, gid in practice_rows}
        if practice_group:
            own_practice = (
                db.query(PracticeTag.practice_id, PracticeTag.tag_id, PracticeTag.source_url)
                .filter(PracticeTag.org_id == org_id, PracticeTag.practice_id.in_(practice_group))
                .all()
            )
            for practice_id, tag_id, _source_url in own_practice:
                accum.add(practice_group[practice_id], tag_id, "practice")  # not the group's own level

        own_group = (
            db.query(GroupTag.group_id, GroupTag.tag_id, GroupTag.source_url)
            .filter(GroupTag.org_id == org_id, GroupTag.group_id.in_(group_ids))
            .all()
        )
        for group_id, tag_id, source_url in own_group:
            accum.add(group_id, tag_id, "group", source_url=source_url)

    tags_by_id = _active_tags_by_id(db, org_id, accum.tag_ids())
    return accum.finish(tags_by_id, own_level="group", subject_ids=group_ids)


def top_people_for(db: Session, org_id: str, subject_tag_pairs, limit: int = 3) -> dict:
    """Detail-page helper. Not used by the list readers
    above, which already cap names in-process; kept for a detail route that
    wants the first `limit` names for one specific (office_id, tag_id) pair
    without re-reading every tag on the page.

    `subject_tag_pairs`: iterable of (office_id, tag_id). Returns
    {(office_id, tag_id): [full_name, ...]} (already ordered and capped)."""
    pairs = list(subject_tag_pairs)
    if not pairs:
        return {}
    office_ids = {p[0] for p in pairs}
    wanted = set(pairs)
    rows = (
        db.query(OfficeProvider.office_id, ProviderTag.tag_id, Provider.full_name)
        .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
        .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
        .filter(OfficeProvider.org_id == org_id, OfficeProvider.office_id.in_(office_ids))
        .order_by(Provider.last_name, Provider.first_name)
        .all()
    )
    out: dict = {}
    for office_id, tag_id, full_name in rows:
        key = (office_id, tag_id)
        if key not in wanted:
            continue
        names = out.setdefault(key, [])
        if len(names) < limit and full_name not in names:
            names.append(full_name)
    return out
