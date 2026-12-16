"""Add standard-list entries to every clinic's catalog.

One-off catalog step: for every organization except the core (master) organization and held clinics, add

  * a Specialty row for each `--names` name (vocab_key from the deployed vocabulary, is_active true), and
  * a Tag row for each `--tags` name (its vocabulary kind as tag_type, vocab_key from the vocabulary),

when that organization lacks one of the same name (lower-cased, trimmed). Add-only: nothing existing is changed.
Held clinics (`app.specialty_links.save_paths_write_links` false: specialty links off) are skipped and listed.
The master database gets its rows from its own tooling.

Dry run by default: prints the plan (per organization: the rows it would add) and changes nothing.
`--execute` writes in one transaction; `--undo-out FILE` (required with --execute) lists exactly the ids added.
`--run-undo FILE --execute` deletes those rows, each only if nothing links to it (office_specialties,
offices.specialty_id, practice/provider/subspecialty links, office/practice/provider tags, ...); a linked row is
refused with the reason and left in place.

The database address comes from the environment variable `--db-var` names (never printed). It runs through the
repo's guard (db_url_guard.classify_url): the shared directory project (DB_GUARD_SHARED_REF) is always refused;
production (DB_GUARD_PRODUCTION_REF) needs
`--production`, even for a dry run; SQLite only in tests (RFX_ADD_ENTRIES_ALLOW_SQLITE=1).

    python3 tools/add_standard_entries.py --db-var P0_URL --names "Home Health" --tags "In-Home Services"
    python3 tools/add_standard_entries.py --db-var P0_URL --names "Home Health" --tags "In-Home Services" \\
        --execute --undo-out /scratch/add-entries.undo.json
    python3 tools/add_standard_entries.py --db-var P0_URL --run-undo /scratch/add-entries.undo.json --execute
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
# Nothing here uses app.db's engine; keep any import from reaching a credential.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from sqlalchemy import create_engine, func, select, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import db_url_guard as _guard  # noqa: E402
from app import specialty_links as _specialty_links  # noqa: E402
from app import vocabulary as _vocab  # noqa: E402
from app.db import Base  # noqa: E402
from app.models import Organization, Specialty, Tag  # noqa: E402

TOOL = "add_standard_entries"
ALLOW_SQLITE_ENV = "RFX_ADD_ENTRIES_ALLOW_SQLITE"
TAG_KINDS = ("service", "procedure", "condition", "test", "subspecialty")


class Refused(Exception):
    """A guard said no. Nothing was changed."""


def _norm(name) -> str:
    return " ".join(str(name or "").split()).lower()


# -- the vocabulary ---------------------------------------------------------------------------------------------------

def vocab_specialty(name: str) -> tuple[str, str]:
    """(vocab_key, canonical) of a standard specialty; refuses a name the deployed vocabulary does not hold as one
    canonical specialty."""
    vocab = _vocab.load()
    hits = [(k, c) for k, c in vocab.lookup("specialty", name) if _norm(c) == _norm(name)]
    if len(hits) != 1:
        raise Refused(f"{name!r} is not one specialty of the deployed vocabulary")
    return hits[0]


def vocab_tag(name: str) -> tuple[str, str, str]:
    """(vocab_key, canonical, tag_type) of a standard tag."""
    vocab = _vocab.load()
    hits = []
    for kind in TAG_KINDS:
        hits += [(k, c, kind) for k, c in vocab.lookup(kind, name) if _norm(c) == _norm(name)]
    if len(hits) != 1:
        raise Refused(f"{name!r} is not one tag of the deployed vocabulary")
    return hits[0]


# -- the plan ---------------------------------------------------------------------------------------------------------

def target_orgs(db) -> tuple[list, list]:
    """(organizations to fill, held organizations skipped), by id. The core organization is never a target."""
    fill, held = [], []
    for org in db.query(Organization).order_by(Organization.id).all():
        if org.kind == "core":
            continue
        (fill if _specialty_links.save_paths_write_links(db, org.id) else held).append(org)
    return fill, held


def build_plan(db, names: list[str], tags: list[str]) -> dict:
    specs = [vocab_specialty(n) for n in names]
    tag_rows = [vocab_tag(n) for n in tags]
    fill, held = target_orgs(db)
    orgs = []
    for org in fill:
        have_s = {_norm(n) for (n,) in db.query(Specialty.name).filter(Specialty.org_id == org.id)}
        have_t = {_norm(n) for (n,) in db.query(Tag.name).filter(Tag.org_id == org.id)}
        adds_s = [{"name": c, "vocab_key": k} for k, c in specs if _norm(c) not in have_s]
        adds_t = [{"name": c, "vocab_key": k, "tag_type": t} for k, c, t in tag_rows if _norm(c) not in have_t]
        orgs.append({"org_id": org.id, "org": org.name, "specialties": adds_s, "tags": adds_t})
    return {"orgs": orgs, "held": [{"org_id": o.id, "org": o.name} for o in held]}


def print_plan(plan: dict, out) -> None:
    for o in plan["orgs"]:
        adds = [f"specialty {a['name']}" for a in o["specialties"]] + [f"tag {a['name']} ({a['tag_type']})"
                                                                       for a in o["tags"]]
        out(f"{o['org']}: " + (", ".join(adds) if adds else "nothing to add"))
    for h in plan["held"]:
        out(f"Skipped {h['org']}: a held clinic.")
    n_s = sum(len(o["specialties"]) for o in plan["orgs"])
    n_t = sum(len(o["tags"]) for o in plan["orgs"])
    out(f"Plan: {n_s} specialty row(s), {n_t} tag row(s) in {len(plan['orgs'])} organisation(s); "
        f"{len(plan['held'])} held skipped.")


def apply(db, names: list[str], tags: list[str], *, execute: bool, undo_out: str | None, out=print,
          db_label: str = "database") -> dict:
    """Plan, print, and (with execute) add the rows in one transaction; the undo file lists the ids added."""
    if execute and not undo_out:
        raise Refused("--execute needs --undo-out FILE (the ids it adds)")
    bind = db.get_bind()
    if not execute and bind is not None and bind.dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))
    out(f"Database: {db_label}")
    out("EXECUTE" if execute else "DRY RUN")
    plan = build_plan(db, names, tags)
    print_plan(plan, out)
    if not execute:
        db.rollback()
        return {"plan": plan, "added": None}
    added = {"specialties": [], "tags": []}
    try:
        for o in plan["orgs"]:
            for a in o["specialties"]:
                row = Specialty(org_id=o["org_id"], name=a["name"], abbreviation="", sort_order=0, is_active=True,
                                vocab_key=a["vocab_key"])
                db.add(row)
                db.flush()
                added["specialties"].append({"id": row.id, "org_id": o["org_id"], "name": a["name"]})
            for a in o["tags"]:
                abbr = (_vocab.load().entry(a["vocab_key"]).abbreviation or "") if _vocab.load().entry(
                    a["vocab_key"]) else ""
                row = Tag(org_id=o["org_id"], tag_type=a["tag_type"], name=a["name"], abbreviation=abbr,
                          is_active=True, vocab_key=a["vocab_key"])
                db.add(row)
                db.flush()
                added["tags"].append({"id": row.id, "org_id": o["org_id"], "name": a["name"]})
        doc = {"tool": TOOL, "written_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
               "names": names, "tags": tags, "added": added}
        Path(undo_out).parent.mkdir(parents=True, exist_ok=True)
        Path(undo_out).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        db.commit()
    except Exception:
        db.rollback()
        raise
    out(f"Added {len(added['specialties'])} specialty row(s) and {len(added['tags'])} tag row(s); "
        f"undo file written.")
    return {"plan": plan, "added": added}


# -- the undo ---------------------------------------------------------------------------------------------------------

def _referrers(table_name: str) -> list[tuple[str, str]]:
    """(table, column) pairs whose foreign key points at `table_name`.id, from the models' metadata, plus the
    link tables whose key is a bare column (no declared foreign key)."""
    pairs = set()
    for t in Base.metadata.tables.values():
        for fk in t.foreign_keys:
            if fk.column.table.name == table_name and fk.column.name == "id":
                pairs.add((t.name, fk.parent.name))
    col = "specialty_id" if table_name == "specialties" else "tag_id"
    for t in Base.metadata.tables.values():
        if t.name != table_name and col in t.columns:
            pairs.add((t.name, col))
    return sorted(pairs)


def _links(db, table_name: str, row_id: int) -> list[str]:
    found = []
    for table, col in _referrers(table_name):
        t = Base.metadata.tables[table]
        n = db.execute(select(func.count()).select_from(t).where(t.c[col] == row_id)).scalar()
        if n:
            found.append(f"{table}.{col} ({n})")
    return found


def run_undo(db, doc: dict, *, execute: bool, out=print) -> dict:
    """Delete exactly the rows the undo file lists, each only when nothing links to it; a linked row is refused
    (left in place) with its links named."""
    if not isinstance(doc, dict) or doc.get("tool") != TOOL:
        raise Refused("that file is not an add_standard_entries undo file")
    deleted, refused = [], []
    try:
        for table, model, key in (("specialties", Specialty, "specialties"), ("tags", Tag, "tags")):
            for item in doc.get("added", {}).get(key, []):
                row = db.get(model, item["id"])
                if row is None:
                    refused.append(f"{table} {item['id']} ({item['name']}): already gone")
                    continue
                if row.org_id != item["org_id"] or _norm(row.name) != _norm(item["name"]):
                    refused.append(f"{table} {item['id']} ({item['name']}): the row no longer reads what was added")
                    continue
                links = _links(db, table, row.id)
                if links:
                    refused.append(f"{table} {item['id']} ({item['name']}): linked from " + ", ".join(links))
                    continue
                db.delete(row)
                db.flush()
                deleted.append(f"{table} {item['id']} ({item['name']})")
        for line in deleted:
            out("Deleted " + line)
        for line in refused:
            out("Refused " + line)
        if execute:
            db.commit()
        else:
            db.rollback()
            out("Dry run of the undo. Nothing was changed.")
    except Exception:
        db.rollback()
        raise
    return {"deleted": deleted, "refused": refused}


# -- the database -----------------------------------------------------------------------------------------------------

def open_engine(db_var: str, *, production: bool):
    url = os.environ.get(db_var or "")
    if not url:
        raise Refused(f"the variable {db_var!r} holds no database address")
    try:
        shared_ref = _guard.shared_ref()
        if shared_ref and shared_ref in url.lower():
            raise Refused("that is the MASTER, the shared directory project: this step never touches it")
        role = _guard.classify_url(url)
    except _guard.DbUrlRefused as exc:
        raise Refused(f"database URL refused: {exc}") from None
    if role == _guard.MASTER:
        raise Refused("that is the MASTER, the shared directory project: this step never touches it")
    if role == _guard.PRODUCTION and not production:
        raise Refused("that is PRODUCTION: add --production to confirm (even for a dry run)")
    if production and role != _guard.PRODUCTION:
        raise Refused("--production given, but the URL is not production")
    if role == _guard.SQLITE and os.environ.get(ALLOW_SQLITE_ENV) != "1":
        raise Refused("SQLite is for tests only")
    label = {_guard.PRODUCTION: "PRODUCTION, the live database", _guard.LOCAL_POSTGRES: "local Postgres",
             _guard.SQLITE: "SQLite (tests)"}[role]
    engine = create_engine(url, connect_args={"connect_timeout": 10} if role != _guard.SQLITE else {},
                           hide_parameters=True)
    return engine, label


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db-var", required=True, help="the environment variable holding the database address")
    ap.add_argument("--names", nargs="*", default=[], help="standard specialty names to add")
    ap.add_argument("--tags", nargs="*", default=[], help="standard tag names to add")
    ap.add_argument("--execute", action="store_true", help="write; without it, a dry run")
    ap.add_argument("--undo-out", default=None, help="the undo file (required with --execute)")
    ap.add_argument("--run-undo", default=None, help="delete the rows an earlier run added (needs --execute to keep)")
    ap.add_argument("--production", action="store_true", help="confirm the database is production")
    args = ap.parse_args(argv)
    try:
        engine, label = open_engine(args.db_var, production=args.production)
        db = sessionmaker(bind=engine)()
        try:
            if args.run_undo:
                try:
                    doc = json.loads(Path(args.run_undo).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise Refused(f"cannot read an undo file at {args.run_undo}") from None
                out = run_undo(db, doc, execute=args.execute)
                return 1 if out["refused"] else 0
            if not args.names and not args.tags:
                raise Refused("name at least one --names or --tags entry")
            apply(db, args.names, args.tags, execute=args.execute, undo_out=args.undo_out, db_label=label)
        finally:
            db.close()
        print("Dry run. Nothing was changed." if not args.execute else "Done.")
        return 0
    except Refused as refusal:
        print(f"Refused: {refusal}")
        return 1
    except Exception as exc:  # never str(exc): it could carry a host or a password
        print(f"Error: {type(exc).__name__}. Nothing further was changed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
