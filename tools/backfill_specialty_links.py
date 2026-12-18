"""Specialty links backfill: gives existing clinic rows their links and catalog keys.

Run by an administrator. Gives existing clinic rows their specialty links and catalog keys.
It never touches a row that already has a link (live or ended), so a re-run
and a retry are no-ops.

Dry run by default; `--execute` writes. Per organization, one transaction:
`kind='core'` and every organization where `save_paths_write_links` is False
(a held clinic: specialty links off) are skipped unless `--org <id> --include-held`.

The database URL (never printed): `--db-url env:<file>` reads only that
file's DATABASE_URL= line; a local Postgres URL may be given as is. SQLite
is refused outside tests (`RFX_BACKFILL_ALLOW_SQLITE=1`). The master is
always refused (its links are written by its own tooling); production needs
`--production`, even for a dry run.

Usage:
    python3 tools/backfill_specialty_links.py --db-url URL [--execute] [--production]
        [--org <id> --include-held] [--keep-text] [--ledger-dir DIR]
    python3 tools/backfill_specialty_links.py --db-url URL --undo-from FILE --execute
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
# Nothing here uses app.db's engine; keep any import from reaching a credential.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import db_url_guard as _guard  # noqa: E402
from sqlalchemy import create_engine, func, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.orm.attributes import flag_modified  # noqa: E402

from app import specialty_links as _links  # noqa: E402
from app import vocabulary as _vocab_mod  # noqa: E402
from app.models import (  # noqa: E402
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
    Tag,
)

ALLOW_SQLITE_ENV = "RFX_BACKFILL_ALLOW_SQLITE"

# These texts mean "no specialty" — no link, no catalog row, never printed
# as an unknown name, counted on their own line.
NO_SPECIALTY_TEXTS = frozenset({"", "null", "none", "n/a"})

TOOL = "backfill_specialty_links"


class Refused(Exception):
    """A guard said no. Nothing was changed."""


def _stamp_out(value):
    """An `updated_at` for the ledger (JSON holds no datetimes)."""
    return value.isoformat() if value is not None else None


def _stamp_in(value):
    """An `updated_at` from the ledger back to a datetime."""
    return datetime.fromisoformat(value) if isinstance(value, str) else value


# The four row kinds the backfill links: the row model, its link model and
# the column naming the row in it, oldest kind first.
_ROW_KINDS = (
    {"kind": "office", "row_model": Office, "link_model": OfficeSpecialty,
     "col": "office_id", "table": "offices", "link_table": "office_specialties"},
    {"kind": "practice", "row_model": Practice, "link_model": PracticeSpecialty,
     "col": "practice_id", "table": "practices", "link_table": "practice_specialties"},
    {"kind": "provider", "row_model": Provider, "link_model": ProviderSpecialty,
     "col": "provider_id", "table": "providers", "link_table": "provider_specialties"},
    {"kind": "subspecialty", "row_model": Subspecialty,
     "link_model": SubspecialtySpecialty, "col": "subspecialty_id",
     "table": "subspecialties", "link_table": "subspecialty_specialties"},
)

_CATALOG_TABLES = {
    "specialties": Specialty,
    "subspecialties": Subspecialty,
    "tags": Tag,
}

_LINK_TABLES = {
    "office_specialties": (OfficeSpecialty, "office_id"),
    "practice_specialties": (PracticeSpecialty, "practice_id"),
    "provider_specialties": (ProviderSpecialty, "provider_id"),
    "subspecialty_specialties": (SubspecialtySpecialty, "subspecialty_id"),
}


def _norm(text: str) -> str:
    return _vocab_mod.normalise(text or "")


def _no_specialty(text: str) -> bool:
    return _norm(text) in NO_SPECIALTY_TEXTS


# ---------------------------------------------------------------------------
# Run context.
# ---------------------------------------------------------------------------

class _Ctx:
    def __init__(self, vocab, *, keep_text: bool, out) -> None:
        self.vocab = vocab
        self.keep_text = keep_text
        self.out = out
        self.changes: list[dict] = []
        self.added_links: list[dict] = []
        self.added_rows: list[dict] = []
        self.changed_any = False
        # norm(canonical) -> [entries], per kind, canonical/joint rules only.
        self._canon: dict[str, dict[str, list]] = {}
        # norm(canonical) of every joint entry (any kind label it carries).
        self._joint_names: set[str] = set()
        # norm(canonical) + norm(spelling) of every reserved specialty entry.
        self._reserved_names: set[str] = set()
        for e in vocab.entries:
            # Only rule == "canonical" entries key catalog rows: a joint
            # entry's name is not a catalog row.
            if e.rule == "canonical":
                self._canon.setdefault(e.kind, {}).setdefault(_norm(e.canonical), []).append(e)
            elif e.rule != "joint":
                continue
            if e.rule == "joint":
                self._joint_names.add(_norm(e.canonical))
            if e.reserved and e.kind == "specialty":
                self._reserved_names.add(_norm(e.canonical))
                for spelling in e.replaces:
                    self._reserved_names.add(_norm(spelling))

    def emit(self, line: str) -> None:
        self.out(line)

    def record_change(self, table: str, org_id: str, row_id, before: dict, after: dict) -> None:
        if before == after:
            return
        self.changed_any = True
        self.changes.append({"table": table, "org_id": org_id, "id": row_id,
                             "before": dict(before), "after": dict(after)})

    def record_link(self, link_table: str, org_id: str,
                    row_id: int, specialty_id: int, *, is_main: bool, position: int) -> None:
        self.changed_any = True
        self.added_links.append({"table": link_table, "org_id": org_id,
                                 "row_id": row_id, "specialty_id": specialty_id,
                                 "is_main": bool(is_main), "position": int(position)})

    def record_row(self, table: str, org_id: str, row_id, values: dict) -> None:
        self.changed_any = True
        self.added_rows.append({"table": table, "org_id": org_id, "id": row_id,
                                "values": dict(values)})


# ---------------------------------------------------------------------------
# Catalog lookups.
# ---------------------------------------------------------------------------

def _keyed_row(db, org_id: str, key: str):
    return db.query(Specialty).filter(
        Specialty.org_id == org_id, Specialty.vocab_key == key).first()


def _keyless_same_name(db, org_id: str, canonical: str) -> list:
    """Keyless catalog rows whose name is the canonical (normalise-equal)."""
    want = _norm(canonical)
    return [r for r in db.query(Specialty).filter(
        Specialty.org_id == org_id,
        func.lower(Specialty.name) == canonical.strip().lower(),
        Specialty.vocab_key.is_(None)).order_by(Specialty.id).all()
        if _norm(r.name) == want]


def _own_row(db, org_id: str, name: str):
    """The org's own catalog row of that name (case-insensitive), if any."""
    key = (name or "").strip()
    if not key:
        return None
    return db.query(Specialty).filter(
        Specialty.org_id == org_id, func.lower(Specialty.name) == key.lower()).order_by(
        Specialty.is_active.desc(), Specialty.id).first()


def _resolve_member(db, org_id: str, ctx: _Ctx, key: str, canonical: str):
    """The catalog id for one vocabulary member: its row by key, else the one
    keyless same-name row (keyed), else a created `name=canonical` row. Two or
    more keyless same-name rows answer None: a third copy would be wrong data,
    so the caller links nothing until they are merged."""
    found = _keyed_row(db, org_id, key)
    if found is not None:
        return found.id, False
    same = _keyless_same_name(db, org_id, canonical)
    if len(same) == 1:
        before = {"vocab_key": same[0].vocab_key}
        same[0].vocab_key = key
        db.flush()
        ctx.record_change("specialties", org_id, same[0].id, before, {"vocab_key": key})
        return same[0].id, False
    if len(same) >= 2:
        return None, False
    row = Specialty(org_id=org_id, name=canonical, vocab_key=key)
    db.add(row)
    db.flush()
    ctx.record_row("specialties", org_id, row.id,
                   {"name": canonical, "vocab_key": key, "is_active": True})
    return row.id, True


def _note_inactive(db, org_id: str, report: dict, spec_id: int, display: str) -> None:
    """Remember a link to an inactive catalog row so the report says so."""
    row = db.query(Specialty).filter(
        Specialty.org_id == org_id, Specialty.id == spec_id).first()
    if row is not None and not row.is_active:
        report["inactive"].append(display)


# ---------------------------------------------------------------------------
# Step 2: keys.
# ---------------------------------------------------------------------------

def _key_candidates(ctx: _Ctx, kind: str, name: str) -> list:
    """Entries of `kind` whose canonical normalise-equals `name`."""
    return ctx._canon.get(kind, {}).get(_norm(name), [])


def _assign_keys(db, org, ctx: _Ctx, report: dict) -> None:
    """Step 2: a null-vocab_key catalog row whose name equals
    the canonical of exactly one entry of its kind gets that key. Two rows of
    one org wanting one key both stay null. A replaces-only row is never
    keyed (its name equals no canonical)."""
    plan = [  # (table, kind-of, rows with a null key)
        ("specialties", "specialty", db.query(Specialty).filter(
            Specialty.org_id == org.id, Specialty.vocab_key.is_(None)).all()),
        ("subspecialties", "subspecialty", db.query(Subspecialty).filter(
            Subspecialty.org_id == org.id, Subspecialty.vocab_key.is_(None)).all()),
    ]
    tags = db.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key.is_(None)).all()
    by_type: dict[str, list] = {}
    for t in tags:
        by_type.setdefault(t.tag_type, []).append(t)
    for tag_type, rows in by_type.items():
        plan.append(("tags", tag_type, rows))

    for table, kind, rows in plan:
        # key -> [row] wanting it; keys already held count as taken.
        wanters: dict[str, list] = {}
        for row in rows:
            hits = _key_candidates(ctx, kind, row.name)
            if len(hits) != 1:
                continue
            wanters.setdefault(hits[0].key, []).append(row)
        for key, contenders in sorted(wanters.items()):
            model = _CATALOG_TABLES[table]
            held = db.query(model).filter(
                model.org_id == org.id, model.vocab_key == key).first()
            if held is not None or len(contenders) != 1:
                report["keys_left_null"] += len(contenders)
                report["keys_null_names"].append(
                    f'"{contenders[0].name}" ({key}) x{len(contenders)}')
                continue
            row = contenders[0]
            before = {"vocab_key": row.vocab_key}
            row.vocab_key = key
            db.flush()
            ctx.record_change(table, org.id, row.id, before, {"vocab_key": key})
            report["keys_set"] += 1


# ---------------------------------------------------------------------------
# Step 3: links.
# ---------------------------------------------------------------------------

def _has_any_link(db, link_model, col: str, org_id: str, row_id: int) -> bool:
    return db.query(link_model).filter(
        link_model.org_id == org_id, getattr(link_model, col) == row_id).first() is not None


def _office_name(db, office) -> tuple[str | None, bool]:
    """(name, usable): an office's specialty comes from its TEXT, never from
    a stale `specialty_id` (a clinic's own tools may not rewrite the id on
    a text edit). A non-blank, non-null-like text resolves the text (the id is
    ignored); a blank text resolves through `specialty_id` when set; a
    null-like text (`null`/`none`/`n/a`, NO_SPECIALTY_TEXTS) means no
    specialty, even with an id set."""
    text = (office.specialty or "")
    if not text.strip():
        if office.specialty_id is not None:
            found = db.query(Specialty).filter(
                Specialty.org_id == office.org_id,
                Specialty.id == office.specialty_id).first()
            if found is not None:
                return found.name, True
        return None, False
    if _no_specialty(text):
        return None, False
    return text.strip(), True


def _disagree(ctx: _Ctx, text: str, id_name: str) -> bool:
    """The office text resolves to a different canonical than its id's row."""
    text_hits = ctx.vocab.lookup("specialty", text)
    id_hits = ctx.vocab.lookup("specialty", id_name)
    text_canon = {_norm(c) for _, c in text_hits} if text_hits else {_norm(text)}
    id_canon = {_norm(c) for _, c in id_hits} if id_hits else {_norm(id_name)}
    return text_canon.isdisjoint(id_canon)


def _duplicate_line(db, org_id: str, ctx: _Ctx, report: dict, canonical: str) -> None:
    """Record duplicate keyless same-name rows: nothing is created or linked
    for that name until they are merged."""
    n = len(_keyless_same_name(db, org_id, canonical))
    report["duplicates"].append(f'"{canonical}" x{n}')
    ctx.emit(f'  duplicate catalog rows "{canonical}" x{n}: merge first')


def _link_targets(db, org_id: str, ctx: _Ctx, report: dict, name: str):
    """Resolve `name` to `[(catalog_id, text_or_None)]`, main first, or None
    when the row stays unlinked (reserved: printed; duplicates: printed;
    unknown: the org's own row, created as POST /specialties does when not
    reserved). A None text means the row keeps its own text: the capitals of
    unknown text are never changed."""
    hits = ctx.vocab.lookup("specialty", name)
    if len(hits) == 1:
        key, canonical = hits[0]
        got = ctx.vocab.entry(key)
        if got is not None and got.reserved:
            report["reserved"].append(name)
            ctx.emit(f'  reserved "{name}" left unlinked (reserved entry {key})')
            return None
        spec_id, created = _resolve_member(db, org_id, ctx, key, canonical)
        if spec_id is None:
            _duplicate_line(db, org_id, ctx, report, canonical)
            return None
        if created:
            report["created"].append(f'specialty "{canonical}"')
        _note_inactive(db, org_id, report, spec_id, canonical)
        return [(spec_id, canonical)]
    if len(hits) > 1:
        out = []
        for key, canonical in hits:
            got = ctx.vocab.entry(key)
            if got is not None and got.reserved:
                continue
            spec_id, created = _resolve_member(db, org_id, ctx, key, canonical)
            if spec_id is None:
                _duplicate_line(db, org_id, ctx, report, canonical)
                continue
            if created:
                report["created"].append(f'specialty "{canonical}"')
            _note_inactive(db, org_id, report, spec_id, canonical)
            out.append((spec_id, canonical))
        if not out:
            report["reserved"].append(name)
            ctx.emit(f'  reserved "{name}" left unlinked (every member is reserved)')
            return None
        report["joints"].append(f'"{name}" -> ' + " + ".join(
            c for _, c in out) + f" ({out[0][1]} main)")
        return out
    own = _own_row(db, org_id, name)
    if own is not None:
        # Counted once in the per-org summary with its count (never per row).
        report["unknown"].append(name)
        _note_inactive(db, org_id, report, own.id, own.name)
        return [(own.id, None)]
    if _norm(name) in ctx._reserved_names:
        report["reserved"].append(name)
        ctx.emit(f'  reserved "{name}" left unlinked (reserved name, never created)')
        return None
    row = Specialty(org_id=org_id, name=name.strip())
    db.add(row)
    db.flush()
    ctx.record_row("specialties", org_id, row.id,
                   {"name": row.name, "vocab_key": None, "is_active": True})
    report["created"].append(f'specialty "{row.name}"')
    # Counted once in the per-org summary with its count (never per row).
    report["unknown"].append(name)
    return [(row.id, row.name)]


def _link_row(db, org, ctx: _Ctx, spec: dict, row, targets: list, report: dict) -> None:
    """Link one zero-link row to resolved `[(catalog_id, text_or_None)]`; the
    main column follows. A None text keeps the row's own text. The row's
    `updated_at` moves with the write (rehearsal W1), so it is ledgered with
    the change and restored by the undo; tables without one are untouched."""
    ids = [sid for sid, _ in targets]
    main_id = ids[0]
    stamps = hasattr(row, "updated_at")
    if isinstance(row, Office):
        before = {"specialty": row.specialty, "specialty_id": row.specialty_id}
        if stamps:
            before["updated_at"] = _stamp_out(row.updated_at)
        _links.set_specialty_ids(db, org.id, row, ids, main_id=main_id)
        # The text stays what `set_specialty_ids` wrote -- the main catalog
        # row's own name, so a steward's rename wins (a newly created row is
        # already the canonical). Only --keep-text, or a None target text
        # (the row's own unknown wording, capitals untouched), restores the
        # office's own text.
        if ctx.keep_text or targets[0][1] is None:
            row.specialty = before["specialty"] or ""
        db.flush()
        after = {"specialty": row.specialty, "specialty_id": row.specialty_id}
        if stamps:
            db.refresh(row, ["updated_at"])
            after["updated_at"] = _stamp_out(row.updated_at)
        if before != after and before["specialty"] != after["specialty"] \
                and _norm(before["specialty"] or "") != _norm(after["specialty"] or ""):
            report["rewrites"].append(f'"{before["specialty"]}" -> "{after["specialty"]}"')
        ctx.record_change("offices", org.id, row.id, before, after)
    else:
        before = {"specialty_id": row.specialty_id}
        if stamps:
            before["updated_at"] = _stamp_out(row.updated_at)
        _links.set_specialty_ids(db, org.id, row, ids, main_id=main_id)
        db.flush()
        after = {"specialty_id": row.specialty_id}
        if stamps:
            db.refresh(row, ["updated_at"])
            after["updated_at"] = _stamp_out(row.updated_at)
        ctx.record_change(spec["table"], org.id, row.id, before, after)
    for position, sid in enumerate(ids):
        ctx.record_link(spec["link_table"], org.id, row.id, sid,
                        is_main=(sid == main_id), position=position)


def _backfill_kind(db, org, ctx: _Ctx, spec: dict, report: dict) -> None:
    link_model, col = spec["link_model"], spec["col"]
    rows = db.query(spec["row_model"]).filter(
        spec["row_model"].org_id == org.id).order_by(spec["row_model"].id).all()
    before_total = db.query(link_model).filter(link_model.org_id == org.id).count()
    kind = spec["kind"]
    kb = {"rows": 0, "skipped_linked": 0, "links_before": before_total,
          "links_after": before_total, "mainless_before": 0, "mainless_after": 0}
    for row in rows:
        if kind == "office":
            name, usable = _office_name(db, row)
            if not usable:
                # Blank and null-like texts count here too (empty counts).
                report["no_specialty"] += 1
                continue
            raw = (row.specialty or "").strip()
            # Only text-driven offices can disagree: blank texts fall back
            # to the id, null-like texts link nothing.
            if raw and not _no_specialty(raw) and row.specialty_id is not None:
                id_row = db.query(Specialty).filter(
                    Specialty.org_id == org.id,
                    Specialty.id == row.specialty_id).first()
                if id_row is not None and _disagree(ctx, raw, id_row.name):
                    report["disagree"] += 1
            targets = _link_targets(db, org.id, ctx, report, name)
        else:
            if row.specialty_id is None:
                continue
            pointed = db.query(Specialty).filter(
                Specialty.org_id == org.id, Specialty.id == row.specialty_id).first()
            if pointed is None:
                report["unknown"].append(f"{kind} #{row.id}: specialty_id "
                                        f"{row.specialty_id} has no catalog row")
                kb["mainless_after"] += 1
                continue
            if not ctx.vocab.lookup("specialty", pointed.name):
                # No vocabulary hit: stay on the row's own catalog row, never
                # re-pointed by name (not even one differing only in capitals).
                # Counted once in the per-org summary (never per row).
                report["unknown"].append(pointed.name)
                targets = [(pointed.id, None)]
            else:
                targets = _link_targets(db, org.id, ctx, report, pointed.name)
        kb["rows"] += 1
        if _has_any_link(db, link_model, col, org.id, row.id):
            kb["skipped_linked"] += 1
            continue
        kb["mainless_before"] += 1
        if not targets:
            kb["mainless_after"] += 1
            continue
        _link_row(db, org, ctx, spec, row, targets, report)
    after_total = db.query(link_model).filter(link_model.org_id == org.id).count()
    kb["links_after"] = after_total
    for key in ("rows", "skipped_linked", "links_before", "links_after",
                "mainless_before", "mainless_after"):
        report[key] += kb[key]
    report["by_kind"][kind] = kb


# ---------------------------------------------------------------------------
# Step 4: retire orphaned joint/combined rows.
# ---------------------------------------------------------------------------

def _is_rewritten_name(ctx: _Ctx, name: str) -> bool:
    """A joint entry's name or a spelling the vocabulary rewrites."""
    if _norm(name) in ctx._joint_names:
        return True
    hits = ctx.vocab.lookup("specialty", name)
    if not hits:
        return False
    return all(_norm(name) != _norm(canonical) for _, canonical in hits)


def _referenced(db, org_id: str, spec_id: int) -> bool:
    if db.query(Office.id).filter(
            Office.org_id == org_id, Office.specialty_id == spec_id).first():
        return True
    if db.query(Practice.id).filter(
            Practice.org_id == org_id, Practice.specialty_id == spec_id).first():
        return True
    if db.query(Provider.id).filter(
            Provider.org_id == org_id, Provider.specialty_id == spec_id).first():
        return True
    if db.query(Subspecialty.id).filter(
            Subspecialty.org_id == org_id, Subspecialty.specialty_id == spec_id).first():
        return True
    for link_model, _col in _LINK_TABLES.values():
        if db.query(link_model).filter(
                link_model.org_id == org_id,
                link_model.specialty_id == spec_id).first():
            return True
    return False


def _retire_orphans(db, org, ctx: _Ctx, report: dict) -> None:
    rows = db.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.is_active.is_(True)).order_by(Specialty.id).all()
    for row in rows:
        if not _is_rewritten_name(ctx, row.name):
            continue
        if _referenced(db, org.id, row.id):
            continue
        before = {"is_active": True}
        row.is_active = False
        db.flush()
        ctx.record_change("specialties", org.id, row.id, before, {"is_active": False})
        report["retired"].append(f'specialty "{row.name}"')
        ctx.emit(f'  retired "{row.name}" (nothing points at it; never deleted)')


# ---------------------------------------------------------------------------
# One organization, one transaction's worth of work.
# ---------------------------------------------------------------------------

def _new_report() -> dict:
    return {"rows": 0, "skipped_linked": 0, "links_before": 0, "links_after": 0,
            "mainless_before": 0, "mainless_after": 0, "no_specialty": 0,
            "disagree": 0,
            "keys_set": 0, "keys_left_null": 0, "keys_null_names": [],
            "joints": [], "rewrites": [], "unknown": [], "reserved": [],
            "created": [], "retired": [], "duplicates": [], "inactive": [],
            "by_kind": {}}


def _pg_guard(db, lock_key: str = TOOL) -> None:
    """Bounded production writes: on Postgres every connection gets a
    statement timeout and a lock timeout, and the run takes one advisory lock
    (its key); elsewhere this is a no-op (tests). SET LOCAL, never
    session-level: the pooler."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.execute(text("SET LOCAL statement_timeout = '60s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock_key})


def _process_org(db, org, ctx: _Ctx) -> dict:
    """Steps 2-4 for one organization, in order. The caller
    owns the transaction: commit per org on success, rollback on failure."""
    report = _new_report()
    ctx.emit(f"{org.name} ({org.id}):")
    _assign_keys(db, org, ctx, report)
    for spec in _ROW_KINDS:
        _backfill_kind(db, org, ctx, spec, report)
    _retire_orphans(db, org, ctx, report)
    ctx.emit(f"  office/practice/provider/subspec rows with a main column: {report['rows']}, "
             f"skipped (already linked): {report['skipped_linked']}")
    ctx.emit(f"  links before/after: {report['links_before']} -> {report['links_after']}; "
             f"rows with a main column and no main link before/after: "
             f"{report['mainless_before']} -> {report['mainless_after']}")
    for spec in _ROW_KINDS:
        kb = report["by_kind"].get(spec["kind"], {})
        ctx.emit(f"  {spec['table']}: rows {kb.get('rows', 0)}, "
                 f"skipped (already linked) {kb.get('skipped_linked', 0)}; "
                 f"links {kb.get('links_before', 0)} -> {kb.get('links_after', 0)}; "
                 f"mainless {kb.get('mainless_before', 0)} -> {kb.get('mainless_after', 0)}")
    for line in report["joints"]:
        ctx.emit(f"  joint split {line}")
    for line in sorted(set(report["duplicates"])):
        ctx.emit(f"  duplicates to merge first: {line}")
    for line in sorted(set(report["rewrites"])):
        ctx.emit(f"  text rewrite {line}")
    counts: dict[str, int] = {}
    for name in report["unknown"]:
        counts[name] = counts.get(name, 0) + 1
    for name in sorted(counts):
        ctx.emit(f'  unknown "{name}" x{counts[name]} (own catalog row; text unchanged)')
    for name in sorted(set(report["reserved"])):
        ctx.emit(f'  reserved "{name}" left unlinked')
    for name in sorted(set(report["inactive"])):
        ctx.emit(f'  linked to inactive "{name}"')
    for line in sorted(set(report["created"])):
        ctx.emit(f"  created {line}")
    for line in sorted(set(report["retired"])):
        ctx.emit(f"  made inactive {line}")
    ctx.emit(f"  keys set: {report['keys_set']}, keys left null: {report['keys_left_null']}")
    for line in sorted(set(report["keys_null_names"])):
        ctx.emit(f"  key left null: {line}")
    if report["no_specialty"]:
        ctx.emit(f"  no specialty text (null/none/n/a/blank): {report['no_specialty']} "
                 f"(no link, no catalog row)")
    ctx.emit(f"  offices whose text and specialty id disagree: {report['disagree']}")
    return report


def _org_selected(db, org, *, org_id, include_held) -> tuple[bool, str]:
    """(selected, skip_reason). Core is always skipped; a held clinic runs
    only as `--org <id> --include-held`."""
    if org.kind == "core":
        return False, "kind=core"
    if _links.save_paths_write_links(db, org.id):
        return True, ""
    if org_id is not None and org.id == org_id and include_held:
        return True, ""
    return False, "held clinic (needs --org <id> --include-held)"


def _write_ledger(ledger_path, *, dry_run: bool, org_ids: list, skipped: list,
                  ctx: _Ctx, complete: bool) -> None:
    """Write the ledger: before the first org (`complete: false`), rewritten
    after each org commits with only the committed orgs' entries, and closed
    (`complete: true`) at the end."""
    payload = {"tool": TOOL, "dry_run": dry_run,
               "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "complete": bool(complete),
               "org_ids": list(org_ids), "skipped_org_ids": sorted(skipped),
               "changes": list(ctx.changes), "added_links": list(ctx.added_links),
               "added_rows": list(ctx.added_rows)}
    Path(ledger_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                                 encoding="utf-8")


def backfill_db(db, *, org_id=None, include_held=False, keep_text=False,
                execute=True, ledger_path=None, out=None) -> dict:
    """Run the backfill on an open session. Commits per organization when
    `execute`, rolls every organization back otherwise (dry run). The ledger
    is written before the first org and rewritten after each org commits, so
    an interrupted run still undoes the orgs it committed. Raises Refused on
    guard failures."""
    if include_held and org_id is None:
        raise Refused("--include-held needs --org <id>")
    out = out or (lambda line: print(line))
    vocab = _vocab_mod.load()
    ctx = _Ctx(vocab, keep_text=keep_text, out=out)
    orgs = db.query(Organization).order_by(Organization.name, Organization.id).all()
    if org_id is not None and all(o.id != org_id for o in orgs):
        raise Refused(f"unknown organization {org_id!r}")
    reports: dict[str, dict] = {}
    skipped: list[str] = []
    committed: list[str] = []
    todo = [o for o in orgs if org_id is None or o.id == org_id]
    if ledger_path is not None and todo:
        _write_ledger(ledger_path, dry_run=not execute, org_ids=[], skipped=skipped,
                      ctx=ctx, complete=False)
    for org in todo:
        selected, reason = _org_selected(db, org, org_id=org_id, include_held=include_held)
        if not selected:
            out(f"skip {org.name} ({org.id}): {reason}")
            skipped.append(org.id)
            continue
        mark = (len(ctx.changes), len(ctx.added_links), len(ctx.added_rows))
        try:
            _pg_guard(db)
            reports[org.id] = _process_org(db, org, ctx)
            if execute:
                db.commit()
                committed.append(org.id)
                if ledger_path is not None:
                    _write_ledger(ledger_path, dry_run=False, org_ids=sorted(committed),
                                  skipped=skipped, ctx=ctx, complete=False)
            else:
                db.rollback()
        except Exception as exc:
            db.rollback()
            del ctx.changes[mark[0]:]
            del ctx.added_links[mark[1]:]
            del ctx.added_rows[mark[2]:]
            reports.pop(org.id, None)
            if ledger_path is not None:
                _write_ledger(ledger_path, dry_run=not execute,
                              org_ids=sorted(committed), skipped=skipped,
                              ctx=ctx, complete=False)
                out(f"error {type(exc).__name__} in org {org.id} ({org.name}); "
                    f"{len(committed)} orgs changed; ledger {ledger_path}")
            raise
    changed = ctx.changed_any
    if ledger_path is not None:
        _write_ledger(ledger_path, dry_run=not execute, org_ids=sorted(committed),
                      skipped=skipped, ctx=ctx, complete=True)
        if execute and not changed:
            # A re-run that changes nothing says so; the committed-org count
            # is not a change count.
            out("Nothing to do: 0 orgs changed")
        else:
            out(f"{len(committed) if execute else 0} orgs changed; ledger {ledger_path}")
    elif not changed:
        # The same, without a ledger path.
        out("Nothing to do: 0 orgs changed")
    elif not execute:
        out("nothing to do")
    else:
        out(f"{len(reports)} orgs changed (no ledger written)")
    return {"orgs": reports, "skipped": skipped, "changed": changed}


# ---------------------------------------------------------------------------
# Undo.
# ---------------------------------------------------------------------------

def _undo_get(db, model, org_id: str, row_id):
    return db.query(model).filter(
        model.org_id == org_id, model.id == row_id).first()


# (link table, row model, link model, row id column) for the reference scan.
_UNDO_REFS = (
    ("offices", Office, OfficeSpecialty, "office_id"),
    ("practices", Practice, PracticeSpecialty, "practice_id"),
    ("providers", Provider, ProviderSpecialty, "provider_id"),
    ("subspecialties", Subspecialty, SubspecialtySpecialty, "subspecialty_id"),
)


def undo_db(db, ledger: dict, *, execute=True, out=None) -> dict:
    """Restore exactly what `ledger` records. Refuses (changing nothing) when
    the ledger is a dry run or any ledgered row changed since."""
    out = out or (lambda line: print(line))
    if not isinstance(ledger, dict) or ledger.get("tool") != TOOL:
        raise Refused("that file is not a backfill_specialty_links ledger")
    if ledger.get("dry_run"):
        raise Refused("that ledger is a dry run; nothing was changed, nothing to undo")
    undone = {"rows": 0, "links": 0, "added_rows": 0}

    _ROW_MODELS = {"offices": Office, "practices": Practice,
                   "providers": Provider, "subspecialties": Subspecialty}

    def verify() -> None:
        for change in ledger.get("changes", []):
            model = _CATALOG_TABLES.get(change["table"]) or _ROW_MODELS.get(change["table"])
            if model is None:
                raise Refused(f"ledger names an unknown table {change['table']!r}")
            row = _undo_get(db, model, change["org_id"], change["id"])
            if row is None:
                raise Refused(f"ledgered {change['table']} #{change['id']} is gone; "
                              f"refusing to undo a moved database")
            current = {col: (_stamp_out(getattr(row, col)) if col == "updated_at"
                             else getattr(row, col)) for col in change["after"]}
            if current != change["after"]:
                raise Refused(f"ledgered {change['table']} #{change['id']} changed since "
                              f"the backfill; refusing to undo")
        for added in ledger.get("added_rows", []):
            if added["table"] not in _CATALOG_TABLES:
                raise Refused(f"ledger names an unknown table {added['table']!r}")
            row = _undo_get(db, _CATALOG_TABLES[added["table"]], added["org_id"], added["id"])
            if row is None:
                raise Refused(f"ledgered added {added['table']} #{added['id']} is gone; "
                              f"refusing to undo a moved database")
            current = {col: getattr(row, col) for col in added["values"]}
            if current != added["values"]:
                raise Refused(f"ledgered added {added['table']} #{added['id']} changed since "
                              f"the backfill; refusing to undo")
            # (a) the added row must have no references from outside the
            # ledger: any row or link pointing at it that the backfill did not
            # write is someone's data since, and deleting the row would crash
            # (or cascade) instead of restoring.
            ledgered_rows = {(c["table"], c["org_id"], c["id"])
                             for c in ledger.get("changes", [])}
            ledgered_links = {(l["table"], l["org_id"], l["row_id"], l["specialty_id"])
                              for l in ledger.get("added_links", [])}
            for table, row_model, link_model, col in _UNDO_REFS:
                for (rid,) in db.query(row_model.id).filter(
                        row_model.org_id == added["org_id"],
                        row_model.specialty_id == added["id"]).all():
                    if (table, added["org_id"], rid) not in ledgered_rows:
                        raise Refused(f"ledgered added {added['table']} #{added['id']} "
                                      f"is now used by {table} #{rid}; refusing to undo")
                for link in db.query(link_model).filter(
                        link_model.org_id == added["org_id"],
                        link_model.specialty_id == added["id"]).all():
                    if (link_model.__tablename__, added["org_id"],
                            getattr(link, col), added["id"]) not in ledgered_links:
                        raise Refused(f"ledgered added {added['table']} #{added['id']} "
                                      f"is now used by a new link; refusing to undo")
        # (b) every ledgered row's links must still be exactly the ledgered
        # ones: extra links added since belong to someone, not to this undo.
        wanted: dict[tuple, list] = {}
        for link in ledger.get("added_links", []):
            wanted.setdefault(
                (link["table"], link["org_id"], link["row_id"]), []).append(
                (link["specialty_id"], bool(link["is_main"]), link["position"]))
        touched = set(wanted)
        for change in ledger.get("changes", []):
            for table, _row_model, link_model, _col in _UNDO_REFS:
                if change["table"] == table:
                    touched.add((link_model.__tablename__, change["org_id"], change["id"]))
        for table, org_id, row_id in sorted(touched):
            link_model, col = _LINK_TABLES[table]
            live = sorted(
                (l.specialty_id, bool(l.is_main), l.position)
                for l in db.query(link_model).filter(
                    link_model.org_id == org_id,
                    getattr(link_model, col) == row_id).all())
            if live != sorted(wanted.get((table, org_id, row_id), [])):
                raise Refused(f"ledgered {table} row {row_id} gained or lost links "
                              f"since the backfill; refusing to undo")

    verify()
    if not execute:
        out("undo dry run: the ledger verifies; nothing was changed")
        return undone
    # Verified whole ledgers undo in one transaction: never a partial undo.
    _pg_guard(db)
    try:
        for change in ledger.get("changes", []):
            model = _CATALOG_TABLES.get(change["table"]) or _ROW_MODELS[change["table"]]
            row = _undo_get(db, model, change["org_id"], change["id"])
            for col, value in change["before"].items():
                # updated_at is restored exactly (the explicit
                # value wins over the column's onupdate); other columns as
                # before.
                setattr(row, col, _stamp_in(value) if col == "updated_at" else value)
                if col == "updated_at":
                    # A catch-up in the row's own second ledgers before ==
                    # after; the ORM then drops the equal value from the
                    # UPDATE and onupdate stamps the undo's second instead.
                    # Flag it so the ledgered stamp is always written.
                    flag_modified(row, col)
            undone["rows"] += 1
        for link in ledger.get("added_links", []):
            model, col = _LINK_TABLES[link["table"]]
            found = db.query(model).filter(
                model.org_id == link["org_id"],
                getattr(model, col) == link["row_id"],
                model.specialty_id == link["specialty_id"]).first()
            db.delete(found)
            undone["links"] += 1
        for added in ledger.get("added_rows", []):
            row = _undo_get(db, _CATALOG_TABLES[added["table"]], added["org_id"], added["id"])
            db.delete(row)
            undone["added_rows"] += 1
        db.flush()
        db.commit()
    except Exception:
        db.rollback()
        raise
    out(f"undone: {undone['rows']} rows restored, {undone['links']} links and "
        f"{undone['added_rows']} catalog rows removed")
    return undone


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------

def _read_env_url(path_str: str) -> str:
    for raw in Path(path_str).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            if key.strip() == "DATABASE_URL":
                return value.strip().strip('"').strip("'")
    raise Refused(f"no DATABASE_URL= line in {path_str}")


def _db_name(url: str) -> str:
    try:
        from sqlalchemy.engine import make_url

        name = make_url(url).database or "database"
        return os.path.basename(name) or "database"
    except Exception:  # noqa: BLE001 -- a filename is only a label
        return "database"


def open_engine(db_url: str, *, production: bool):
    """An engine for a clinic database. The master is always refused; SQLite
    only with RFX_BACKFILL_ALLOW_SQLITE=1 (tests); production only with
    --production, even for a dry run."""
    url = _read_env_url(db_url[4:]) if db_url.startswith("env:") else db_url
    try:
        role = _guard.classify_url(url)
    except _guard.DbUrlRefused as exc:
        raise Refused(f"database URL refused: {exc}") from None
    if role == _guard.MASTER:
        raise Refused("that is the MASTER database: this script never touches it "
                      "(its links are written by its own tooling)")
    if role == _guard.PRODUCTION and not production:
        raise Refused("that is PRODUCTION: add --production to confirm (even for a dry run)")
    if production and role != _guard.PRODUCTION:
        raise Refused("--production given, but the URL is not production")
    if role == _guard.SQLITE and os.environ.get(ALLOW_SQLITE_ENV) != "1":
        raise Refused("SQLite is for tests only (this script writes clinic databases)")
    label = {_guard.PRODUCTION: "PRODUCTION, the live database",
             _guard.LOCAL_POSTGRES: "local Postgres",
             _guard.SQLITE: "SQLite (tests)"}[role]
    engine = create_engine(url, connect_args={"connect_timeout": 10}
                           if role != _guard.SQLITE else {}, hide_parameters=True)
    return engine, label, _db_name(url)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db-url", required=True,
                    help="env:<file> (reads its DATABASE_URL= line) or a database URL")
    ap.add_argument("--execute", action="store_true",
                    help="write; without it, a dry run (rolled back, ledger marked dry_run)")
    ap.add_argument("--production", action="store_true",
                    help="confirm the database is production (required for one, even to dry-run)")
    ap.add_argument("--master", action="store_true",
                    help="never accepted: this script refuses the master")
    ap.add_argument("--org", default=None, help="one organization id (with --include-held: a held one)")
    ap.add_argument("--include-held", action="store_true",
                    help="with --org <id>: run a held clinic (specialty links off) anyway")
    ap.add_argument("--keep-text", action="store_true",
                    help="keep the typed office text; only set the id")
    ap.add_argument("--undo-from", default=None,
                    help="restore exactly the ledger FILE (needs --execute)")
    ap.add_argument("--ledger-dir", default=None,
                    help="where to write backfill-<dbname>-<UTC>.json "
                         "(required with --execute; never inside the git repo: "
                         "ledgers hold clinic data)")
    args = ap.parse_args(argv)

    if args.master:
        print("Refused: this script never touches the master (its links are the engine script's).")
        return 1
    if args.undo_from and not args.execute:
        print("Refused: --undo-from restores; add --execute.")
        return 1
    if args.undo_from and (args.keep_text or args.include_held):
        print("Refused: --undo-from takes no --keep-text or --include-held.")
        return 1
    if args.execute and not args.undo_from and not args.ledger_dir:
        print("Refused: --execute writes clinic data to a ledger; "
              "pass --ledger-dir <a directory outside the git repo>.")
        return 1
    try:
        engine, label, db_name = open_engine(args.db_url, production=args.production)
        print(f"Database: {label}")
        Session = sessionmaker(bind=engine)
        if args.undo_from:
            try:
                ledger = json.loads(Path(args.undo_from).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                print(f"Refused: cannot read a ledger at {args.undo_from}.")
                return 1
            if args.org is not None:
                keep = args.org
                for section in ("changes", "added_links", "added_rows"):
                    ledger[section] = [r for r in ledger.get(section, [])
                                       if r.get("org_id") == keep]
            db = Session()
            try:
                undo_db(db, ledger, execute=True, out=print)
            finally:
                db.close()
            print("Done.")
            return 0
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        ledger_dir = Path(args.ledger_dir) if args.ledger_dir else Path(tempfile.gettempdir())
        _refuse_inside_repo(ledger_dir)
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = str(ledger_dir / f"backfill-{db_name}-{stamp}.json")
        db = Session()
        try:
            backfill_db(db, org_id=args.org, include_held=args.include_held,
                        keep_text=args.keep_text, execute=args.execute,
                        ledger_path=ledger_path, out=print)
        finally:
            db.close()
        print("Dry run. Nothing was changed." if not args.execute else "Done.")
        return 0
    except Refused as refusal:
        print(f"Refused: {refusal}")
        return 1
    except Exception as exc:  # never str(exc): it could carry a host or a password
        print(f"Error: {type(exc).__name__}. "
              f"See the lines above for what committed; nothing further was changed.")
        return 1


def _refuse_inside_repo(ledger_dir: Path) -> None:
    """Ledgers hold clinic data: they are never written inside a git work
    tree, where an untracked `backfill-*.json` could be committed by habit."""
    resolved = ledger_dir.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            raise Refused(f"ledger dir {ledger_dir} is inside a git work tree; "
                          f"use a scratch directory outside the repo")


if __name__ == "__main__":
    raise SystemExit(main())
