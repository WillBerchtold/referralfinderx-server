"""Specialty links: the one writer, four row kinds.

An office may offer several specialties (`office_specialties`); so may a
practice, a provider and a subspecialty (`practice_specialties`,
`provider_specialties`, `subspecialty_specialties`). The main one is ALSO
kept where it always was -- `Office.specialty` (text) and
`Office.specialty_id`, `Practice.specialty_id`, `Provider.specialty_id`,
`Subspecialty.specialty_id` -- so every
screen that shows one specialty keeps working unchanged. This module is the
only code that writes the links, and it writes the main columns in the same
transaction, so the two never drift.

Rules:
- Names resolve in the row's own organization's catalog, case-insensitively
  (the `_catalog_row` rule of `routers/specialties.py`). A name the catalog
  does not hold makes NO link and NO catalog row: a writer never invents a
  vocabulary entry, and a reserved specialty the copy tools left out of a
  clinic's catalog can never come back through a save.
- Nothing is committed here; the caller's transaction owns the write.
- An org with no links is untouched by the readers: search and counts read
  the links as one more way to match, never as a replacement for the text.
- A link row is reopened, never duplicated: re-adding an ended specialty
  sets its `ended_at` back to NULL on the same PK row. An ended id that is
  not listed stays ended (never deleted); a live id that is not listed is
  deleted (a clinic save removes, it does not end).
- An ended link can never be main (the `ck_*_ended_not_main` checks), so the
  `WHERE is_main` partial unique index already means "one live main".
- `row` may be an `Office`, `Practice`, `Provider` or `Subspecialty`; the
  office-only callers behave as they always did.
- Only offices have text (`Office.specialty` = the main as given by
  `set_specialties`/`set_main_specialty`, the main row's name by
  `set_specialty_ids`); the other kinds write `specialty_id` only.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Optional

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from .models import (
    Office,
    OfficeSpecialty,
    Organization,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderSpecialty,
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
)

# Four row kinds by the row's type: the link model
# and the column naming the row in it.
LINKS = {
    Office: (OfficeSpecialty, "office_id"),
    Practice: (PracticeSpecialty, "practice_id"),
    Provider: (ProviderSpecialty, "provider_id"),
    Subspecialty: (SubspecialtySpecialty, "subspecialty_id"),
}


def save_paths_write_links(db: Session, org_id: str) -> bool:
    """Whether office saves write links, for the core and for a clinic whose `specialty_links` is
    on. Until an administrator turns it on for a clinic, its users see the narrow
    behavior exactly -- an office
    save (`update_office`, `create_office`, a change request's add or update)
    neither writes links nor rewrites `Office.specialty_id`. Any other clinic
    keeps the narrow names. Catalog operations are not gated: they
    change nothing for an organization with no links. Search takes the
    widened names only through `release1_search_applies` (today this same
    check); label and person readers keep the narrow names everywhere."""
    org = db.get(Organization, org_id)
    if org is None:
        return False
    if org.kind == "core":
        return True
    return bool(org.specialty_links)


def release1_search_applies(db: Session, org_id: str) -> bool:
    """Whether the widened specialty search applies in
    `org_id`: today, exactly where the save paths write links
    (`save_paths_write_links`). An organization with links off keeps the narrow names
    everywhere -- search, option counts, `left_behind`, the person page --
    while one with links on searches the widened ones. This could be
    widened to every clinic later; that is a one-line change here."""
    return save_paths_write_links(db, org_id)


def resolve_specialty(db: Session, org_id: str, name: Optional[str]) -> Optional[Specialty]:
    """The catalog row `name` spells in `org_id` (trimmed, case-insensitive),
    an active row before an inactive one, lowest id first; None for a blank
    or unknown name."""
    key = (name or "").strip()
    if not key:
        return None
    return (
        db.query(Specialty)
        .filter(Specialty.org_id == org_id, func.lower(Specialty.name) == key.lower())
        .order_by(Specialty.is_active.desc(), Specialty.id)
        .first()
    )


def _kind_of(row) -> tuple:
    """`(link model, row id column name)` for `row`'s type."""
    try:
        return LINKS[type(row)]
    except KeyError:
        raise ValueError(f"specialty_links: no link table for {type(row).__name__}") from None


def _check_row(db: Session, org_id: str, row) -> tuple:
    """The link model and row-id column for `row`, after the live
    organization check. Flushes a not-yet-persisted row so it has an id."""
    if row.org_id != org_id:
        raise ValueError("specialty_links: the row is not in this organisation")
    if row.id is None:
        db.flush()
    return _kind_of(row)


def _write_main_column(db: Session, org_id: str, row, main_id: Optional[int],
                       main_name: Optional[str] = None) -> None:
    """Write the row's main column(s) for `main_id` (or clear them when
    None). Offices keep text and id; every other kind keeps the id only.
    `main_name`, when given, is the text offices carry; otherwise it is read
    from the catalog row (the main row's name)."""
    if isinstance(row, Office):
        if main_id is None:
            row.specialty = ""
            row.specialty_id = None
        else:
            name = main_name
            if name is None:
                found = db.query(Specialty).filter(
                    Specialty.org_id == org_id, Specialty.id == main_id).first()
                name = found.name if found is not None else ""
            row.specialty = name
            row.specialty_id = main_id
    else:
        row.specialty_id = main_id


def links_for(db: Session, org_id: str, row, *, include_ended: bool = False) -> list:
    """The row's links, main first, then by position. Live links only by
    default; `include_ended=True` also returns ended ones (still main
    first -- an ended link is never main)."""
    model, column = _kind_of(row)
    q = db.query(model).filter(
        model.org_id == org_id, getattr(model, column) == row.id)
    if not include_ended:
        q = q.filter(model.ended_at.is_(None))
    return q.order_by(model.is_main.desc(), model.position, model.specialty_id).all()


def _write_links(db: Session, org_id: str, model, column: str, row_id: int,
                 ids: Iterable[int], main_id: Optional[int]) -> list[int]:
    """Make the row's links exactly `ids` (in that order; duplicates
    dropped), with `main_id` the one main link (or none). A listed id that
    is ended is reopened; an ended id not listed stays ended (never
    deleted); a live id not listed is deleted. Two flushes, so the one-main
    partial unique index never sees two mains at once."""
    ordered: list[int] = []
    for sid in ([main_id] if main_id is not None else []) + list(ids):
        if sid is not None and sid not in ordered:
            ordered.append(sid)
    wanted = set(ordered)

    existing = {
        link.specialty_id: link
        for link in db.query(model).filter(
            model.org_id == org_id, getattr(model, column) == row_id).all()
    }
    changed = False
    for sid, link in existing.items():
        if sid not in wanted:
            if link.ended_at is None:
                db.delete(link)
                changed = True
        elif link.is_main and sid != main_id:
            link.is_main = False
            changed = True
    if changed:
        db.flush()

    for position, sid in enumerate(ordered):
        link = existing.get(sid)
        is_main = sid == main_id
        if link is None:
            db.add(model(org_id=org_id, **{column: row_id}, specialty_id=sid,
                         is_main=is_main, position=position))
            continue
        if link.ended_at is not None:
            link.ended_at = None
        if link.position != position:
            link.position = position
        if link.is_main != is_main:
            link.is_main = is_main
    db.flush()
    return ordered


def set_specialties(db: Session, org_id: str, office: Office, names: Iterable[str], *, main: Optional[str]) -> list[int]:
    """Make `office`'s specialties exactly `names` (catalog names; unknown
    ones are skipped), with `main` the main one, and write the main into
    `Office.specialty` (the text as given) and `Office.specialty_id` (its
    catalog row, or None when the catalog does not hold it). `main` is added
    to `names` when missing. Returns the linked catalog ids, main first.
    Flushes; never commits."""
    if office.org_id != org_id:
        raise ValueError("set_specialties: the office is not in this organisation")
    if office.id is None:
        db.flush()
    main_row = resolve_specialty(db, org_id, main)
    ids = []
    for name in names:
        row = resolve_specialty(db, org_id, name)
        if row is not None:
            ids.append(row.id)
    office.specialty = main if main is not None else ""
    office.specialty_id = main_row.id if main_row is not None else None
    return _write_links(db, org_id, OfficeSpecialty, "office_id", office.id, ids,
                        main_row.id if main_row is not None else None)


def set_main_specialty(db: Session, org_id: str, office: Office, main: Optional[str]) -> list[int]:
    """An edit of the office's one specialty field (`update_office`,
    `create_office`, a change request's add or update): `main` replaces the
    main link; every other specialty the office already offers is kept, in
    its order. The save paths offer one specialty field, so this is how they keep
    "links for all" without dropping a second specialty the harvest found."""
    if office.org_id != org_id:
        raise ValueError("set_main_specialty: the office is not in this organisation")
    if office.id is None:
        db.flush()
    others = [link.specialty_id for link in links_for(db, org_id, office) if not link.is_main]
    main_row = resolve_specialty(db, org_id, main)
    office.specialty = main if main is not None else ""
    office.specialty_id = main_row.id if main_row is not None else None
    return _write_links(db, org_id, OfficeSpecialty, "office_id", office.id, others,
                        main_row.id if main_row is not None else None)


def set_specialty_ids(db: Session, org_id: str, row, ids: Iterable[int], *, main_id: Optional[int]) -> list[int]:
    """As `set_specialties`, by catalog id, for any of the four row kinds:
    make the row's links exactly `ids` (unknown ids skipped), with `main_id`
    the one main link, and write the main column (offices: the main row's
    name and id; the other kinds: the id only). Returns the linked catalog
    ids, main first. Flushes; never commits."""
    model, column = _check_row(db, org_id, row)
    id_list = list(ids)
    wanted = id_list + ([main_id] if main_id is not None else [])
    known = (
        {found.id: found for found in db.query(Specialty).filter(
            Specialty.org_id == org_id, Specialty.id.in_(wanted)).all()}
        if wanted else {}
    )
    kept = [sid for sid in id_list if sid in known]
    main = main_id if main_id in known else None
    main_name = known[main].name if main is not None else None
    _write_main_column(db, org_id, row, main, main_name)
    return _write_links(db, org_id, model, column, row.id, kept, main)


def add_specialty_id(db: Session, org_id: str, row, specialty_id: int, *, main_if_none: bool = False) -> bool:
    """The append path: add one non-main link, or reopen it when it is
    ended; main only when `main_if_none` and the row has no live main link.
    A specialty of another organization is refused by the composite keys.
    Returns whether anything changed. Flushes; never commits."""
    model, column = _check_row(db, org_id, row)
    link = db.query(model).filter(
        model.org_id == org_id, getattr(model, column) == row.id,
        model.specialty_id == specialty_id).first()
    live = db.query(model).filter(
        model.org_id == org_id, getattr(model, column) == row.id,
        model.ended_at.is_(None)).all()
    has_main = any(item.is_main for item in live)
    if link is not None and link.ended_at is None:
        if main_if_none and not has_main and not link.is_main:
            link.is_main = True
            _write_main_column(db, org_id, row, specialty_id)
            db.flush()
            return True
        return False
    make_main = bool(main_if_none and not has_main)
    if link is not None:
        link.ended_at = None
        link.is_main = make_main
    else:
        position = max([item.position for item in live] + [-1]) + 1
        db.add(model(org_id=org_id, **{column: row.id}, specialty_id=specialty_id,
                     is_main=make_main, position=position))
    if make_main:
        _write_main_column(db, org_id, row, specialty_id)
    db.flush()
    return True


def end_links(db: Session, org_id: str, row, specialty_ids: list[int], *, at) -> int:
    """End the row's live links to `specialty_ids` (`ended_at = at`). When
    the ended link was the main, the next live link becomes the main first
    -- link and the row's main column -- so the row keeps a main it really
    offers; with no live link left the main column is cleared. Returns how
    many links were ended. Flushes; never commits."""
    model, column = _check_row(db, org_id, row)
    if not specialty_ids:
        return 0
    doomed = {
        link.specialty_id: link
        for link in db.query(model).filter(
            model.org_id == org_id, getattr(model, column) == row.id,
            model.specialty_id.in_(specialty_ids), model.ended_at.is_(None)).all()
    }
    if not doomed:
        return 0
    main_ended = any(link.is_main for link in doomed.values())
    if main_ended:
        heirs = [
            link for link in db.query(model).filter(
                model.org_id == org_id, getattr(model, column) == row.id,
                model.ended_at.is_(None), ~model.specialty_id.in_(specialty_ids))
            .order_by(model.position, model.specialty_id).all()
        ]
        for link in doomed.values():
            link.is_main = False
            link.ended_at = at
        db.flush()
        if heirs:
            heirs[0].is_main = True
            _write_main_column(db, org_id, row, heirs[0].specialty_id)
        else:
            _write_main_column(db, org_id, row, None)
    else:
        for link in doomed.values():
            link.ended_at = at
    db.flush()
    return len(doomed)


def drop_links_to(db: Session, org_id: str, specialty_ids: list[int]) -> None:
    """A plain catalog delete (`_catalog_remove` with no survivor): drop
    every link to the deleted rows, in all four link tables. Where a dropped
    link was a row's main and the row offers another live specialty, that
    one becomes the main -- link and main column -- so the row keeps a main
    it really offers."""
    if not specialty_ids:
        return
    for model, column in LINKS.values():
        doomed = (
            db.query(model)
            .filter(model.org_id == org_id, model.specialty_id.in_(specialty_ids))
            .all()
        )
        if not doomed:
            continue
        lost_main = {getattr(link, column) for link in doomed if link.is_main}
        for link in doomed:
            db.delete(link)
        db.flush()
        for row_id in sorted(lost_main):
            remaining = (
                db.query(model)
                .filter(model.org_id == org_id, getattr(model, column) == row_id,
                        model.ended_at.is_(None))
                .order_by(model.is_main.desc(), model.position, model.specialty_id)
                .all()
            )
            if not remaining:
                continue
            heir = remaining[0]
            heir.is_main = True
            db.flush()
            _promote_heir_main_column(db, org_id, model, row_id, heir.specialty_id)
    db.flush()


_ROW_OF = {m: r for r, (m, _) in LINKS.items()}


def _promote_heir_main_column(db: Session, org_id: str, model, row_id: int, specialty_id: int) -> None:
    """Write the main column for the row that just gained `specialty_id` as
    its main link (offices: text and id; the other kinds: the id only)."""
    row_model = _ROW_OF.get(model)
    if row_model is None:  # pragma: no cover -- LINKS always holds the model
        return
    row = db.query(row_model).filter(
        row_model.org_id == org_id, row_model.id == row_id).first()
    if row is None:
        return
    _write_main_column(db, org_id, row, specialty_id)
    db.flush()


def move_links(db: Session, org_id: str, old_ids: list[int], new_id: int) -> None:
    """A merge, a rename onto an existing name, a delete with a replacement
    (`_repoint`): every link to `old_ids` moves to `new_id`, in all
    four link tables. A row already linked to the survivor keeps that one
    link (the old one would be its duplicate):
    - an ended old link drops silently -- its survivor stays exactly as it
      is, live or ended;
    - a live old link onto an ended survivor reopens it (`ended_at=None`):
      the row keeps an offering it still has. It becomes the main only when
      the dropped link was the row's live main, and the main column follows
      (offices keep their text; the caller owns it);
    - a dropped live main otherwise promotes the survivor's live link.
    A moved link keeps its ended state: an ended link moves ended -- never
    revived, never main."""
    if not old_ids:
        return
    for model, column in LINKS.values():
        old_links = (
            db.query(model)
            .filter(model.org_id == org_id, model.specialty_id.in_(old_ids))
            .order_by(getattr(model, column), model.is_main.desc(), model.position)
            .all()
        )
        if not old_links:
            continue
        survivors = {
            getattr(link, column): link
            for link in db.query(model).filter(
                model.org_id == org_id, model.specialty_id == new_id).all()
        }
        promote: set[int] = set()
        moved: set[int] = set()
        moves: list[tuple[int, bool, int, Optional[datetime]]] = []
        for link in old_links:
            row_id = getattr(link, column)
            live = link.ended_at is None
            live_main = link.is_main and live
            if row_id in survivors or row_id in moved:
                # A duplicate old link: the row keeps its survivor (or the
                # moved link).
                survivor = survivors.get(row_id)
                if live and survivor is not None and survivor.ended_at is not None:
                    # Live onto ended: reopen the survivor -- never delete a
                    # live offering onto an ended row. Main only when the
                    # dropped link was the row's live main.
                    survivor.ended_at = None
                    if live_main:
                        promote.add(row_id)
                elif live_main:
                    promote.add(row_id)
            else:
                moves.append((row_id, live_main, link.position, link.ended_at))
                # One link per row moves; any further old link of the same
                # row (two sources merged into one target) becomes a duplicate.
                moved.add(row_id)
                survivors[row_id] = None  # type: ignore[assignment]
            db.delete(link)
        db.flush()
        for row_id, is_main, position, ended_at in moves:
            db.add(model(org_id=org_id, **{column: row_id}, specialty_id=new_id,
                         is_main=is_main, position=position, ended_at=ended_at))
        db.flush()
        for row_id in promote:
            link = db.query(model).filter(
                model.org_id == org_id, getattr(model, column) == row_id,
                model.specialty_id == new_id).first()
            if link is not None and not link.is_main and link.ended_at is None:
                link.is_main = True
                _follow_main_column(db, org_id, model, row_id, new_id)
        db.flush()


def _follow_main_column(db: Session, org_id: str, model, row_id: int, specialty_id: int) -> None:
    """The main column follows a link `move_links` just made main (the id
    only -- offices keep their text, which the save paths own)."""
    row_model = _ROW_OF.get(model)
    if row_model is None or row_model is Office:  # pragma: no cover -- LINKS always holds the model
        return
    row = db.query(row_model).filter(
        row_model.org_id == org_id, row_model.id == row_id).first()
    if row is None:  # pragma: no cover -- the link's row exists
        return
    _write_main_column(db, org_id, row, specialty_id)


def linked_office_ids(db: Session, org_id: str, specialty_ids: list[int]) -> set[int]:
    """Offices live-linked to any of `specialty_ids` in `org_id`."""
    if not specialty_ids:
        return set()
    return {
        oid for (oid,) in db.query(OfficeSpecialty.office_id)
        .join(Office, and_(Office.org_id == OfficeSpecialty.org_id, Office.id == OfficeSpecialty.office_id))
        .filter(OfficeSpecialty.org_id == org_id, Office.org_id == org_id,
                OfficeSpecialty.ended_at.is_(None),
                OfficeSpecialty.specialty_id.in_(specialty_ids)).all()
    }
