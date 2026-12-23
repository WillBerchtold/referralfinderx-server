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
database points at them (an office's town); rows dropped together never hold
each other. If any such row is still in use, nothing is changed and the command
says how many. A clinic's own rows (offices, towns) are never touched, with two
exceptions: a town stored without its Census number gets it (`_number_towns`), and
a clinic's insurance plan or answer on an insurance node the new list
drops moves to the node the list names as its successor, or, with none, the
plan stays as the clinic's own, unlinked, with every office answer it showed
written onto it (`_release_insurance`); the output gives the counts. A set that is
absent is loaded; one at this version is left alone. Without --apply it is a
dry run. It keeps the insurance list the database holds (sample or us) and
moves it to this code's version of that list; it never switches lists.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .. import geo_reference, insurer_reference
from ..models import Base, GeoCounty, GeoPlace, GeoReference, GeoTown, InsuranceNode, InsurerReference, Office, Town
from .common import Refused

BATCH = 500


@dataclass
class _Set:
    label: str
    version_table: Any  # a model class
    tables: tuple  # (model, rows) in insert order
    successors: dict = None  # the insurance list's {dropped id: id that took its place}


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
        _Set(f"insurance tree {ins.version}", InsurerReference, ((InsuranceNode, ins.rows()),), ins.successors),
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
    """Bring one set's tables to the new rows: insert, update, then delete what no row points at. Rows dropped
    together never hold each other (an insurer and its lines, a county and its towns). On the insurance list a
    clinic's plan or answer on a dropped node does not hold it either: `_release_insurance` moves it first."""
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
            gone_by_model.append((model, pk, gone, have))
    dropped = {model.__table__: set(gone) for model, _pk, gone, _have in gone_by_model}
    for model, pk, gone, have in reversed(gone_by_model):
        if model is InsuranceNode:
            note = _release_insurance(db, set(gone), have, s.successors or {})
            if note:
                plan.append(note)
        used = 0
        for table, column in _pointers(model.__table__):
            (tpk,) = table.primary_key.columns
            for start in range(0, len(gone), BATCH):
                holders = db.scalars(select(tpk).where(column.in_(gone[start:start + BATCH]))).all()
                used += sum(1 for h in holders if h not in dropped.get(table, ()))
        if used:
            refused.append(f"{used} rows still point at {model.__tablename__} rows the new version no longer has")
            return
        self_links = [column.name for table, column in _pointers(model.__table__) if table is model.__table__]
        for group in _children_first(gone, have, self_links):
            for start in range(0, len(group), BATCH):
                db.execute(delete(model.__table__).where(model.__table__.c[pk].in_(group[start:start + BATCH])))


def _children_first(gone: list, have: dict, self_links: list[str]) -> list[list]:
    """`gone` in groups, deepest first, so a row is deleted only after the dropped rows below it (a line before its
    insurer). A table with no link to itself is one group."""
    if not self_links:
        return [gone]

    def depth(key, seen=()):
        parents = [have[key][c] for c in self_links if have[key].get(c) in have and have[key][c] not in seen]
        return 1 + max((depth(p, seen + (key,)) for p in parents), default=-1)

    by_depth: dict = {}
    for key in gone:
        by_depth.setdefault(depth(key), []).append(key)
    return [by_depth[d] for d in sorted(by_depth, reverse=True)]


def _release_insurance(db: Session, gone: set, have: dict, successors: dict) -> str:
    """Free the insurance nodes the new list drops from every clinic row that points at them, keeping what each
    clinic sees. A plan on a dropped line first gets, for each office, the answer the office read for it (its
    insurer's or network's answer, rolled up), written as the plan's own answer; then the plan moves to the line
    the new list names as the successor (taking that line's name), or, with none (or when the clinic already has
    that line, or a plan of that name), stays as the clinic's own plan, unlinked. A node answer on a dropped node
    moves to its successor, or, with none, is removed once its effect is written onto the plans it reached. One
    line of counts."""
    from .. import insurance_tree as tree_mod
    from ..models import InsurancePlan, OfficeInsuranceStatus, Status
    from ..models import OfficeInsuranceNodeAnswer as A

    tree = tree_mod.Tree((k, r.get("parent_id")) for k, r in have.items())
    live = {k: name for k, name in db.execute(select(InsuranceNode.id, InsuranceNode.name))}

    def successor(node):
        seen = set()
        while node in successors and node not in seen:
            seen.add(node)
            node = successors[node]
        return node if node in live and node not in gone else None

    plans = [p for start in range(0, len(gone), BATCH) for p in db.scalars(
        select(InsurancePlan).where(InsurancePlan.insurance_node_id.in_(sorted(gone)[start:start + BATCH])))]
    answers: dict = {}
    for org_id in {p.org_id for p in plans}:
        for office_id, node_id, status in db.execute(
                select(A.office_id, A.node_id, A.status).where(A.org_id == org_id)):
            answers.setdefault(org_id, {}).setdefault(office_id, {})[node_id] = status
    written = moved_plans = own_plans = 0
    for p in sorted(plans, key=lambda p: p.id):
        own = {o for (o,) in db.execute(select(OfficeInsuranceStatus.office_id)
                                        .where(OfficeInsuranceStatus.plan_id == p.id))}
        for office_id, held in sorted(answers.get(p.org_id, {}).items()):
            if office_id in own:
                continue
            status, _partial = tree_mod.roll_line(tree, p.insurance_node_id, None, held)
            if status is not None:
                db.execute(insert(OfficeInsuranceStatus.__table__).values(
                    office_id=office_id, plan_id=p.id, status=Status(status)))
                written += 1
        new = successor(p.insurance_node_id)
        taken = new is not None and db.scalar(select(func.count()).select_from(InsurancePlan).where(
            InsurancePlan.org_id == p.org_id, InsurancePlan.id != p.id,
            (InsurancePlan.insurance_node_id == new) | (InsurancePlan.name == live[new])))
        if new is not None and not taken:
            p.insurance_node_id, p.name = new, live[new]
            moved_plans += 1
        else:
            p.insurance_node_id = None
            own_plans += 1
    db.flush()
    moved_answers = removed_answers = 0
    rows = [r for start in range(0, len(gone), BATCH) for r in db.scalars(
        select(A).where(A.node_id.in_(sorted(gone)[start:start + BATCH])))]
    for a in rows:
        new = successor(a.node_id)
        clash = new is not None and db.scalar(select(func.count()).select_from(A).where(
            A.office_id == a.office_id, A.node_id == new))
        if new is not None and not clash:
            a.node_id = new
            moved_answers += 1
        else:
            db.delete(a)
            removed_answers += 1
    db.flush()
    if not (plans or rows):
        return ""
    return (f"clinic plans on dropped lines: {moved_plans} moved to the line that replaced theirs, {own_plans} kept "
            f"as the clinic's own (unlinked, answers kept); {written} office answers written onto those plans; "
            f"node answers on dropped nodes: {moved_answers} moved to the successor, {removed_answers} removed "
            f"after their effect was written")


def _number_towns(db: Session) -> int:
    """Gives each clinic town stored under a Census town's name without its number (by an earlier version's `seed`)
    that number, when one town of the state carries the name. Any other stays as it is and is found under each town
    of its name (app/geo_filter.py). A town spelled another way ("Saint Paul" for "St. Paul") gets it only when
    every office there came from the directory source: the clinic may have kept its own spelling on purpose. No office
    is moved: beside a town that holds the number already, the other spelling stays a town of its own. Its county is
    not read: it may be that of one of several offices. Returns how many got it."""
    from .. import geo_filter, geo_names

    here = db.query(Office.id).filter(Office.town_id == Town.id)
    seeded = and_(here.filter(Office.source_ref.isnot(None)).exists(), ~here.filter(Office.source_ref.is_(None)).exists())
    numbered = 0
    for town in db.query(Town).filter(Town.geoid.is_(None),
                                      or_(~geo_filter.own_town(Town), seeded)).order_by(Town.id).all():
        geoid = geo_names.only_town(town.name, town.state)
        if geoid and db.query(Town.id).filter(Town.org_id == town.org_id, Town.geoid == geoid).first() is None:
            town.geoid = geoid
            db.flush()
            numbered += 1
    return numbered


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
            numbered = _number_towns(db)
            if numbered:
                lines.append(f"{numbered} stored {'town' if numbered == 1 else 'towns'} "
                             f"{'got' if apply else 'would get'} {'its' if numbered == 1 else 'their'} Census number.")
            if apply:
                tx.commit()
            else:
                tx.rollback()
        except Exception:
            tx.rollback()
            raise
    return lines
