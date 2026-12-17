"""The vendored geography reference, read once and checksum verified.

    app/data/geo/geography-census-2025.2.json.gz   (+ .sha256)

It holds Census towns, counties and other names for the 50 states and DC (see the file's "about" and "rules"); it is
remade by tools/build_geography.py. A .json.gz file (format 2) is gzip-compressed JSON lines: a header line, then
one line per table ({"table", "fields", "rows"}), read one table at a time so the tables the app does not use are
never parsed. A plain .json file is version 1's shape (one object, a list of rows per table). The file is refused
(ChecksumMismatch) when its sha256 is not the first word of its .sha256 side file, when it has no side file, when its
inner "version" is not the version in its name, or when it is the pinned version and its sha256 is not PINNED_SHA256:
a rebuilt file cannot stand in for the reviewed one without a code change here.

Natural-key lookups only: town(geoid), county(fips), place(place id), place_id(geoid, key). Typed text is matched to
a town by app/geo_names.py, which reads the same Reference. Only the columns the app reads are kept in memory, plus
each ZIP's towns by land share and the ZIPs of each other name (no doors or sources). `python -m app.admin db
load-reference` loads the same rows into geo_counties, geo_towns and geo_places.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

GEO_DIR = Path(__file__).resolve().parent / "data" / "geo"
PINNED_VERSION = "census-2025.2"
PINNED_SHA256 = "358a4f5ee29ab868244b1b6e112cd7aab433cea0753b736bce045f8f73d013c5"
REFERENCE_FILE = GEO_DIR / f"geography-{PINNED_VERSION}.json.gz"

COUNTY_FIELDS = ("id", "state", "name")
TOWN_FIELDS = ("geoid", "state", "name", "display", "label", "kind", "county_id")
PLACE_FIELDS = ("id", "state", "key", "name", "card", "kind", "scope", "geoid")


class ChecksumMismatch(Exception):
    """The reference file is not the file its .sha256 names (or its name, or the pin): refused."""


def place_id(geoid: str, key: str) -> str:
    """geo_places.id: '<geoid>:<key with spaces as ->'."""
    return f"{geoid}:{key.replace(' ', '-')}"


def _version_of(path: Path) -> str:
    name = path.name
    for suffix in (".json.gz", ".json"):
        if name.startswith("geography-") and name.endswith(suffix):
            return name[len("geography-"):-len(suffix)]
    return ""


def _rows(table):
    """A table's rows as dicts, one at a time: format 2 ({"fields", "rows"}) or version 1 (a list of objects)."""
    if isinstance(table, dict):
        fields, rows = table["fields"], table["rows"]
        while rows:
            # popped from the end so each row's list is freed as soon as it is read
            yield dict(zip(fields, rows.pop()))
        return
    yield from table


TABLES_READ = ("counties", "towns", "other_names", "zips")


def _tables(p: Path, raw: bytes, wanted):
    """(header, iterator of (table name, rows as dicts)) for the tables named. Format 2 is parsed one table line at
    a time, so only one table's text is held as objects at once."""
    if not p.name.endswith(".gz"):
        doc = json.loads(raw.decode("utf-8"))
        return doc, ((name, _rows(doc[name])) for name in wanted if name in doc)
    lines = gzip.decompress(raw).split(b"\n")
    head = json.loads(lines[0])

    def walk():
        for i in range(1, len(lines)):
            line = lines[i]
            if not line.strip():
                continue
            name = line[:200].split(b'"table":"', 1)[1].split(b'"', 1)[0].decode()
            lines[i] = b""
            if name in wanted:
                yield name, _rows(json.loads(line))
    return head, walk()


def read_document(path: str | Path, tables=None) -> dict:
    """The whole parsed file, unchecked (for tools and tests): the header's keys plus each table as a list of
    dicts."""
    p = Path(path)
    head, it = _tables(p, p.read_bytes(), tables or ("counties", "towns", "other_names", "zips", "unresolved",
                                                     "places"))
    doc = dict(head)
    for name, rows in it:
        doc[name] = list(rows)[::-1]
    return doc


@dataclass(frozen=True)
class Reference:
    path: str
    version: str
    sha256: str
    counties: dict   # fips -> {id, state, name}
    towns: dict      # geoid -> {geoid, state, name, display, label, kind, county_id}
    places: dict     # place id -> {id, state, key, name, card, kind, scope, geoid}
    zip_towns: dict = field(default_factory=dict)   # zip -> {geoid: share of the ZIP's land}
    zip_state: dict = field(default_factory=dict)   # zip -> state
    place_zips: dict = field(default_factory=dict)  # place id -> frozenset of ZIPs
    centers: dict = field(default_factory=dict)     # geoid -> (lat, lon), when the file gives one
    post_offices: frozenset = frozenset()           # place ids of other names the USPS gives a post office

    def county_rows(self) -> list[dict]:
        return [dict(self.counties[k]) for k in sorted(self.counties)]

    def town_rows(self) -> list[dict]:
        return [dict(self.towns[k]) for k in sorted(self.towns)]

    def place_rows(self) -> list[dict]:
        return [dict(self.places[k]) for k in sorted(self.places)]


def load(path: str | Path | None = None) -> Reference:
    """Read and verify a reference file (the vendored one by default). Not cached: see reference()."""
    p = Path(path) if path else REFERENCE_FILE
    data = p.read_bytes()
    side = Path(str(p) + ".sha256")
    if not side.exists():
        raise ChecksumMismatch(f"{p.name}: no {side.name} beside it")
    want = side.read_text(encoding="utf-8").split()
    got = hashlib.sha256(data).hexdigest()
    if not want or want[0] != got:
        raise ChecksumMismatch(f"{p.name}: checksum {got} is not the one in {side.name}")
    head, tables = _tables(p, data, TABLES_READ)
    del data
    version = head.get("version")
    if version != _version_of(p):
        raise ChecksumMismatch(f"{p.name}: inner version {version!r} is not the version in its name")
    if version == PINNED_VERSION and got != PINNED_SHA256:
        raise ChecksumMismatch(f"{p.name}: checksum {got} is not the pinned {PINNED_SHA256}")
    counties, towns, centers, places, place_zips, zip_towns, zip_state = {}, {}, {}, {}, {}, {}, {}
    post_offices = set()
    for name, rows in tables:
        if name == "counties":
            counties = {c["id"]: {k: _i(c[k]) for k in COUNTY_FIELDS} for c in rows}
        elif name == "towns":
            for t in rows:
                towns[t["geoid"]] = {k: _i(t[k]) for k in TOWN_FIELDS}
                if t.get("lat") is not None and t.get("lon") is not None:
                    centers[t["geoid"]] = (t["lat"], t["lon"])
        elif name == "other_names":
            for r in rows:
                pid = place_id(r["geoid"], r["key"])
                if pid in places:
                    raise ChecksumMismatch(f"{p.name}: two other names share the place id {pid}")
                places[pid] = {"id": pid, **{k: _i(r[k]) for k in PLACE_FIELDS if k != "id"}}
                if r.get("zips"):
                    place_zips[pid] = frozenset(_i(z) for z in r["zips"])
                if "usps locale" in (r.get("sources") or ()):
                    post_offices.add(pid)
        elif name == "zips":
            for z in rows:
                zip_state[_i(z["zip"])] = _i(z["state"])
                zip_towns[_i(z["zip"])] = {_i(row[0]): row[1] for row in z["towns"] if row[1] is not None}
        del rows
    return Reference(path=str(p), version=version, sha256=got, counties=counties, towns=towns, places=places,
                     zip_towns=zip_towns, zip_state=zip_state, place_zips=place_zips, centers=centers,
                     post_offices=frozenset(post_offices))


def _i(value):
    """Short repeated text (states, kinds, county ids, geoids) shared rather than copied per row."""
    return sys.intern(value) if isinstance(value, str) and len(value) <= 12 else value


@lru_cache(maxsize=1)
def reference() -> Reference:
    """The vendored reference, loaded and verified once per process."""
    return load()


def town(geoid: str) -> dict | None:
    row = reference().towns.get(geoid)
    return dict(row) if row else None


def county(fips: str) -> dict | None:
    row = reference().counties.get(fips)
    return dict(row) if row else None


def place(pid: str) -> dict | None:
    row = reference().places.get(pid)
    return dict(row) if row else None
