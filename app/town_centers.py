"""Town centers: where the map measures a town from (docs/map.md).

A town's center is the internal point of its Census place: the point the U.S. Census Bureau publishes for every
place (`INTPTLAT`/`INTPTLONG` in its Gazetteer files, public domain). The points live in the `town_centers`
reference table, which no organization owns. `python -m app.admin db load-town-centers` fills it from one of two
file formats (`read_file`):

* a JSON file shaped like `sample-data/town-centers.json`: `{"towns": {"<Name>, <ST>" | "<Name>":
  {"geoid", "lat", "lon"}}}`. A key without ", ST" takes its state from the GEOID's first two digits;
* a Census Gazetteer places file (tab-separated, with the columns `GEOID`, `NAME`, `INTPTLAT` and `INTPTLONG`,
  and `USPS` for the state). Its names carry the kind of place ("Columbus city", "Abbeville CDP"); the kind is
  taken off, so the stored name is the town's own;
* or, with `--reference`, the geography reference itself (`from_reference`): every town's internal point under
  its own GEOID, a 7-digit place or a 10-digit county subdivision.

`centers_for_towns` matches an organization's towns to the table, one town at a time:

1. a town filed with a Census GEOID matches by GEOID only: the row of the same GEOID, else (a 10-digit county
   subdivision id) the place with the same state and five-digit code, which the Census gives to a place and a
   county subdivision that are the same town. No match by GEOID: no center (never a namesake);
2. a town with no GEOID matches by its name and state: the one row of that state with the same name (case and
   extra spaces aside). Two or more rows of that name in that state: no center.

No center is ever made up: an office whose town has none gets none, and the map says it measures from the middle
of the results instead.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from .models import TownCenter

#: The most a town centers file may weigh. The national Gazetteer places file is about 4 MB.
MAX_FILE_BYTES = 16 * 1024 * 1024
#: The most rows a file may hold. The national Gazetteer places file holds about 32,000.
MAX_ROWS = 100_000
BATCH = 1_000

# The two-digit state FIPS code -> the state's two-letter code (the 50 states, DC and Puerto Rico).
STATE_BY_FIPS = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT", "10": "DE", "11": "DC",
    "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN", "19": "IA", "20": "KS", "21": "KY",
    "22": "LA", "23": "ME", "24": "MD", "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT",
    "31": "NE", "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND", "39": "OH",
    "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT",
    "50": "VT", "51": "VA", "53": "WA", "54": "WV", "55": "WI", "56": "WY", "72": "PR",
}

_PLACE_GEOID = re.compile(r"^[0-9]{7}$")
_KEY = re.compile(r"^(?P<name>.*?),\s*(?P<state>[A-Za-z]{2})$")
# The kinds of place the Census writes after a place's name, longest first.
_PLACE_KINDS = (
    "consolidated government (balance)", "metropolitan government (balance)", "unified government (balance)",
    "metro government (balance)", "city and borough", "urban county", "municipality", "comunidad",
    "zona urbana", "borough", "village", "city", "town", "CDP",
)
MAX_NAME = 120


class TownCentersError(ValueError):
    """A file the loader will not read. `str(exc)` is one plain sentence that never quotes the file's text."""


@dataclass(frozen=True)
class Center:
    geoid: str
    state: str
    name: str
    lat: float
    lon: float


def _fold(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _point(lat, lon, where: str) -> tuple[float, float]:
    try:
        if isinstance(lat, bool) or isinstance(lon, bool):
            raise ValueError
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise TownCentersError(f"{where}: the point is not two numbers.") from None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise TownCentersError(f"{where}: the point is off the globe.")
    return lat, lon


def _name(raw: str, where: str) -> str:
    name = " ".join((raw or "").split())
    if not name or len(name) > MAX_NAME or any(c in name for c in "<>") or any(ord(c) < 32 for c in name):
        raise TownCentersError(f"{where}: the name is blank, too long or holds < or >.")
    return name


def _state_of(geoid: str, where: str) -> str:
    if not _PLACE_GEOID.match(geoid or ""):
        raise TownCentersError(f"{where}: the GEOID is not a 7-digit Census place id.")
    state = STATE_BY_FIPS.get(geoid[:2])
    if state is None:
        raise TownCentersError(f"{where}: the GEOID's first two digits are not a state code.")
    return state


def without_kind(name: str) -> str:
    """A Gazetteer place name without the kind of place after it: "Columbus city" -> "Columbus"."""
    for kind in _PLACE_KINDS:
        if name.endswith(" " + kind) and len(name) > len(kind) + 1:
            return name[: -len(kind) - 1].rstrip()
    return name


def _read_bytes(path: Path) -> bytes:
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise TownCentersError("The town centers file does not exist.") from None
    if not stat.S_ISREG(info.st_mode):
        raise TownCentersError("The town centers file is not a plain file.")
    if info.st_size > MAX_FILE_BYTES:
        raise TownCentersError(f"The town centers file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    with open(path, "rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise TownCentersError(f"The town centers file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    return raw


def _from_json(data) -> list[Center]:
    if not isinstance(data, dict) or not isinstance(data.get("towns"), dict):
        raise TownCentersError("The JSON file must be an object with a \"towns\" object.")
    if len(data["towns"]) > MAX_ROWS:
        raise TownCentersError(f"The file holds more than {MAX_ROWS:,} towns.")
    out = []
    for i, (key, row) in enumerate(data["towns"].items(), start=1):
        where = f"Town {i}"
        if not isinstance(row, dict):
            raise TownCentersError(f"{where}: the entry is not an object.")
        geoid = row.get("geoid")
        state = _state_of(geoid if isinstance(geoid, str) else "", where)
        found = _KEY.match(key.strip()) if isinstance(key, str) else None
        if found:
            if found.group("state").upper() != state:
                raise TownCentersError(f"{where}: the state after the name is not the GEOID's state.")
            name = _name(found.group("name"), where)
        else:
            name = _name(key if isinstance(key, str) else "", where)
        lat, lon = _point(row.get("lat"), row.get("lon"), where)
        out.append(Center(geoid=geoid, state=state, name=name, lat=lat, lon=lon))
    return out


def _from_gazetteer(text: str) -> list[Center]:
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    try:
        header = [h.strip().upper() for h in next(reader)]
    except StopIteration:
        raise TownCentersError("The file is empty.") from None
    need = ("GEOID", "NAME", "INTPTLAT", "INTPTLONG")
    if not all(h in header for h in need):
        raise TownCentersError("A Gazetteer file needs the columns GEOID, NAME, INTPTLAT and INTPTLONG.")
    col = {h: header.index(h) for h in (*need, "USPS") if h in header}
    out = []
    for i, cells in enumerate(reader, start=1):
        if not any(c.strip() for c in cells):
            continue
        if i > MAX_ROWS:
            raise TownCentersError(f"The file holds more than {MAX_ROWS:,} rows.")
        where = f"Row {i}"
        if len(cells) < len(header):
            raise TownCentersError(f"{where}: the row has fewer cells than the header.")
        geoid = cells[col["GEOID"]].strip()
        state = _state_of(geoid, where)
        if "USPS" in col and cells[col["USPS"]].strip().upper() != state:
            raise TownCentersError(f"{where}: USPS is not the GEOID's state.")
        name = _name(without_kind(" ".join(cells[col["NAME"]].split())), where)
        lat, lon = _point(cells[col["INTPTLAT"]].strip(), cells[col["INTPTLONG"]].strip(), where)
        out.append(Center(geoid=geoid, state=state, name=name, lat=lat, lon=lon))
    return out


def read_file(path, *, states: Optional[Iterable[str]] = None) -> list[Center]:
    """Every center in the file (JSON or Gazetteer, told apart by the first character), or those of `states`.
    Refuses the whole file on any bad row, and a GEOID given twice."""
    raw = _read_bytes(Path(path))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("latin-1")
        except UnicodeDecodeError:  # pragma: no cover -- latin-1 decodes every byte
            raise TownCentersError("The file is not text.") from None
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            raise TownCentersError("The file starts like JSON but is not valid JSON.") from None
        centers = _from_json(data)
    else:
        centers = _from_gazetteer(text)
    seen: set[str] = set()
    for c in centers:
        if c.geoid in seen:
            raise TownCentersError("A GEOID is given twice in the file.")
        seen.add(c.geoid)
    if states is not None:
        wanted = {s.strip().upper() for s in states if s.strip()}
        unknown = wanted - set(STATE_BY_FIPS.values())
        if unknown:
            raise TownCentersError("--states names something that is not a two-letter state code.")
        centers = [c for c in centers if c.state in wanted]
    return centers


@dataclass
class LoadReport:
    offered: int = 0
    added: int = 0
    replaced: int = 0
    unchanged: int = 0
    applied: bool = False

    def sentence(self) -> str:
        verb = "loaded" if self.applied else "would be loaded"
        return (f"{self.added + self.replaced} town centers {verb} ({self.added} new, {self.replaced} moved); "
                f"{self.unchanged} already there; {self.offered} in the file.")


def from_reference(ref) -> list[Center]:
    """The centers the geography reference (app/geo_reference.py) carries: one per town, under the town's GEOID
    (a 7-digit place or a 10-digit county subdivision) and its name."""
    out = []
    for geoid in sorted(ref.centers):
        town = ref.towns.get(geoid)
        if town is None:
            continue
        lat, lon = ref.centers[geoid]
        out.append(Center(geoid=geoid, state=town["state"], name=town["name"], lat=float(lat), lon=float(lon)))
    return out


def load(db: Session, centers: list[Center], *, apply: bool) -> LoadReport:
    """Add the centers the table lacks and move the ones whose name or point changed (by GEOID). Rows the file
    does not name stay. Commits on `apply`, else rolls back."""
    report = LoadReport(offered=len(centers))
    try:
        have = {}
        ids = [c.geoid for c in centers]
        for start in range(0, len(ids), BATCH):
            chunk = ids[start:start + BATCH]
            for row in db.execute(select(TownCenter.geoid, TownCenter.state, TownCenter.name, TownCenter.lat,
                                         TownCenter.lon).where(TownCenter.geoid.in_(chunk))):
                have[row.geoid] = Center(row.geoid, row.state, row.name, row.lat, row.lon)
        fresh, moved = [], []
        for c in centers:
            old = have.get(c.geoid)
            if old is None:
                fresh.append(c)
            elif old != c:
                moved.append(c)
        report.added, report.replaced = len(fresh), len(moved)
        report.unchanged = len(centers) - len(fresh) - len(moved)
        if moved:
            moved_ids = [c.geoid for c in moved]
            for start in range(0, len(moved_ids), BATCH):
                db.execute(delete(TownCenter).where(TownCenter.geoid.in_(moved_ids[start:start + BATCH])))
        rows = [vars(c) for c in fresh + moved]
        for start in range(0, len(rows), BATCH):
            db.execute(insert(TownCenter), rows[start:start + BATCH])
        if apply:
            db.commit()
            report.applied = True
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    return report


@dataclass(frozen=True)
class TownKey:
    """What a town is matched by: its row's id, name, state and Census GEOID (or None)."""
    id: int
    name: str
    state: str
    geoid: Optional[str]


def _place_of(geoid: str) -> Optional[str]:
    """The place GEOID with the same state and code as a 10-digit county subdivision GEOID."""
    if geoid and len(geoid) == 10 and geoid.isdigit():
        return geoid[:2] + geoid[5:]
    return None


def centers_for_towns(db: Session, towns: Iterable[TownKey]) -> dict[int, tuple[float, float]]:
    """{town id: (lat, lon)} for the towns that have a center (the module docstring's rules)."""
    towns = list(towns)
    filed = [t for t in towns if t.geoid]
    unfiled = [t for t in towns if not t.geoid and (t.state or "").strip() and (t.name or "").strip()]
    out: dict[int, tuple[float, float]] = {}
    if filed:
        wanted = {t.geoid for t in filed} | {p for t in filed if (p := _place_of(t.geoid))}
        rows = {r.geoid: (r.lat, r.lon) for r in db.execute(
            select(TownCenter.geoid, TownCenter.lat, TownCenter.lon).where(TownCenter.geoid.in_(sorted(wanted))))}
        for t in filed:
            point = rows.get(t.geoid) or rows.get(_place_of(t.geoid) or "")
            if point is not None:
                out[t.id] = point
    if unfiled:
        states = sorted({t.state.strip().upper() for t in unfiled})
        by_name: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for r in db.execute(select(TownCenter.state, TownCenter.name, TownCenter.lat, TownCenter.lon)
                            .where(TownCenter.state.in_(states))):
            by_name.setdefault((r.state, _fold(r.name)), []).append((r.lat, r.lon))
        for t in unfiled:
            hits = by_name.get((t.state.strip().upper(), _fold(t.name)), [])
            if len(hits) == 1:
                out[t.id] = hits[0]
    return out


__all__ = ["Center", "LoadReport", "STATE_BY_FIPS", "TownCentersError", "TownKey", "centers_for_towns",
           "from_reference", "load", "read_file", "without_kind"]
