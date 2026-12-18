"""Before/after proof of the location filter.

  before --db-url URL --out DIR
      On an untouched copy, with this checkout's `location_predicate`,
      every old option value of every org -> sorted open office ids, through
      the same filter composition the search route uses (routers.offices
      `apply_office_filters`, locations=[value], nothing else).

  after --db-url URL --before DIR --out DIR2 [--before-db-url URL0]
      On the migrated + caught-up copy: each value -> app.geo_legacy
      .legacy_to_typed -> the same search with the typed values -> ids,
      compared with BEFORE per value. Writes diff.csv and summary.md.
      --before-db-url (the untouched copy, read only) gives each differing
      office's old text, compared in memory, never written: without it no
      difference can be classed `respelled`.

Classes of a difference (`classify`; `other` is strictly what is left):
  added    village       the office carries a place of a town the value maps to
           trimmed       the value had outer spaces; folded, it finds the town's whole list
           split         the value was both a town and a county
           county_fixed  the office's town lies in a county the value maps to; its old region text said otherwise
           respelled     the office is filed to a town the value maps to and the catch-up rewrote its text
                         (e.g. outer spaces dropped, so the old exact match missed it)
           refiled       the office is filed to a town the value maps to; its own text named another place
  removed  unresolved    the office has no town row, or its town row has no geoid (not placed yet)
           respelled     the catch-up rewrote the office text that matched the value
           wrong_state   the old name-only match crossed states
           label_outside_county  the value maps to a county or area, the office's own old region text named it,
                         and the reference puts the office's town outside that county (the label was wrong)
           split         as above

Output is ids and hashes only. Plain values go to DIR/owner-only/, a folder
for the person running the proof (a script writes them; nothing here prints
or reads them back into a report).
Local databases only: host 127.0.0.1/localhost and a name starting rfx_geo_.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

# Run as `python tools/<name>.py`: the repository root, which holds the `app` package, goes on the path.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CLASSES = ("village", "wrong_state", "split", "unresolved", "trimmed", "county_fixed", "respelled", "refiled",
           "label_outside_county", "other")


def value_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_local_url(url: str) -> None:
    p = urlparse(url)
    name = (p.path or "").lstrip("/")
    if p.hostname not in ("127.0.0.1", "localhost") or not name.startswith("rfx_geo_"):
        raise SystemExit("refused: only local rfx_geo_* databases (127.0.0.1 / localhost)")


# ---------------------------------------------------------------- session ---

def open_session(url: str):
    """A session on `url`. DATABASE_URL is pinned to it before the app imports."""
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    os.environ["DATABASE_URL"] = url
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(url)
    return sessionmaker(bind=engine)()


def _plain_session(url: str):
    """A read session on a second local database (no DATABASE_URL change)."""
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    return sessionmaker(bind=create_engine(url))()


# ------------------------------------------------------- values and search ---

def _text(v):
    return v if isinstance(v, str) and v.strip() else None


def old_values(session, org_id: str) -> list[str]:
    """Every old option value of the org, exact text, deduplicated, sorted."""
    from sqlalchemy import text
    found: set[str] = set()
    q = text
    for sql in (
        "SELECT town, region FROM location_mappings WHERE org_id = :o",
        "SELECT location, region FROM offices WHERE org_id = :o",
    ):
        for row in session.execute(q(sql), {"o": org_id}):
            for v in row:
                if _text(v):
                    found.add(v)
    rows = session.execute(
        q("SELECT sf.filters FROM saved_filters sf JOIN users u ON u.id = sf.user_id "
          "WHERE u.org_id = :o"), {"o": org_id}).all()
    for (filters,) in rows:
        if isinstance(filters, str):
            try:
                filters = json.loads(filters)
            except ValueError:
                continue
        locs = (filters or {}).get("locations") if isinstance(filters, dict) else None
        if isinstance(locs, str):
            locs = [locs]
        for v in locs or []:
            if _text(v):
                found.add(v)
    return sorted(found)


class _Filters:
    """The OfficeQuery attributes `apply_office_filters` reads, all at default
    except `locations` (the search route's defaults: open offices only)."""

    def __init__(self, locations):
        self.name = ""
        self.search_field = "provider_name"
        self.name_exact = False
        self.specialty = ""
        self.insurances = []
        self.subspecialties = []
        self.tags = []
        self.locations = list(locations)
        self.spanish = False
        self.new_patients = False
        self.show_unknown = True
        self.include_closed = False


def search_ids(session, org_id: str, locations: list[str]) -> list[int]:
    """Sorted office ids the search route returns for `locations` alone."""
    if not locations:
        return []
    from app.models import Office
    from app.routers.offices import apply_office_filters
    q = session.query(Office.id).filter(Office.org_id == org_id)
    q = apply_office_filters(q, org_id, _Filters(locations))
    return sorted({r[0] for r in q.all()})


def org_ids(session) -> list[str]:
    from sqlalchemy import text
    return [r[0] for r in session.execute(text("SELECT id FROM organizations ORDER BY id"))]


# ----------------------------------------------------------------- before ---

def run_before(session, out: Path, log=print) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    (out / "owner-only").mkdir(exist_ok=True)
    manifest = {}
    report = {}
    for org in org_ids(session):
        t0 = time.time()
        values = old_values(session, org)
        by_hash, texts = {}, []
        reached: set[int] = set()
        for v in values:
            ids = search_ids(session, org, [v])
            by_hash[value_hash(v)] = ids
            reached.update(ids)
            texts.append((value_hash(v), v))
        path = out / f"{org}.json"
        path.write_text(canonical({"org_id": org, "values": by_hash}), encoding="utf-8")
        with open(out / "owner-only" / f"{org}-values.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["value_hash", "value", "office_count"])
            for h, v in texts:
                w.writerow([h, v, len(by_hash[h])])
        manifest[path.name] = file_sha256(path)
        report[org] = {"values": len(values), "offices": len(reached),
                       "seconds": round(time.time() - t0, 1)}
        log(f"{org[:8]} values={len(values)} offices={len(reached)} seconds={report[org]['seconds']}")
    (out / "manifest.json").write_text(canonical({"files": manifest}), encoding="utf-8")
    return report


# ------------------------------------------------------------------ after ---

def _fold(v) -> str:
    return (v or "").strip().casefold()


def classify(change: str, office: dict, value: dict) -> str:
    """Class of one difference (see the module docstring); `other` when no class explains it.

    office: {town_id, town_geoid, town_state, place_geoid, county_id, location, region, old_location, old_region}
            (old_location / old_region None when the untouched copy was not given; old_region then reads region)
    value:  {folded, trimmed, town_geoids: set, county_ids: set, area_ids: set, states: set, split: bool}
    change: 'added' | 'removed'
    """
    folded = value.get("folded")
    if change == "added":
        if office.get("place_geoid") and office["place_geoid"] in value.get("town_geoids", ()):
            return "village"
        if value.get("trimmed"):
            return "trimmed"
        if value.get("split"):
            return "split"
        if office.get("county_id") and office["county_id"] in value.get("county_ids", ()) \
                and _fold(office.get("region")) != folded:
            return "county_fixed"
        if office.get("town_geoid") and office["town_geoid"] in value.get("town_geoids", ()):
            old = office.get("old_location")
            if old is not None and old != (office.get("location") or ""):
                return "respelled"
            if _fold(office.get("location")) and _fold(office.get("location")) != folded:
                return "refiled"
        return "other"
    if office.get("town_id") is None or not office.get("town_geoid"):
        return "unresolved"
    old = office.get("old_location")
    if old is not None and _fold(old) == folded and _fold(office.get("location")) != _fold(old):
        return "respelled"
    st = office.get("town_state")
    if st and value.get("states") and st not in value["states"]:
        return "wrong_state"
    old_region = office.get("old_region")
    if old_region is None:
        old_region = office.get("region")
    if (value.get("county_ids") or value.get("area_ids")) and _fold(old_region) == folded \
            and office.get("county_id") and office["county_id"] not in value.get("county_ids", ()):
        return "label_outside_county"
    if value.get("split"):
        return "split"
    return "other"


def compare(before_ids, after_ids) -> tuple[list[int], list[int]]:
    b, a = set(before_ids), set(after_ids)
    return sorted(a - b), sorted(b - a)


def diff_rows(org: str, vhash: str, before_ids, after_ids, office_ctx, value_ctx) -> list[list]:
    added, removed = compare(before_ids, after_ids)
    rows = []
    for change, ids in (("added", added), ("removed", removed)):
        for oid in ids:
            rows.append([org, vhash, oid, change,
                         classify(change, office_ctx.get(oid, {}), value_ctx)])
    return rows


def summarize(per_org: dict) -> str:
    """per_org: {org: {'equal': n, 'values': n, 'classes': Counter}} -> markdown."""
    lines = ["# GEOGRAPHY before/after summary", "",
             "Counts only; no clinic text. `equal` = values whose office ids are identical.", "",
             "| org | values | equal | " + " | ".join(CLASSES) + " |",
             "|---|---|---|" + "---|" * len(CLASSES)]
    total = Counter()
    for org in sorted(per_org):
        r = per_org[org]
        c = r["classes"]
        total.update(c)
        lines.append(f"| {org[:8]} | {r['values']} | {r['equal']} | "
                     + " | ".join(str(c.get(k, 0)) for k in CLASSES) + " |")
    lines += ["", f"other total: {total.get('other', 0)} (must be 0)", ""]
    return "\n".join(lines)


def _office_ctx(session, org: str, ids, before_session=None) -> dict:
    """{office_id: {town_id, town_geoid, town_state, place_geoid, county_id, location, region, old_location}} from
    the migrated copy; old_location from the untouched copy when given (held in memory only)."""
    from sqlalchemy import text
    ids = sorted(set(ids))
    if not ids:
        return {}
    has_place = _has_column(session, "offices", "place_alias_id")
    has_geoid = _has_column(session, "towns", "geoid")
    sel = ("SELECT o.id, o.town_id, t.state, "
           + ("p.geoid" if has_place else "NULL") + ", "
           + ("t.geoid, g.county_id" if has_geoid else "NULL, NULL")
           + ", o.location, o.region FROM offices o LEFT JOIN towns t ON t.id = o.town_id "
           + ("LEFT JOIN geo_places p ON p.id = o.place_alias_id " if has_place else "")
           + ("LEFT JOIN geo_towns g ON g.geoid = t.geoid " if has_geoid else "")
           + "WHERE o.org_id = :o AND o.id = ANY(:ids)")
    old = {}
    if before_session is not None:
        old = {oid: (loc, reg) for oid, loc, reg in before_session.execute(
            text("SELECT id, location, region FROM offices WHERE org_id = :o AND id = ANY(:ids)"),
            {"o": org, "ids": ids}).all()}
    out = {}
    for oid, tid, st, pg, tg, cty, loc, reg in session.execute(text(sel), {"o": org, "ids": ids}):
        out[oid] = {"town_id": tid, "town_state": st or None, "place_geoid": pg, "town_geoid": tg,
                    "county_id": cty, "location": loc, "region": reg,
                    "old_location": old.get(oid, (None, None))[0] if before_session is not None else None,
                    "old_region": old.get(oid, (None, None))[1] if before_session is not None else None}
    return out


def _has_column(session, table, column) -> bool:
    from sqlalchemy import text
    return bool(session.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_name=:t AND column_name=:c"),
        {"t": table, "c": column}).first())


def _value_ctx(session, org: str, value: str, typed: list[str]) -> dict:
    from sqlalchemy import text
    states = {r[0] for r in session.execute(
        text("SELECT state FROM towns WHERE org_id=:o AND lower(name)=lower(:v)"),
        {"o": org, "v": value}) if r[0]}
    towns = {t.split(":", 1)[1] for t in typed if t.startswith("town:")}
    counties = {t.split(":", 1)[1] for t in typed if t.startswith("county:")}
    areas = {t.split(":", 1)[1] for t in typed if t.startswith("area:")}
    return {"town_geoids": towns, "county_ids": counties, "area_ids": areas, "states": states, "split": bool(towns and counties),
            "folded": _fold(value), "trimmed": value != value.strip() and bool(typed)}


def run_after(session, before: Path, out: Path, legacy_to_typed, log=print, before_session=None) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((before / "manifest.json").read_text(encoding="utf-8"))["files"]
    values_by_hash = {}
    per_org, diff_all = {}, []
    for name, want in sorted(manifest.items()):
        path = before / name
        if file_sha256(path) != want:
            raise SystemExit(f"refused: {name} does not match the BEFORE manifest")
        data = json.loads(path.read_text(encoding="utf-8"))
        org = data["org_id"]
        import csv as _csv
        with open(before / "owner-only" / f"{org}-values.csv", newline="", encoding="utf-8") as fh:
            values_by_hash = {r["value_hash"]: r["value"] for r in _csv.DictReader(fh)}
        counts, equal, rows = Counter(), 0, []
        for vhash, b_ids in sorted(data["values"].items()):
            value = values_by_hash[vhash]
            typed = list(legacy_to_typed(session, org, value))
            a_ids = search_ids(session, org, typed)
            if a_ids == b_ids:
                equal += 1
                continue
            added, removed = compare(b_ids, a_ids)
            ctx = _office_ctx(session, org, added + removed, before_session)
            for r in diff_rows(org, vhash, b_ids, a_ids, ctx, _value_ctx(session, org, value, typed)):
                rows.append(r)
                counts[r[4]] += 1
        per_org[org] = {"values": len(data["values"]), "equal": equal, "classes": counts}
        diff_all.extend(rows)
        log(f"{org[:8]} values={len(data['values'])} equal={equal} diffs={len(rows)}")
    with open(out / "diff.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["org_id", "value_hash", "office_id", "change", "class"])
        w.writerows(diff_all)
    (out / "summary.md").write_text(summarize(per_org), encoding="utf-8")
    return per_org


def _import_legacy():
    try:
        from app.geo_legacy import legacy_to_typed
    except ImportError as e:  # an older checkout without app/geo_legacy.py
        raise SystemExit(f"after needs app/geo_legacy.py legacy_to_typed: {e}")
    return legacy_to_typed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("before")
    b.add_argument("--db-url", required=True)
    b.add_argument("--out", required=True)
    a = sub.add_parser("after")
    a.add_argument("--db-url", required=True)
    a.add_argument("--before", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--before-db-url", help="the untouched copy (read only): old office text for `respelled`")
    args = ap.parse_args(argv)
    check_local_url(args.db_url)
    if args.cmd == "after":
        legacy = _import_legacy  # resolved after the session pins DATABASE_URL
    session = open_session(args.db_url)
    if args.cmd == "before":
        run_before(session, Path(args.out))
    else:
        before_session = None
        if args.before_db_url:
            check_local_url(args.before_db_url)
            before_session = _plain_session(args.before_db_url)
        run_after(session, Path(args.before), Path(args.out), legacy(), before_session=before_session)
    return 0


if __name__ == "__main__":
    sys.exit(main())
