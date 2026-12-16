"""The vendored geography reference, read once and checksum verified.

    app/data/geo/geography-census-2020.1.json   (+ .sha256)

It holds Census towns, counties and other names (see the file's "about" and "rules"). The file is refused
(ChecksumMismatch) when its sha256 is not the first word of its .sha256 side file, when it has no side file, when its
inner "version" is not the version in its name, or when it is the pinned version and its sha256 is not PINNED_SHA256:
a rebuilt file cannot stand in for the reviewed one without a code change here.

Natural-key lookups only: town(geoid), county(fips), place(place id), place_id(geoid, key). Resolving printed text to
a town needs name rules this module does not hold: a writer sends a typed town instead (app/geo_write.py).
Only the columns the app reads are kept in memory (no zips, doors or sources). `python -m app.admin db
load-reference` loads the same rows into geo_counties, geo_towns and geo_places.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

GEO_DIR = Path(__file__).resolve().parent / "data" / "geo"
PINNED_VERSION = "census-2020.1"
PINNED_SHA256 = "60cee62a55d83182f4b2e52a1517dd7f770ba27795d095ff3dfc046d05424d5e"
REFERENCE_FILE = GEO_DIR / f"geography-{PINNED_VERSION}.json"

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
    if name.startswith("geography-") and name.endswith(".json"):
        return name[len("geography-"):-len(".json")]
    return ""


@dataclass(frozen=True)
class Reference:
    path: str
    version: str
    sha256: str
    counties: dict   # fips -> {id, state, name}
    towns: dict      # geoid -> {geoid, state, name, display, label, kind, county_id}
    places: dict     # place id -> {id, state, key, name, card, kind, scope, geoid}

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
    doc = json.loads(data.decode("utf-8"))
    version = doc.get("version")
    if version != _version_of(p):
        raise ChecksumMismatch(f"{p.name}: inner version {version!r} is not the version in its name")
    if version == PINNED_VERSION and got != PINNED_SHA256:
        raise ChecksumMismatch(f"{p.name}: checksum {got} is not the pinned {PINNED_SHA256}")
    counties = {c["id"]: {k: c[k] for k in COUNTY_FIELDS} for c in doc["counties"]}
    towns = {t["geoid"]: {k: t[k] for k in TOWN_FIELDS} for t in doc["towns"]}
    places = {}
    for r in doc["other_names"]:
        pid = place_id(r["geoid"], r["key"])
        if pid in places:
            raise ChecksumMismatch(f"{p.name}: two other names share the place id {pid}")
        places[pid] = {"id": pid, **{k: r[k] for k in PLACE_FIELDS if k != "id"}}
    return Reference(path=str(p), version=version, sha256=got, counties=counties, towns=towns, places=places)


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
