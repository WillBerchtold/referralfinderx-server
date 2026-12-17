"""`python -m app.admin db load-reference`: the shared reference data the API
reads, from the files vendored in `app/data/`:

* an insurance list (`app/data/insurance/`, `app/insurer_reference.py`) into
  `insurance_nodes`, recorded in `insurer_reference`: `--insurance us` for a
  real clinic (U.S. insurers from public federal files), `--insurance sample`
  (the default) for the invented sample directory. A database holds one list;
  the two never mix;
* the geography (`app/data/geo/`, `app/geo_reference.py`) into
  `geo_counties`, `geo_towns` and `geo_places`, recorded in `geo_reference`.

Each set is loaded when absent and skipped when the same version is already
there. Another version, or a set left half loaded, is refused with nothing
changed. Both sets load in one transaction. The command then loads the
geography's town centers (`town_centers.load`, docs/map.md) unless
`--without-centers`; `db load-town-centers --reference` loads them later.

`python -m app.admin db upgrade-reference [--apply]` moves a database that
holds another version of either set to the version this code carries, in one
transaction: rows the new version adds are inserted, rows whose values changed
are updated, and rows it no longer has are deleted only when nothing in the
database points at them (an office's town, a clinic's insurance plan). If any
such row is still in use, nothing is changed and the command says how many. A
clinic's own rows (offices, towns, plans) are never touched. A set that is
absent is loaded; one at this version is left alone. Without --apply it is a
dry run. It keeps the insurance list the database holds (sample or us) and
moves it to this code's version of that list; it never switches lists.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .. import geo_reference, insurer_reference
from ..models import Base, GeoCounty, GeoPlace, GeoReference, GeoTown, InsuranceNode, InsurerReference
from .common import Refused

BATCH = 500


@dataclass
class _Set:
    label: str
    version_table: type
    tables: tuple  # (model, rows) in insert order


def _sets(insurance: str = "sample") -> tuple[list[_Set], dict]:
    if insurance not in insurer_reference.LISTS:
        raise Refused(f"There is no insurance list named {insurance!r}; there are: "
                      + ", ".join(insurer_reference.LISTS) + ".")
    ins = insurer_reference.load(insurer_reference.file_of(insurance))
    geo = geo_reference.load()
    if (ins.version, ins.sha256) != insurer_reference.LISTS[insurance]:
        raise Refused(f"The vendored {insurance} insurance list is not the pinned version "
                      f"{insurer_reference.LISTS[insurance][0]}.")
    if geo.version != geo_reference.PINNED_VERSION or geo.sha256 != geo_reference.PINNED_SHA256:
        raise Refused(f"The vendored geography file is not the pinned version {geo_reference.PINNED_VERSION}.")
    return [
        _Set(f"insurance tree {ins.version}", InsurerReference, ((InsuranceNode, ins.rows()),)),
        _Set(f"geography {geo.version}", GeoReference,
             ((GeoCounty, geo.county_rows()), (GeoTown, geo.town_rows()), (GeoPlace, geo.place_rows()))),
    ], {"insurance tree": ins, "geography": geo}


def _state(db: Session, s: _Set, ref) -> str:
    loaded = [tuple(r) for r in db.execute(select(s.version_table.version, s.version_table.sha256))]
    counts = [db.execute(select(func.count()).select_from(model)).scalar_one() for model, _ in s.tables]
    if not loaded and not any(counts):
        return "absent"
    if loaded == [(ref.version, ref.sha256)] and counts == [len(rows) for _, rows in s.tables]:
        return "same"
    if loaded and loaded != [(ref.version, ref.sha256)]:
        return "other:" + ", ".join(v for v, _ in loaded)
    return "partial"


def _held_list(db: Session) -> str | None:
    """The insurance list the database holds ("sample", "us"), or None when it holds none."""
    versions = db.scalars(select(InsurerReference.version)).all()
    return insurer_reference.list_of(versions[0]) if versions else None


def load(engine: Engine, *, dry_run: bool = False, insurance: str = "us") -> list[str]:
    """Load what is absent; one plain line per set. Refuses (nothing changed)
    on another version or list, or a half-loaded set."""
    sets, refs = _sets(insurance)
    lines: list[str] = []
    with Session(engine) as db, db.begin():
        held = _held_list(db)
        if held is not None and held != insurance:
            raise Refused(f"The database holds the {held} insurance list; the {insurance} list is not loaded over "
                          "it (the two never mix). Nothing was changed.")
        plan = []
        for s in sets:
            ref = refs["insurance tree" if s.version_table is InsurerReference else "geography"]
            state = _state(db, s, ref)
            if state.startswith("other:"):
                raise Refused(f"The database holds another {s.label.split()[0]} version ({state[6:]}); this code "
                              f"carries {ref.version}. Nothing was changed. `db upgrade-reference` moves it.")
            if state == "partial":
                raise Refused(f"The {s.label} is only partly loaded. Nothing was changed; restore the "
                              "database or empty those tables first.")
            plan.append((s, ref, state))
        for s, ref, state in plan:
            if state == "same":
                lines.append(f"{s.label}: already loaded.")
                continue
            total = sum(len(rows) for _, rows in s.tables)
            if dry_run:
                lines.append(f"{s.label}: would load {total} rows.")
                continue
            for model, rows in s.tables:
                for start in range(0, len(rows), BATCH):
                    db.execute(insert(model.__table__), rows[start:start + BATCH])
            db.execute(insert(s.version_table.__table__).values(version=ref.version, sha256=ref.sha256))
            lines.append(f"{s.label}: loaded {total} rows.")
    return lines


def _key_of(model) -> str:
    (col,) = model.__table__.primary_key.columns
    return col.name


def _pointers(table) -> list:
    """(table, column) pairs of every foreign key in the schema that points at `table`, other than the reference
    tables' own links to each other."""
    out = []
    for t in Base.metadata.sorted_tables:
        for fk in t.foreign_keys:
            if fk.column.table is table:
                out.append((t, fk.parent))
    return out


def _move(db: Session, s: _Set, plan: list[str], refused: list[str]) -> None:
    """Bring one set's tables to the new rows: insert, update, then delete what no row points at."""
    gone_by_model = []
    for model, rows in s.tables:
        pk = _key_of(model)
        cols = [c.name for c in model.__table__.columns]
        have = {r[pk]: r for r in (dict(m) for m in db.execute(select(model.__table__)).mappings())}
        want = {r[pk]: r for r in rows}
        new = [r for k, r in want.items() if k not in have]
        changed = [r for k, r in want.items() if k in have
                   and any(have[k].get(c) != r.get(c) for c in cols if c in r)]
        gone = sorted(set(have) - set(want))
        plan.append(f"{model.__tablename__}: {len(new)} new, {len(changed)} changed, {len(gone)} removed")
        for start in range(0, len(new), BATCH):
            db.execute(insert(model.__table__), new[start:start + BATCH])
        for r in changed:
            db.execute(update(model.__table__).where(model.__table__.c[pk] == r[pk])
                       .values({c: r[c] for c in cols if c in r and c != pk}))
        if gone:
            gone_by_model.append((model, pk, gone))
    for model, pk, gone in reversed(gone_by_model):
        used = 0
        for table, column in _pointers(model.__table__):
            for start in range(0, len(gone), BATCH):
                used += db.execute(select(func.count()).select_from(table)
                                   .where(column.in_(gone[start:start + BATCH]))).scalar_one()
        if used:
            refused.append(f"{used} rows still point at {model.__tablename__} rows the new version no longer has")
            continue
        for start in range(0, len(gone), BATCH):
            db.execute(delete(model.__table__).where(model.__table__.c[pk].in_(gone[start:start + BATCH])))


def upgrade(engine: Engine, *, apply: bool = False, insurance: str | None = None) -> list[str]:
    """Move each set to the version this code carries (see the module docstring). Lines in plain words.
    `insurance` names the list to load when the database holds none (default sample); a database that holds one
    list is never moved to the other."""
    with Session(engine) as db:
        held = _held_list(db)
    if held is not None and insurance is not None and held != insurance:
        raise Refused(f"The database holds the {held} insurance list; it is not moved to the {insurance} list "
                      "(the two never mix). Nothing was changed.")
    sets, refs = _sets(held or insurance or "sample")
    lines: list[str] = []
    with Session(engine) as db:
        tx = db.begin()
        try:
            for s in sets:
                ref = refs["insurance tree" if s.version_table is InsurerReference else "geography"]
                state = _state(db, s, ref)
                if state == "same":
                    lines.append(f"{s.label}: already at this version.")
                    continue
                if state == "partial":
                    raise Refused(f"The {s.label} is only partly loaded. Nothing was changed; restore the "
                                  "database or empty those tables first.")
                plan: list[str] = []
                refused: list[str] = []
                if state == "absent":
                    for model, rows in s.tables:
                        for start in range(0, len(rows), BATCH):
                            db.execute(insert(model.__table__), rows[start:start + BATCH])
                        plan.append(f"{model.__tablename__}: {len(rows)} new")
                    was = "nothing"
                else:
                    _move(db, s, plan, refused)
                    was = state[6:]
                if refused:
                    raise Refused(f"The {s.label} cannot replace {was}: " + "; ".join(refused)
                                  + ". Nothing was changed.")
                db.execute(delete(s.version_table.__table__))
                db.execute(insert(s.version_table.__table__).values(version=ref.version, sha256=ref.sha256))
                verb = "moved" if apply else "would move"
                lines.append(f"{s.label}: {verb} from {was} ({'; '.join(plan)}).")
            if apply:
                tx.commit()
            else:
                tx.rollback()
        except Exception:
            tx.rollback()
            raise
    return lines
