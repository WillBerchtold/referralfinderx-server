"""The specialty lists behind `specialties: [{name, main}]` on every record
that shows a specialty.

One helper per row kind. Each returns None for an organization with
specialty links off (where `specialty_links.release1_search_applies` is
false), so callers leave the key out. Each runs one
query per link kind per call, never one per row; the organization is bound
on the link, the row and the catalog row, and `ended_at IS NULL` throughout
(an ended-only link counts as no link).

Order is `links_for`'s: main first, then `position`, then `Specialty.name`.
Each item is `{"name", "main"}`.
"""
from __future__ import annotations

from sqlalchemy import and_
from sqlalchemy.orm import Session

from . import specialty_links
from .models import (
    OfficeSpecialty,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderSpecialty,
    Specialty,
)


def _live_link_names(db: Session, org_id: str, link_model, column: str, row_ids: list[int],
                     ) -> dict[int, list[dict]]:
    """{row id: [{name, main}]} for live links of one kind, main first, then
    position, then the catalog name. One query."""
    row_ids = [rid for rid in set(row_ids) if rid is not None]
    if not row_ids:
        return {}
    rows = (
        db.query(getattr(link_model, column), Specialty.name, link_model.is_main, link_model.position)
        .join(Specialty, and_(Specialty.org_id == link_model.org_id,
                              Specialty.id == link_model.specialty_id))
        .filter(link_model.org_id == org_id, getattr(link_model, column).in_(row_ids),
                link_model.ended_at.is_(None))
        .order_by(link_model.is_main.desc(), link_model.position, Specialty.name)
        .all()
    )
    out: dict[int, list[dict]] = {}
    for rid, name, is_main, _position in rows:
        out.setdefault(rid, []).append({"name": name, "main": bool(is_main)})
    return out


def _main_column_names(db: Session, org_id: str, row_model, row_ids: list[int]) -> dict[int, str]:
    """{row id: the main column's catalog name} for rows whose main column
    points at a catalog row. One query."""
    row_ids = [rid for rid in set(row_ids) if rid is not None]
    if not row_ids:
        return {}
    rows = (
        db.query(row_model.id, Specialty.name)
        .outerjoin(Specialty, and_(Specialty.org_id == row_model.org_id,
                                   Specialty.id == row_model.specialty_id))
        .filter(row_model.org_id == org_id, row_model.id.in_(row_ids))
        .all()
    )
    return {rid: name for rid, name in rows if name}


def assemble_office_lists(offices, office_links: dict, practice_lists_by_id: dict,
                        ) -> dict[int, list[dict]]:
    """{office id: [{name, main}]} from already-read rows: `office_links`
    ({office id: [{name, main}]}, main first) and `practice_lists_by_id`
    ({practice id: [{name, main}]}). The fallback rule `office_lists`
    documents, without a query -- the search page assembles from the rows
    its label passes already read, so a page costs no duplicate query."""
    out: dict[int, list[dict]] = {}
    for o in offices:
        if office_links.get(o.id):
            out[o.id] = office_links[o.id]
        elif (o.specialty or "").strip():
            out[o.id] = [{"name": o.specialty, "main": True}]
        elif o.practice_id is not None:
            out[o.id] = practice_lists_by_id.get(o.practice_id, [])
        else:
            out[o.id] = []
    return out


def assemble_practice_lists(practice_ids, practice_links: dict, practice_mains: dict,
                            ) -> dict[int, list[dict]]:
    """{practice id: [{name, main}]} from already-read rows, without a query."""
    return {
        pid: practice_links.get(pid) or (
            [{"name": practice_mains[pid], "main": True}] if pid in practice_mains else [])
        for pid in practice_ids
        if pid is not None
    }


def assemble_provider_lists(provider_ids, provider_links: dict, provider_mains: dict,
                            ) -> dict[int, list[dict]]:
    """{provider id: [{name, main}]} from already-read rows, without a query."""
    return {
        pid: provider_links.get(pid) or (
            [{"name": provider_mains[pid], "main": True}] if pid in provider_mains else [])
        for pid in provider_ids
        if pid is not None
    }


def office_lists(db: Session, org_id: str, offices) -> dict[int, list[dict]] | None:
    """{office id: [{name, main}]} for a page of offices, or None when links are off.

    A row with no live link (ended-only links count as none) falls back to
    `[{office text, True}]` when `Office.specialty` is not blank, else its
    practice's list (the seeded-office rule), else `[]`.
    """
    if not specialty_links.release1_search_applies(db, org_id):
        return None
    offices = list(offices)
    linked = _live_link_names(db, org_id, OfficeSpecialty, "office_id", [o.id for o in offices])
    missing = [o for o in offices if not linked.get(o.id)]
    practice_lists_by_id: dict[int, list[dict]] = {}
    if any((o.specialty or "").strip() == "" and o.practice_id is not None for o in missing):
        practice_ids = [o.practice_id for o in missing if (o.specialty or "").strip() == ""]
        as_practices = practice_lists(db, org_id, practice_ids)
        if as_practices is not None:
            practice_lists_by_id = as_practices
    return assemble_office_lists(offices, linked, practice_lists_by_id)


def practice_lists(db: Session, org_id: str, practice_ids) -> dict[int, list[dict]] | None:
    """{practice id: [{name, main}]}. A practice with no live link falls back
    to `[{main column's name, True}]` when the main column points at a row,
    else `[]`. None when links are off."""
    if not specialty_links.release1_search_applies(db, org_id):
        return None
    practice_ids = [pid for pid in practice_ids if pid is not None]
    linked = _live_link_names(db, org_id, PracticeSpecialty, "practice_id", practice_ids)
    mains = _main_column_names(db, org_id, Practice, practice_ids)
    return assemble_practice_lists(practice_ids, linked, mains)


def provider_lists(db: Session, org_id: str, provider_ids) -> dict[int, list[dict]] | None:
    """{provider id: [{name, main}]}. A provider with no live link falls back
    to `[{main column's name, True}]` when the main column points at a row,
    else `[]`. A provider with links and no main keeps every
    link with `main: False`. None when links are off."""
    if not specialty_links.release1_search_applies(db, org_id):
        return None
    provider_ids = [pid for pid in provider_ids if pid is not None]
    linked = _live_link_names(db, org_id, ProviderSpecialty, "provider_id", provider_ids)
    mains = _main_column_names(db, org_id, Provider, provider_ids)
    return assemble_provider_lists(provider_ids, linked, mains)
