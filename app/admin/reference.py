"""`python -m app.admin db load-reference`: the shared reference data the API
reads, from the files vendored in `app/data/`:

* the insurance tree (`app/data/insurance/`, `app/insurer_reference.py`) into
  `insurance_nodes`, recorded in `insurer_reference`;
* the geography (`app/data/geo/`, `app/geo_reference.py`) into
  `geo_counties`, `geo_towns` and `geo_places`, recorded in `geo_reference`.

Each set is loaded when absent and skipped when the same version is already
there. Another version, or a set left half loaded, is refused with nothing
changed: moving a database from one version to the next is a schema-and-data
change for its own revision, not this command. Both sets load in one
transaction.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .. import geo_reference, insurer_reference
from ..models import GeoCounty, GeoPlace, GeoReference, GeoTown, InsuranceNode, InsurerReference
from .common import Refused

BATCH = 500


@dataclass
class _Set:
    label: str
    version_table: type
    tables: tuple  # (model, rows) in insert order


def _sets() -> tuple[list[_Set], dict]:
    ins = insurer_reference.load()
    geo = geo_reference.load()
    for name, ref, mod in (("insurance tree", ins, insurer_reference), ("geography", geo, geo_reference)):
        if ref.version != mod.PINNED_VERSION or ref.sha256 != mod.PINNED_SHA256:
            raise Refused(f"The vendored {name} file is not the pinned version {mod.PINNED_VERSION}.")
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


def load(engine: Engine, *, dry_run: bool = False) -> list[str]:
    """Load what is absent; one plain line per set. Refuses (nothing changed)
    on another version or a half-loaded set."""
    sets, refs = _sets()
    lines: list[str] = []
    with Session(engine) as db, db.begin():
        plan = []
        for s in sets:
            ref = refs["insurance tree" if s.version_table is InsurerReference else "geography"]
            state = _state(db, s, ref)
            if state.startswith("other:"):
                raise Refused(f"The database holds another {s.label.split()[0]} version ({state[6:]}); this code "
                              f"carries {ref.version}. Nothing was changed.")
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
