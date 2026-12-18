"""Read-only check that a clinic's town rows agree with their own offices.

    python tools/geo_town_check.py --check [--org ORG] [--json OUT]
                             [--db-url-env FILE | --db-url URL]

A town row filed to a Census town (towns.geoid) puts every office on it in that town's county
for the county filter. If the offices' own region text ("Washington County", "Middlesex County
(MA)", "Massachusetts") says a different county or state, the row is probably filed to the wrong
town, and the filter drops those offices. This reports each such town (one finding per town).

Region text read: "<Name> County (<ST>)", "<Name> County", "<Name> Planning Region (CT)" (the
name letters, spaces and . ' - only) and a full state name (bare "Washington" is not read as a
state). On a CT town filed under a planning region, an old "<Name> County" text is checked for
the state only. Anything else is "unparsed": counted, never a finding, never printed.

It also reports, without failing, the active town rows with no geoid and the open offices on them.

Read only: the session is one transaction set READ ONLY and rolled back. It prints ids, state
codes and county names only -- never an office name, street or town row name. The database URL
comes from the DATABASE_URL line of the file given to `--db-url-env` (never printed) or from
`--db-url` (a local copy).

Exit 0 when clean, 1 when there is a finding, 2 on a usage error or when the database could not
be read.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

# A bare state name that is also a common county word is not read as a state: "Washington" alone is most often
# Washington County (RI and 30 others), so it is "unparsed"; "Washington County" stays a county.
COUNTY_WORD_STATES = frozenset({"washington"})

# The name before "County" / "Planning Region": letters, spaces and . ' - only, at most 40 characters (anything else
# is "unparsed", and an unparsed text is never printed).
_AREA_RE = re.compile(r"^(?P<name>[a-z .'-]{1,40}?)\s+(?P<kind>county|planning region)(?:\s*\((?P<st>[a-z]{2})\))?$")
_SUFFIX_RE = re.compile(r"\s+(?:county|planning region)$")


def _fold(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def region_verdict(region_text, town_state, town_county_name) -> str:
    """"agree", "disagree" or "unparsed" for one office's region text against its town's
    state code and county name."""
    t = _fold(region_text)
    if not t:
        return "unparsed"
    state = _fold(town_state)
    m = _AREA_RE.match(t)
    if m:
        name = m.group("name").strip()
        if not name:
            return "unparsed"
        folded_county = _fold(town_county_name)
        # Since 2022 the reference files CT towns under planning regions; an old "<Name> County" text on such a
        # town is a state-level check only (agree when its "(ST)" is CT or absent).
        if (m.group("kind") == "county" and state == "ct" and folded_county.endswith("planning region")):
            return "agree" if m.group("st") in (None, "ct") else "disagree"
        county = _SUFFIX_RE.sub("", folded_county)
        if name != county:
            return "disagree"
        if m.group("st") and m.group("st") != state:
            return "disagree"
        return "agree"
    code = None if t in COUNTY_WORD_STATES else STATE_NAMES.get(t)
    if code:
        return "agree" if code.casefold() == state else "disagree"
    return "unparsed"


def _printable(text, limit: int = 60) -> str:
    return "".join(c for c in str(text or "") if c.isprintable())[:limit]


def findings(rows) -> list[dict]:
    """One finding per town that has an open office whose region text disagrees."""
    towns: dict[tuple, dict] = {}
    for r in rows:
        if region_verdict(r["region"], r["town_state"], r["town_county"]) != "disagree":
            continue
        key = (r["org_id"][:8], r["town_id"])
        f = towns.setdefault(key, {"org": r["org_id"][:8], "town_id": r["town_id"],
                                   "town_state": r["town_state"], "town_county": r["town_county"],
                                   "offices": [], "said": []})
        if r["office_id"] not in f["offices"]:
            f["offices"].append(r["office_id"])
        said = _printable(r["region"])
        if said not in f["said"]:
            f["said"].append(said)
    return [towns[k] for k in sorted(towns)]


def no_geoid(rows) -> dict:
    """Per clinic: active town rows without a geoid and the open offices on them. Rows are
    {org_id, town_id, office_id (None when the town has none), open}."""
    out: dict[str, dict] = {}
    seen_towns: dict[str, set] = {}
    for r in rows:
        org = r["org_id"][:8]
        entry = out.setdefault(org, {"towns": 0, "open_offices": 0, "office_ids": []})
        seen = seen_towns.setdefault(org, set())
        if r["town_id"] not in seen:
            seen.add(r["town_id"])
            entry["towns"] += 1
        if r["office_id"] is not None and r["open"]:
            entry["open_offices"] += 1
            entry["office_ids"].append(r["office_id"])
    for entry in out.values():
        entry["office_ids"].sort()
    return dict(sorted(out.items()))


# ---- database ---------------------------------------------------------------

def read_url_file(path: str) -> str:
    """The DATABASE_URL line of a settings file."""
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line.startswith("DATABASE_URL="):
            value = line.split("=", 1)[1].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value:
                return value
    raise ValueError("no DATABASE_URL line")


def begin_read_only(db) -> None:
    """Make the session's transaction read only (Postgres: SET TRANSACTION READ ONLY)."""
    from sqlalchemy import text

    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("PRAGMA query_only = ON"))
    else:
        db.execute(text("SET TRANSACTION READ ONLY"))


def _end_read_only(db) -> None:
    from sqlalchemy import text

    db.rollback()
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("PRAGMA query_only = OFF"))
        db.rollback()


def _open_session(args):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.pg_driver  # noqa: F401  (bare postgresql:// stays on psycopg2)

    url = read_url_file(args.db_url_env) if args.db_url_env else args.db_url
    return sessionmaker(bind=create_engine(url, pool_pre_ping=True))()


_OFFICE_SQL = """
SELECT t.org_id AS org_id, t.id AS town_id, gt.state AS town_state, gc.name AS town_county,
       o.id AS office_id, o.region AS region
FROM towns t
JOIN geo_towns gt ON gt.geoid = t.geoid
JOIN geo_counties gc ON gc.id = gt.county_id
JOIN offices o ON o.town_id = t.id AND o.org_id = t.org_id
WHERE t.is_active AND NOT o.is_closed {org}
ORDER BY t.org_id, t.id, o.id
"""
_TOWNS_SQL = "SELECT COUNT(*) FROM towns t WHERE t.is_active AND t.geoid IS NOT NULL {org}"
_NOGEO_SQL = """
SELECT t.org_id AS org_id, t.id AS town_id, o.id AS office_id,
       (o.id IS NOT NULL AND NOT o.is_closed) AS is_open
FROM towns t
LEFT JOIN offices o ON o.town_id = t.id AND o.org_id = t.org_id
WHERE t.is_active AND t.geoid IS NULL {org}
ORDER BY t.org_id, t.id, o.id
"""


def run_check(db, org: str | None = None) -> dict:
    from sqlalchemy import text

    clause = "AND t.org_id LIKE :org" if org else ""
    params = {"org": org + "%"} if org else {}
    rows = [dict(r._mapping) for r in db.execute(text(_OFFICE_SQL.format(org=clause)), params)]
    towns_checked = db.execute(text(_TOWNS_SQL.format(org=clause)), params).scalar() or 0
    nogeo = [{"org_id": r.org_id, "town_id": r.town_id, "office_id": r.office_id, "open": bool(r.is_open)}
             for r in db.execute(text(_NOGEO_SQL.format(org=clause)), params)]
    unparsed = sum(1 for r in rows if region_verdict(r["region"], r["town_state"], r["town_county"]) == "unparsed")
    return {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "towns_checked": int(towns_checked), "offices_checked": len(rows), "unparsed": unparsed,
            "findings": findings(rows), "no_geoid": no_geoid(nogeo)}


def _write_json(path: str, result: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.chmod(path, 0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only check that town rows agree with their offices' county or state.")
    parser.add_argument("--check", action="store_true", help="run the check (the only mode)")
    parser.add_argument("--org", default=None, help="one clinic's id (or its first characters)")
    parser.add_argument("--json", default=None, metavar="OUT", help="also write the result here (mode 0600)")
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--db-url-env", default=None, metavar="FILE", help="file with a DATABASE_URL line")
    src.add_argument("--db-url", default=None, help="a database URL (a local copy)")
    args = parser.parse_args(argv)
    if not args.check:
        parser.print_usage(sys.stderr)
        return 2
    try:
        db = _open_session(args)
        try:
            begin_read_only(db)
            result = run_check(db, args.org)
        finally:
            try:
                _end_read_only(db)
            finally:
                db.close()
    except Exception:  # never print the cause: it can carry the connection text
        print("could not read the database", file=sys.stderr)
        return 2
    print(f"towns checked:   {result['towns_checked']}")
    print(f"offices checked: {result['offices_checked']}")
    print(f"unparsed region: {result['unparsed']}")
    print(f"findings:        {len(result['findings'])}")
    for f in result["findings"]:
        ids = ",".join(str(i) for i in f["offices"])
        said = "; ".join(f["said"])
        print(f"  town {f['town_id']} (clinic {f['org']}): town is in {f['town_county']} ({f['town_state']}); "
              f"offices {ids} say {said}")
    for org, n in result["no_geoid"].items():
        ids = ",".join(str(i) for i in n["office_ids"])
        print(f"no geoid: clinic {org}: {n['towns']} towns, {n['open_offices']} open offices"
              + (f" ({ids})" if ids else ""))
    if args.json:
        _write_json(args.json, result)
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
