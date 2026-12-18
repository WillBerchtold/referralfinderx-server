"""Typed tags for one clinic without specialty links: the catch-up backfill.

Run by an administrator. Reads an EXTERNAL map file (the clinic's own tag
map, never in this repo) via --map, refuses on every guard below, then gives
one clinic its typed tag rows and office links and flips the per-clinic
switch -- all in one transaction. Undo from the ledger restores exactly;
re-run while on reports drift.

The map is a JSON object with a counts block and one row per spelling,
keyed by the map's own fields (the source-name field is
`clinic_name`, the name the map format uses)::

    {"counts": {"auto_library_tag": 3, "specialty_not_tag": 1,
                "clinic_mark_kept": 1, "needs_owner": 0},
     "rows": [{"clinic_name": "Pedi Therapy",
               "offices": 12, "outcome": "auto_library_tag",
               "target": "Pediatric Counseling and Therapy",
               "target_type": "service", "basis": "vocabulary spelling",
               "library_fallback_tag": None, "note": "",
               "recommendation": None, "unclear_because": None},
              ...]}

Per source name (an office's comma-split `Office.subspecialty` tokens plus
its `office_subspecialties` catalog names; `Office.specialty` is never
read), the target is: the map row with the same normalized name (its auto
target, its fallback label, or the clinic mark itself); else
`clinic_tags.resolve_name` (first non-reserved vocabulary hit of a tag
kind), printed "auto (vocabulary), not in the map"; else no tag, printed
"kept as text only". One tag per vocabulary key (two spellings with one key
share it, offices unioned); library tags exactly as the specialty-links
save path's `_find_or_create_tag` makes them (canonical name, kind, key, the
vocabulary's short form as `abbreviation` when it has one, no catalog
link); clinic marks always `tag_type='subspecialty'`
(the JSON string is never stored), `vocab_key` NULL. `OfficeTag` rows are
clinic-made (`source_url=''`, `source_class=''`); the switch flips false to
true in the same transaction. Nothing else is written: no text, catalog,
`office_subspecialties`, specialty link, touch stamp or `updated_at`.

Dry run by default (read-only on Postgres, no ledger unless --ledger-dir is
given); `--execute` writes. One organization per run (`--org` is required);
the core and any organization with specialty links on are refused, and every query is
bound to `--org`. ONLY this script's `--execute` sets
`organizations.typed_tags` true (same transaction as the tag rows); ONLY
`--undo-from LEDGER --execute` sets it false again (same transaction as the
removal). The ledger is written after every row is built and flushed
(`complete: false`) and rewritten after the commit (`complete: true`), so an
interrupted run still undoes what it committed.

The database URL (never printed): `--db-url env:<file>` reads only that
file's DATABASE_URL= line; a local Postgres URL may be given as is. SQLite
is refused outside tests (`RFX_BACKFILL_ALLOW_SQLITE=1`). The master is
always refused; production needs `--production`, even for a dry run.

Usage:
    python3 tools/backfill_clinic_tags.py --db-url URL --map tag-map.json --org <id>
    python3 tools/backfill_clinic_tags.py --db-url URL --map tag-map.json --org <id> --execute --ledger-dir DIR
    python3 tools/backfill_clinic_tags.py --db-url URL --org <id> --undo-from LEDGER --execute

Fictional fixture data only in tests; the map itself is never committed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
# Nothing here uses app.db's engine; keep any import from reaching a credential.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import db_url_guard as _guard  # noqa: E402
from app import clinic_tags as _clinic_tags  # noqa: E402
from app import specialty_links as _links  # noqa: E402
from app import vocabulary as _vocab_mod  # noqa: E402
from app.models import (  # noqa: E402
    FacilityTag,
    GroupTag,
    Office,
    OfficeSubspecialty,
    OfficeTag,
    Organization,
    PracticeTag,
    ProviderTag,
    Subspecialty,
    Tag,
)

ALLOW_SQLITE_ENV = "RFX_BACKFILL_ALLOW_SQLITE"

TOOL = "backfill_clinic_tags"

OUTCOMES = ("auto_library_tag", "specialty_not_tag", "clinic_mark_kept")

# The map format's row key set (the source name is read from the map's own
# field). Test maps use exactly these keys with fictional values.
MAP_ROW_KEYS = ("clinic_name", "offices", "outcome", "target",
                "target_type", "basis", "library_fallback_tag", "note",
                "recommendation", "unclear_because")


class Refused(Exception):
    """A guard said no. Nothing was changed."""


# ---------------------------------------------------------------------------
# The map check (re-checked every run, and the map against the vocabulary).
# ---------------------------------------------------------------------------

class MapData(dict):
    """The parsed map, carrying the sha256 of the FILE's bytes as read, so the
    printed checksum matches `shasum -a 256 <file>`."""
    file_sha256: str | None = None


def load_map(path_str: str) -> dict:
    """The parsed map file. Refuses when it cannot be read or is not JSON."""
    try:
        raw = Path(path_str).read_bytes()
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        raise Refused(f"cannot read a tag map at {path_str}.") from None
    if not isinstance(parsed, dict):
        return parsed
    data = MapData(parsed)
    data.file_sha256 = hashlib.sha256(raw).hexdigest()
    return data


def _map_sha256(map_data: dict) -> str:
    """The sha256 of the map file's bytes (set by `load_map`). A map built in
    memory (tests only) has no file, so it falls back to its canonical JSON."""
    file_sha = getattr(map_data, "file_sha256", None)
    if file_sha:
        return file_sha
    return hashlib.sha256(
        json.dumps(map_data, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _vocabulary_sha256() -> str:
    return hashlib.sha256(
        Path(_vocab_mod.DEFAULT_PATH).read_bytes()).hexdigest()


def _parse_fallback(label) -> tuple[str, str] | None:
    """("Name", "type") from a `library_fallback_tag` "Name (type)" label."""
    if not isinstance(label, str) or not label.endswith(")"):
        return None
    head, _, tail = label.rpartition(" (")
    if not head.strip() or not tail[:-1].strip() or "(" in tail:
        return None
    return (head.strip(), tail[:-1].strip())


def validate_map(map_data: dict) -> dict:
    """The map's rows, checked for completeness and against the vocabulary.

    Completeness: every row carries an outcome in OUTCOMES; no open item remains (no
    row with outcome `needs_owner`, no row carrying a `recommendation` or an
    `unclear_because`, and the counts block's `needs_owner` is 0); the counts
    block equals the row tallies; no normalized name appears twice. Against
    the vocabulary, per outcome: `auto_library_tag` -> `clinic_tags.resolve_name(name)[:2]` is
    (`target`, `target_type`); `specialty_not_tag` -> `resolve_name(name)[:2]`
    is the parsed `library_fallback_tag` "Name (type)" (its JSON
    `target_type`, `specialty`, is NOT compared); `clinic_mark_kept` ->
    `vocabulary.lookup_token(name)` is empty (its JSON `target_type` is
    ignored). Every disagreement is collected and refused once, listing the
    names. Returns {"rows": [...], "counts": {...}}.
    """
    if not isinstance(map_data, dict):
        raise Refused("the tag map is not a JSON object.")
    counts = map_data.get("counts")
    rows = map_data.get("rows")
    if not isinstance(counts, dict) or not isinstance(rows, list):
        raise Refused("the tag map needs a counts object and a rows list.")
    for key in (*OUTCOMES, "needs_owner"):
        if key not in counts:
            raise Refused(f"the tag map counts block has no {key!r}.")
    checked: list[dict] = []
    seen: set[str] = set()
    for pos, row in enumerate(rows):
        if not isinstance(row, dict):
            raise Refused(f"tag map row {pos} is not an object.")
        name = row.get("clinic_name")
        if not isinstance(name, str) or not name.strip():
            raise Refused(f"tag map row {pos} has no name.")
        outcome = row.get("outcome")
        if outcome not in OUTCOMES:
            raise Refused(
                f"tag map row {name!r}: unknown outcome {outcome!r} "
                f"(expected one of {', '.join(OUTCOMES)}).")
        if row.get("recommendation") is not None or row.get("unclear_because") is not None:
            raise Refused(
                f"tag map row {name!r} is still open (a recommendation or "
                "unclear_because is set); close it first.")
        norm = _vocab_mod.normalise(name)
        if norm in seen:
            raise Refused(f"tag map names {name!r} twice.")
        seen.add(norm)
        checked.append({
            "name": name,
            "outcome": outcome,
            "target": row.get("target"),
            "target_type": row.get("target_type"),
            "basis": row.get("basis"),
            "library_fallback_tag": row.get("library_fallback_tag"),
        })
    tallies = {outcome: sum(1 for r in checked if r["outcome"] == outcome)
               for outcome in OUTCOMES}
    for outcome in OUTCOMES:
        if counts.get(outcome) != tallies[outcome]:
            raise Refused(
                f"the tag map counts block says {outcome}={counts.get(outcome)} "
                f"but lists {tallies[outcome]} rows; the map is stale.")
    if counts.get("needs_owner") != 0:
        raise Refused(
            f"the tag map still has {counts.get('needs_owner')} needs_owner item(s); "
            "close them first.")
    mismatched: list[str] = []
    for item in checked:
        name, outcome = item["name"], item["outcome"]
        if outcome == "auto_library_tag":
            resolved = _clinic_tags.resolve_name(name)
            if resolved is None or resolved[:2] != (item["target"], item["target_type"]):
                mismatched.append(name)
        elif outcome == "specialty_not_tag":
            parsed = _parse_fallback(item["library_fallback_tag"])
            resolved = _clinic_tags.resolve_name(name)
            if parsed is None or resolved is None or resolved[:2] != parsed:
                mismatched.append(name)
        else:  # clinic_mark_kept: the mark is the clinic's own, outside the vocabulary.
            if _vocab_mod.lookup_token(name) != []:
                mismatched.append(name)
    if mismatched:
        names = ", ".join(repr(name) for name in mismatched)
        raise Refused(
            f"the tag map disagrees with the vocabulary for {names}; "
            "the map is stale.")
    return {"rows": checked, "counts": dict(counts)}


def _pg_guard(db, lock_key: str = TOOL) -> None:
    """Bounded production writes: on Postgres every connection gets a
    statement timeout and a lock timeout, and the run takes one advisory
    lock (its key); elsewhere this is a no-op (tests). SET LOCAL, never
    session-level: the pooler."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.execute(text("SET LOCAL statement_timeout = '60s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock_key})


# ---------------------------------------------------------------------------
# Run context: source names, the plan, tags, links.
# ---------------------------------------------------------------------------

def _text_tokens(cell) -> list[str]:
    """The office cell's comma-split, trimmed, non-empty tokens, in order."""
    return [piece.strip() for piece in (cell or "").split(",")
            if piece.strip()]


def _catalog_names(db, org_id: str, office_id: int) -> list[str]:
    """The names of the office's `office_subspecialties` catalog rows."""
    rows = db.query(Subspecialty.name).join(
        OfficeSubspecialty,
        OfficeSubspecialty.subspecialty_id == Subspecialty.id).filter(
            OfficeSubspecialty.office_id == office_id,
            Subspecialty.org_id == org_id).order_by(Subspecialty.name).all()
    return [name for (name,) in rows]


def _compute_plan(db, org_id: str, checked: dict) -> dict:
    """The plan, dry run and execute alike: per source name its target,
    grouped into one tag per vocabulary key (per (type, lower name) for
    marks). Pure reads: no add, no flush."""
    by_norm = {_vocab_mod.normalise(item["name"]): item
               for item in checked["rows"]}
    offices = db.query(Office).filter(Office.org_id == org_id).order_by(
        Office.id).all()
    catalog_total = db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id).count()
    # norm -> {"spellings": {display}, "text": {office ids}, "links": {ids}}
    seen: dict[str, dict] = {}
    office_info: dict[int, dict] = {}
    for office in offices:
        text_norms: set[str] = set()
        for spelling in _text_tokens(office.subspecialty):
            norm = _vocab_mod.normalise(spelling)
            slot = seen.setdefault(norm, {"spellings": [], "text": set(),
                                          "links": set()})
            if spelling not in slot["spellings"]:
                slot["spellings"].append(spelling)
            slot["text"].add(office.id)
            text_norms.add(norm)
        link_norms: set[str] = set()
        for name in _catalog_names(db, org_id, office.id):
            norm = _vocab_mod.normalise(name)
            slot = seen.setdefault(norm, {"spellings": [], "text": set(),
                                          "links": set()})
            if name not in slot["spellings"]:
                slot["spellings"].append(name)
            slot["links"].add(office.id)
            link_norms.add(norm)
        office_info[office.id] = {"name": office.provider_name,
                                  "closed": bool(office.is_closed),
                                  "text": text_norms, "links": link_norms}
    tags: dict[tuple, dict] = {}
    order: list[tuple] = []
    not_in_map: list[str] = []
    kept: list[str] = []
    for norm in sorted(seen):
        slot = seen[norm]
        display = sorted(slot["spellings"],
                         key=lambda s: _vocab_mod.normalise(s))[0]
        item = by_norm.get(norm)
        if item is not None:
            if item["outcome"] == "auto_library_tag":
                resolved = _clinic_tags.resolve_name(item["name"])
                assert resolved is not None  # validate_map checked it
                identity = ("key", resolved[2])
                entry = {"identity": identity, "canonical": resolved[0],
                         "kind": resolved[1], "key": resolved[2],
                         "basis": item["basis"], "fallback": None}
            elif item["outcome"] == "specialty_not_tag":
                resolved = _clinic_tags.resolve_name(item["name"])
                assert resolved is not None  # validate_map checked it
                identity = ("key", resolved[2])
                entry = {"identity": identity, "canonical": resolved[0],
                         "kind": resolved[1], "key": resolved[2],
                         "basis": item["basis"],
                         "fallback": item["library_fallback_tag"]}
            else:
                mark_name = item["target"] or item["name"]
                identity = ("mark", _vocab_mod.normalise(mark_name))
                entry = {"identity": identity, "canonical": mark_name,
                         "kind": "subspecialty", "key": None,
                         "basis": item["basis"], "fallback": None}
            from_map = True
        else:
            resolved = _clinic_tags.resolve_name(display)
            if resolved is None:
                kept.append(display)
                continue
            identity = ("key", resolved[2])
            entry = {"identity": identity, "canonical": resolved[0],
                     "kind": resolved[1], "key": resolved[2],
                     "basis": None, "fallback": None}
            from_map = False
            not_in_map.append(display)
        tag = tags.get(identity)
        if tag is None:
            tag = dict(entry)
            tag["norms"] = {}
            tag["offices"] = {}
            tags[identity] = tag
            order.append(identity)
        tag["norms"][norm] = {"display": display, "from_map": from_map,
                              "basis": entry["basis"]}
        for office_id in slot["text"] | slot["links"]:
            holder = tag["offices"].setdefault(
                office_id, {"text": False, "link": False,
                            "closed": office_info[office_id]["closed"],
                            "name": office_info[office_id]["name"]})
            holder["text"] = holder["text"] or office_id in slot["text"]
            holder["link"] = holder["link"] or office_id in slot["links"]
    return {"tags": [tags[identity] for identity in order],
            "not_in_map": sorted(not_in_map,
                                 key=_vocab_mod.normalise),
            "kept": sorted(kept, key=_vocab_mod.normalise),
            "offices": office_info,
            "office_count": len(offices),
            "catalog_total": catalog_total}


def _find_library_tag(db, org_id: str, key: str):
    """The org's tag for a vocabulary key -- by key only, so two spellings
    with one key share one tag."""
    return db.query(Tag).filter(
        Tag.org_id == org_id, Tag.vocab_key == key).order_by(Tag.id).first()


def _find_mark_tag(db, org_id: str, name: str):
    """The org's active subspecialty tag of the same lower name -- the clinic
    marks, found by (type, lower name)."""
    want = _vocab_mod.normalise(name)
    for tag in db.query(Tag).filter(
            Tag.org_id == org_id, Tag.tag_type == "subspecialty",
            Tag.is_active.is_(True)).order_by(Tag.id).all():
        if _vocab_mod.normalise(tag.name) == want:
            return tag
    return None


def _mark_subspecialty_id(db, org_id: str, name: str):
    """The org's same-named catalog row id when exactly one exists, else None."""
    want = _vocab_mod.normalise(name)
    matches = [row.id for row in db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id).all()
        if _vocab_mod.normalise(row.name) == want]
    return matches[0] if len(matches) == 1 else None


def _vocab_abbreviation(key: str) -> str:
    """The vocabulary's short form for `key` (Physical Therapy -> "PT"),
    or "" when it has none."""
    entry = _vocab_mod.load().entry(key)
    return entry.abbreviation or "" if entry is not None else ""


def _ensure_tag(db, org_id: str, tag_plan: dict):
    """The plan tag's row, created exactly as the specialty-links save path's
    `_find_or_create_tag` makes library rows (canonical name, kind, key, the
    vocabulary's short form as `abbreviation` when it has one, no catalog
    link); marks as
    `tag_type='subspecialty'`, key NULL. Flushes."""
    if tag_plan["key"] is not None:
        tag = _find_library_tag(db, org_id, tag_plan["key"])
        if tag is None:
            tag = Tag(org_id=org_id, name=tag_plan["canonical"],
                      tag_type=tag_plan["kind"], vocab_key=tag_plan["key"],
                      subspecialty_id=None,
                      abbreviation=_vocab_abbreviation(tag_plan["key"]),
                      is_active=True)
            db.add(tag)
            db.flush()
            return tag, True
        return tag, False
    tag = _find_mark_tag(db, org_id, tag_plan["canonical"])
    if tag is None:
        tag = Tag(org_id=org_id, name=tag_plan["canonical"],
                  tag_type="subspecialty", vocab_key=None,
                  subspecialty_id=_mark_subspecialty_id(
                      db, org_id, tag_plan["canonical"]),
                  abbreviation="", is_active=True)
        db.add(tag)
        db.flush()
        return tag, True
    return tag, False


# ---------------------------------------------------------------------------
# What it prints.
# ---------------------------------------------------------------------------

def _spellings_text(tag_plan: dict) -> str:
    parts = []
    for norm in sorted(tag_plan["norms"]):
        info = tag_plan["norms"][norm]
        if info["from_map"]:
            parts.append(f"\"{info['display']}\" [map: {info['basis']}]")
        else:
            parts.append(f"\"{info['display']}\" "
                         "[auto (vocabulary), not in the map]")
    return ", ".join(parts)


def _tag_office_counts(tag_plan: dict) -> dict:
    holders = list(tag_plan["offices"].values())
    text = sum(1 for h in holders if h["text"])
    links = sum(1 for h in holders if h["link"])
    both = sum(1 for h in holders if h["text"] and h["link"])
    return {"total": len(holders), "text": text, "links": links,
            "both": both, "text_only": text - both, "link_only": links - both,
            "closed": sum(1 for h in holders if h["closed"])}


def _print_plan(out, *, db_label: str, org, map_data: dict, plan: dict,
               mode: str, verbose: bool) -> None:
    """The printed plan: header, one line per target tag (offices
    desc), totals, the two lists, the switch, text/catalog. Never a URL."""
    out(f"Database: {db_label}")
    out(f"Org: {org.name} ({org.id})")
    out(f"Map: {_map_sha256(map_data)}")
    out(f"Vocabulary: {_vocabulary_sha256()}")
    out(mode)
    ordered = sorted(plan["tags"],
                     key=lambda t: (-len(t["offices"]), t["canonical"]))
    for tag_plan in ordered:
        counts = _tag_office_counts(tag_plan)
        ids = ", ".join(str(office_id)
                        for office_id in sorted(tag_plan["offices"]))
        office_word = "office" if counts["total"] == 1 else "offices"
        line = (f"{tag_plan['canonical']} ({tag_plan['kind']}) "
                f"\u2190 {_spellings_text(tag_plan)}: "
                f"{counts['total']} {office_word} "
                f"(text {counts['text']}, links {counts['links']}, "
                f"both {counts['both']}, text-only {counts['text_only']}, "
                f"link-only {counts['link_only']}; "
                f"closed {counts['closed']}) ids {ids}")
        if tag_plan["fallback"] is not None:
            line += (f"; labelled now as {tag_plan['fallback']}; "
                     "real specialty links when Release 1 is switched on "
                     "for this clinic")
        out(line)
    if verbose:
        wanted: dict[int, list[str]] = {}
        for tag_plan in ordered:
            label = f"{tag_plan['canonical']} ({tag_plan['kind']})"
            for office_id in tag_plan["offices"]:
                wanted.setdefault(office_id, []).append(label)
        for office_id in sorted(wanted):
            names = ", ".join(sorted(wanted[office_id]))
            out(f"office #{office_id} "
                f"\"{plan['offices'][office_id]['name']}\": "
                f"tags [] \u2192 [{names}]")
    by_type: dict[str, int] = {}
    for tag_plan in plan["tags"]:
        by_type[tag_plan["kind"]] = by_type.get(tag_plan["kind"], 0) + 1
    total_tags = len(plan["tags"])
    total_links = sum(len(t["offices"]) for t in plan["tags"])
    touched = {office_id for t in plan["tags"] for office_id in t["offices"]}
    breakdown = ", ".join(f"{kind} {by_type[kind]}"
                          for kind in sorted(by_type))
    out(f"Tags: 0 \u2192 {total_tags} ({breakdown})" if breakdown
        else f"Tags: 0 \u2192 {total_tags}")
    out(f"Office tags: 0 \u2192 {total_links}")
    out(f"Offices touched: {len(touched)}")
    if plan["not_in_map"]:
        quoted = ", ".join(f"\"{name}\"" for name in plan["not_in_map"])
        out(f"Not in the map: {quoted}")
    else:
        out("Not in the map: none")
    if plan["kept"]:
        quoted = ", ".join(f"\"{name}\"" for name in plan["kept"])
        out(f"Kept as text only: {quoted}")
    else:
        out("Kept as text only: none")
    out("Switch: false \u2192 true")
    out(f"text unchanged ({plan['office_count']} offices), "
        f"catalog unchanged ({plan['catalog_total']} rows)")


# ---------------------------------------------------------------------------
# The run: refusals, re-run, execute.
# ---------------------------------------------------------------------------

def backfill_db(db, *, org_id: str | None, map_data: dict, execute=True,
                ledger_path=None, out=None, verbose=False,
                db_label="database") -> dict:
    """Run the catch-up on an open session for one clinic.

    Switch off: refuses on every guard, then dry-runs the plan
    (rolled back; a ledger only when `ledger_path` is given) or executes it
    (tags + links + switch in one transaction; the ledger written full with
    `complete: false` before the commit, closed after). Switch on: the
    re-run -- "already on" plus a drift report, nothing written ever;
    exit 3 with drift, else 0. Raises Refused on guard failures.
    """
    out = out or (lambda line: print(line))
    bind = db.get_bind()
    if not execute and bind is not None \
            and bind.dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))
    _pg_guard(db)
    if not org_id:
        raise Refused("--org <id> is required: this tool runs one clinic at a time")
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if org is None:
        raise Refused(f"unknown organisation {org_id!r}")
    if org.kind == "core":
        raise Refused("that organization is the core: this tool never touches it")
    if _links.release1_search_applies(db, org_id):
        raise Refused(f"organisation {org_id!r} already has Release 1 search: "
                      "there is nothing to catch up")
    checked = validate_map(map_data)
    if org.typed_tags is True:
        return _rerun_db(db, org, checked, map_data=map_data, out=out,
                         db_label=db_label)
    unexpected: list[str] = []
    for label, table in (("tags", Tag), ("office_tags", OfficeTag),
                         ("provider_tags", ProviderTag),
                         ("practice_tags", PracticeTag),
                         ("facility_tags", FacilityTag),
                         ("group_tags", GroupTag)):
        found = db.query(table).filter(table.org_id == org_id).count()
        if found:
            unexpected.append(f"{label} ({found})")
    if unexpected:
        raise Refused(f"the switch is off but unknown tag rows are visible: "
                      f"{', '.join(unexpected)}; nothing changed")
    plan = _compute_plan(db, org_id, checked)
    _print_plan(out, db_label=db_label, org=org, map_data=map_data,
               plan=plan, mode="EXECUTE" if execute else "DRY RUN",
               verbose=verbose)
    if not execute:
        if ledger_path is not None:
            _write_ledger(ledger_path, _ledger_payload(
                map_data=map_data, org_id=org_id, dry_run=True,
                switch_before=False, switch_after=False,
                added_tags=[], added_office_tags=[], complete=False))
        db.rollback()
        return {"org_id": org_id, "changed": False, "already_on": False,
                "drift": [], "exit_code": 0}
    added_tags: list[dict] = []
    added_links: list[dict] = []
    try:
        for tag_plan in plan["tags"]:
            tag, _created = _ensure_tag(db, org_id, tag_plan)
            if _created:
                added_tags.append({"id": tag.id, "name": tag.name,
                                   "tag_type": tag.tag_type,
                                   "vocab_key": tag.vocab_key,
                                   "subspecialty_id": tag.subspecialty_id})
            for office_id in sorted(tag_plan["offices"]):
                found = db.query(OfficeTag).filter(
                    OfficeTag.org_id == org_id,
                    OfficeTag.office_id == office_id,
                    OfficeTag.tag_id == tag.id).first()
                if found is None:
                    db.add(OfficeTag(org_id=org_id, office_id=office_id,
                                     tag_id=tag.id, source_url="",
                                     source_class=""))
                    added_links.append({"office_id": office_id,
                                        "tag_id": tag.id})
        payload = _ledger_payload(
            map_data=map_data, org_id=org_id, dry_run=False,
            switch_before=False, switch_after=True,
            added_tags=added_tags, added_office_tags=added_links,
            complete=False)
        if ledger_path is not None:
            _write_ledger(ledger_path, payload)
        org.typed_tags = True
        db.commit()
    except Exception:
        db.rollback()
        raise
    if ledger_path is not None:
        _close_ledger(ledger_path, payload)
    return {"org_id": org_id, "changed": True, "already_on": False,
            "drift": [], "exit_code": 0}


def _rerun_db(db, org, checked: dict, *, map_data: dict, out,
             db_label="database") -> dict:
    """The re-run with the switch on: "already on" plus a drift report
    (offices whose text or links name a tag they lack; links whose name left
    the text). Writes nothing. Exit 0 when empty, 3 when not."""
    out(f"Database: {db_label}")
    plan = _compute_plan(db, org.id, checked)
    live_tags = db.query(Tag).filter(Tag.org_id == org.id).all()
    live_links = db.query(OfficeTag).filter(
        OfficeTag.org_id == org.id).all()
    by_key = {t.vocab_key: t for t in live_tags if t.vocab_key is not None}
    by_mark = {("subspecialty", _vocab_mod.normalise(t.name)): t
               for t in live_tags if t.vocab_key is None}
    tag_norms: dict[int, set[str]] = {}
    for tag_plan in plan["tags"]:
        row = by_key.get(tag_plan["key"]) if tag_plan["key"] is not None \
            else by_mark.get(("subspecialty",
                              _vocab_mod.normalise(tag_plan["canonical"])))
        if row is not None:
            tag_norms[row.id] = set(tag_plan["norms"])
    for tag in live_tags:
        tag_norms.setdefault(tag.id, {_vocab_mod.normalise(tag.name)})
    live_set = {(l.office_id, l.tag_id) for l in live_links}
    wanted: set[tuple[int, int]] = set()
    missing_names: dict[tuple[int, int], str] = {}
    for tag_plan in plan["tags"]:
        row = by_key.get(tag_plan["key"]) if tag_plan["key"] is not None \
            else by_mark.get(("subspecialty",
                              _vocab_mod.normalise(tag_plan["canonical"])))
        if row is None:
            continue
        label = f"{tag_plan['canonical']} ({tag_plan['kind']})"
        for office_id in tag_plan["offices"]:
            wanted.add((office_id, row.id))
            missing_names[(office_id, row.id)] = label
    drift: list[str] = []
    for office_id, tag_id in sorted(wanted - live_set):
        name = plan["offices"].get(office_id, {}).get("name", office_id)
        drift.append(f"office #{office_id} \"{name}\": names "
                     f"{missing_names[(office_id, tag_id)]} but has no link")
    for link in sorted(live_links, key=lambda l: (l.office_id, l.tag_id)):
        if (link.office_id, link.tag_id) in wanted:
            continue
        if link.source_url != "" or link.source_class != "":
            continue
        info = plan["offices"].get(link.office_id)
        if info is None:
            continue
        if tag_norms.get(link.tag_id, set()) & (info["text"] | info["links"]):
            continue
        tag = next((t for t in live_tags if t.id == link.tag_id), None)
        label = tag.name if tag is not None else f"tag #{link.tag_id}"
        drift.append(f"office #{link.office_id} \"{info['name']}\": "
                     f"link to tag \"{label}\" whose name left the text")
    out(f"already on: {len(live_tags)} tags, {len(live_links)} links")
    if drift:
        out("drift:")
        for line in drift:
            out(f"  {line}")
    else:
        out("drift: none")
    out("nothing to do")
    return {"org_id": org.id, "changed": False, "already_on": True,
            "drift": drift, "exit_code": 3 if drift else 0}


# ---------------------------------------------------------------------------
# Ledger and undo.
# ---------------------------------------------------------------------------

def _ledger_payload(*, map_data: dict, org_id: str, dry_run: bool,
                    switch_before: bool, switch_after: bool,
                    added_tags: list, added_office_tags: list,
                    complete: bool) -> dict:
    """The ledger body: `clinic-tags-<db>-<UTC>.json` holds this."""
    return {"tool": TOOL, "dry_run": dry_run,
            "generated_utc": datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%SZ"),
            "org_id": org_id, "map_sha256": _map_sha256(map_data),
            "vocabulary_sha256": _vocabulary_sha256(),
            "switch_before": switch_before, "switch_after": switch_after,
            "added_tags": added_tags,
            "added_office_tags": added_office_tags, "complete": complete}


def _write_ledger(ledger_path, payload: dict) -> None:
    """Write the full ledger (`complete: false`): every row is built and
    flushed first, so an interrupted run still undoes what it committed."""
    Path(ledger_path).write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _close_ledger(ledger_path, payload: dict) -> None:
    """Rewrite the ledger after the commit (`complete: true`)."""
    closed = dict(payload)
    closed["complete"] = True
    _write_ledger(ledger_path, closed)


def undo_db(db, ledger: dict, *, out=None, expected_org_id=None) -> dict:
    """The undo, in one transaction: refuses a dry-run ledger, another
    tool's, another org's (the caller passes `--org` as `expected_org_id`),
    or a switch already off; a `complete: false` ledger is accepted when the
    switch is on (the commit landed). Refuses, listing them, when any of the
    4 other tag tables has a row for the org or any `office_tags` row has a
    source. Then deletes every `office_tags` row of the org (made by the
    tool / made since by saves / gone with deleted offices) and every `tags`
    row of the org (ledgered vs made since), and sets the switch false.
    Raises Refused on guard failures, changing nothing."""
    out = out or (lambda line: print(line))
    _pg_guard(db)
    if not isinstance(ledger, dict) or ledger.get("tool") != TOOL:
        raise Refused("that file is not a backfill_clinic_tags ledger")
    if ledger.get("dry_run"):
        raise Refused("that ledger is a dry run; nothing was changed, nothing to undo")
    org_id = ledger.get("org_id")
    if not org_id:
        raise Refused("that ledger names no organization.")
    if expected_org_id is not None and expected_org_id != org_id:
        raise Refused(f"that ledger is for organisation {org_id!r}, "
                      f"not {expected_org_id!r} (another organisation's ledger).")
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if org is None:
        raise Refused(f"unknown organisation {org_id!r}")
    if org.typed_tags is not True:
        raise Refused("the switch is already off; nothing to undo")
    strangers: list[str] = []
    for label, table in (("provider_tags", ProviderTag),
                         ("practice_tags", PracticeTag),
                         ("facility_tags", FacilityTag),
                         ("group_tags", GroupTag)):
        found = db.query(table).filter(table.org_id == org_id).count()
        if found:
            strangers.append(f"{label} ({found})")
    if strangers:
        raise Refused("the clinic has tag rows this tool did not make: "
                      f"{', '.join(strangers)}; undo refused")
    sourced = db.query(OfficeTag).filter(
        OfficeTag.org_id == org_id,
        ((OfficeTag.source_url != "") | (OfficeTag.source_class != ""))).count()
    if sourced:
        raise Refused(f"{sourced} office tag(s) carry a source "
                      "(a save wrote them); undo refused")
    live_links = db.query(OfficeTag).filter(
        OfficeTag.org_id == org_id).all()
    ledger_pairs = {(l["office_id"], l["tag_id"])
                    for l in ledger.get("added_office_tags", [])}
    made = sum(1 for l in live_links
               if (l.office_id, l.tag_id) in ledger_pairs)
    since = len(live_links) - made
    gone = 0
    for office_id, _tag_id in ledger_pairs:
        office = db.get(Office, office_id)
        if office is None or office.org_id != org_id:
            live = db.query(OfficeTag).filter(
                OfficeTag.org_id == org_id, OfficeTag.office_id == office_id,
                OfficeTag.tag_id == _tag_id).first()
            if live is None:
                gone += 1
    try:
        for link in live_links:
            db.delete(link)
        live_tags = db.query(Tag).filter(Tag.org_id == org_id).all()
        ledger_ids = {t["id"] for t in ledger.get("added_tags", [])}
        ledgered = sum(1 for t in live_tags if t.id in ledger_ids)
        made_since = len(live_tags) - ledgered
        for tag in live_tags:
            db.delete(tag)
        org.typed_tags = False
        db.commit()
    except Exception:
        db.rollback()
        raise
    out(f"office tags: made by the tool: {made}, made since by saves: "
        f"{since}, gone with deleted offices: {gone}")
    out(f"tags ledgered: {ledgered}, made since: {made_since}; "
        "the switch is off")
    return {"tags": len(live_tags), "links": len(live_links)}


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
        raise Refused("that is the MASTER database: this script never touches it")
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


def _refuse_inside_repo(ledger_dir: Path) -> None:
    """Ledgers hold clinic data: they are never written inside a git work
    tree, where an untracked ledger could be committed by habit."""
    resolved = ledger_dir.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            raise Refused(f"ledger dir {ledger_dir} is inside a git work tree; "
                          "use a scratch directory outside the repo")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db-url", required=True,
                    help="env:<file> (reads its DATABASE_URL= line) or a database URL")
    ap.add_argument("--map", default=None,
                    help="the external tag-map JSON file (required, unless --undo-from)")
    ap.add_argument("--execute", action="store_true",
                    help="write; without it, a dry run (rolled back, ledger marked dry_run)")
    ap.add_argument("--production", action="store_true",
                    help="confirm the database is production (required for one, even to dry-run)")
    ap.add_argument("--master", action="store_true",
                    help="never accepted: this script refuses the master")
    ap.add_argument("--org", default=None, help="one organization id (required)")
    ap.add_argument("--undo-from", default=None,
                    help="restore exactly the ledger FILE (needs --execute)")
    ap.add_argument("--ledger-dir", default=None,
                    help="where to write clinic-tags-<dbname>-<UTC>.json "
                         "(required with --execute; never inside the git repo: "
                         "ledgers hold clinic data)")
    ap.add_argument("--verbose", action="store_true",
                    help="also print one line per touched office")
    args = ap.parse_args(argv)

    if args.master:
        print("Refused: --master was given: this script never touches the master.")
        return 1
    if args.undo_from and not args.execute:
        print("Refused: --undo-from restores; add --execute.")
        return 1
    if args.undo_from and args.map is not None:
        print("Refused: --undo-from takes no --map.")
        return 1
    if not args.undo_from and args.map is None:
        print("Refused: --map <file> is required.")
        return 1
    if args.execute and not args.undo_from and not args.ledger_dir:
        print("Refused: --execute writes clinic data to a ledger; "
              "pass --ledger-dir <a directory outside the git repo>.")
        return 1
    try:
        engine, label, db_name = open_engine(args.db_url, production=args.production)
        Session = sessionmaker(bind=engine)
        if args.undo_from:
            print(f"Database: {label}")  # the plan header prints it otherwise
            try:
                ledger = json.loads(Path(args.undo_from).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                print(f"Refused: cannot read a ledger at {args.undo_from}.")
                return 1
            if args.org is not None and ledger.get("org_id") != args.org:
                print(f"Refused: that ledger is for organisation "
                      f"{ledger.get('org_id')!r}, not {args.org!r}.")
                return 1
            db = Session()
            try:
                undo_db(db, ledger, expected_org_id=args.org, out=print)
            finally:
                db.close()
            print("Done.")
            return 0
        try:
            map_data = load_map(args.map)
        except Refused as refusal:
            print(f"Refused: {refusal}")
            return 1
        ledger_path = None
        if args.ledger_dir is not None:
            ledger_dir = Path(args.ledger_dir)
            _refuse_inside_repo(ledger_dir)
            ledger_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            ledger_path = str(ledger_dir / f"clinic-tags-{db_name}-{stamp}.json")
        db = Session()
        try:
            result = backfill_db(db, org_id=args.org, map_data=map_data,
                                 execute=args.execute,
                                 ledger_path=ledger_path, out=print,
                                 verbose=args.verbose, db_label=label)
        finally:
            db.close()
        if result.get("already_on"):
            return result.get("exit_code", 0)
        print("Dry run. Nothing was changed." if not args.execute else "Done.")
        return 0
    except Refused as refusal:
        print(f"Refused: {refusal}")
        return 1
    except Exception as exc:  # never str(exc): it could carry a host or a password
        print(f"Error: {type(exc).__name__}. "
              "See the lines above for what committed; nothing further was changed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
