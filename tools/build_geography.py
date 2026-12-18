"""Remake the geography reference from named public files.

    python3 tools/build_geography.py --src DIR [--previous FILE] [--out app/data/geo]

DIR holds the files of SOURCES below, under the names given there; each is checked against its sha256 before it is
read, and the build stops on any difference. --previous is version 1 of the reference
(geography-census-2020.1.json, sha256 in PREVIOUS); by default it is read from this repository's history
(`git show ca74b88:app/data/geo/geography-census-2020.1.json`). Nothing is downloaded. Two builds from the same
files give the same bytes: rows are sorted and the file carries no clock.

Writes geography-<VERSION>.json.gz and its .sha256 ("<sha256>  <file name>"), and prints the counts.

What it builds (the file's "rules" say the same in fewer words):

* The twelve states of version 1 (CT DC DE MA MD ME NH NJ NY PA RI VT) are copied from it unchanged: towns,
  counties, other names, unresolved names, ZIPs and the name-rule table. Only a center (lat, lon) is added to each
  town, from the 2025 Gazetteer row of the same GEOID.
* Every other state: each Census place of the 2025 Gazetteer, incorporated (active, or the balance of a
  consolidated government) and Census-designated (CDP); an inactive or nonfunctioning place is left out. Its name
  is the Gazetteer name without the kind of place ("Columbus city" -> Columbus). Its county is the county holding
  most of its 2020 population (Census population estimates, place parts by county); a place with no such row (a
  CDP) takes the county holding its internal point (cartographic county boundaries).
* In MI MN WI IL IN OH ND SD NE KS MO, a minor civil division that is an active government is a town too, when no
  Census place of the state carries its name and a USPS post office of that name serves a ZIP whose land it holds
  (at least 5%): the name people write on an address. It shows as "Canton Township" or (WI) "Town of Vienna".
* Everyday names: a place whose Gazetteer name is an official form is shown by the name people use, kept as its
  "name" underneath. The forms: a bracketed name ("San Buenaventura (Ventura)"), the city of a consolidated or
  metro government, urban county or balance ("Nashville-Davidson", "Louisville/Jefferson County", "Macon-Bibb
  County"), "Urban " before the name ("Urban Honolulu") and " City" after it ("Boise City"). A form is shown when
  it is the USPS physical city of the delivery areas of the ZIPs in which the place holds more land than any other
  place, weighted by that land; otherwise the name before the brackets, or the city of a city-county, is shown,
  and a name that would only drop "Urban " or "City" is kept.
* Labels: the shown name, plus ", <County>" when it repeats in the state, plus the kind when it repeats in the county.
* ZIPs: towns and counties of each ZIP by land share (Census 2020 ZCTA relationship files).
* Other names: a USPS post office name (ZIP Locale Detail, locale types P, S, B and C) that is no town's name is an
  other name of the town holding at least half of each of its ZIPs' land. One such town for all its ZIPs: the
  name alone decides (scope "name"). Two or more: one row per town, and the ZIP decides (scope "zip"). No town
  holding half of any of its ZIPs: unresolved, with the towns that hold some of its land. A name whose ZIPs hold
  no land (post office boxes) is an other name of the town holding half the land of the ZIP its post office stands
  in ("La Jolla" -> San Diego).
* Puerto Rico is left out: its addresses name a municipio and an urbanization, which needs rules of its own.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.geo_names import bare, key  # noqa: E402  (the same spelling rules the app uses)

VERSION = "census-2025.2"
OUT = ROOT / "app" / "data" / "geo"

GAZ = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/"
REL = "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/"
SOURCES = [
    {"name": "gaz_place", "file": "2025_Gaz_place_national.zip", "url": GAZ + "2025_Gaz_place_national.zip",
     "sha256": "49644173a453469d9bd77fb7a493b027f87567e209edaf2078aac7543ac2ee29"},
    {"name": "gaz_cousub", "file": "2025_Gaz_cousubs_national.zip", "url": GAZ + "2025_Gaz_cousubs_national.zip",
     "sha256": "5e498edbf27e2426ec6661415851ea42c6a635f3cc3a2b79eccc2c3c19b2892e"},
    {"name": "gaz_county", "file": "2025_Gaz_counties_national.zip", "url": GAZ + "2025_Gaz_counties_national.zip",
     "sha256": "4c90d0f805779923b5958ab13d0c1e9b99fe4932b786bfcf75dd739bb2dcb4ea"},
    {"name": "gaz_place_2023", "file": "2023_Gaz_place_national.zip",
     "url": "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2023_Gazetteer/2023_Gaz_place_national.zip",
     "sha256": "3c8b23c0dcdb15c0ebd16fee7373e032466e6b585650aa219bc1bee5ac8bd58f"},
    {"name": "county_shapes", "file": "cb_2025_us_county_500k.zip",
     "url": "https://www2.census.gov/geo/tiger/GENZ2025/shp/cb_2025_us_county_500k.zip",
     "sha256": "aa976c00b181939755d0da757f4c7c2dc0103c3b3b4530fb2a91c2bb62fc777c"},
    {"name": "population", "file": "sub-est2025.csv",
     "url": "https://www2.census.gov/programs-surveys/popest/datasets/2020-2025/cities/totals/sub-est2025.csv",
     "sha256": "e3508f5201465913476d4ddf91740f191f7977c9f2614a2a7e30b5fd22027934"},
    {"name": "zcta_place", "file": "tab20_zcta520_place20_natl.txt", "url": REL + "tab20_zcta520_place20_natl.txt",
     "sha256": "698a5dad71ed419411677d0ffd8ecd9331067f59c472cdd239b92c12f698285d"},
    {"name": "zcta_cousub", "file": "tab20_zcta520_cousub20_natl.txt", "url": REL + "tab20_zcta520_cousub20_natl.txt",
     "sha256": "406d2f1b11692a185e930e53f63a68951e5b64dbb7b0cf201a934a8e54aee27b"},
    {"name": "usps_locale", "file": "ZIP_Locale_Detail.xlsx",
     "url": "https://postalpro.usps.com/mnt/glusterfs/2026-09/ZIP_Locale_Detail.xlsx",
     "sha256": "8c7df9f02b5125f96e483ceeba543b3ceb4824a7ad1809bd53bc8f9d309fb02a"},
]
PREVIOUS = {"name": "previous", "file": "geography-census-2020.1.json", "commit": "ca74b88",
            "sha256": "60cee62a55d83182f4b2e52a1517dd7f770ba27795d095ff3dfc046d05424d5e"}

FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10", "DC": "11",
    "FL": "12", "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21",
    "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28", "MO": "29", "MT": "30",
    "NE": "31", "NV": "32", "NH": "33", "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39",
    "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49",
    "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55", "WY": "56",
}
BY_FIPS = {v: k for k, v in FIPS.items()}
KEPT = {"CT", "DC", "DE", "MA", "MD", "ME", "NH", "NJ", "NY", "PA", "RI", "VT"}
MCD_STATES = {"MI", "MN", "WI", "IL", "IN", "OH", "ND", "SD", "NE", "KS", "MO"}
PLACE_FUNCSTAT = {"A", "B", "S", "F"}      # active, partly consolidated, CDP, balance of a consolidated government
MCD_FUNCSTAT = {"A", "B", "C"}             # active governments
USPS_TYPES = {"P", "S", "B", "C"}          # post office, station, branch, community post office
HALF = 0.5
SPAN_MIN = 0.05
# The kinds of place the Gazetteer writes after a name, longest first (case as written).
PLACE_SUFFIXES = ("unified government", "consolidated government", "metropolitan government", "metro government",
                  "urban county", "city and borough", "municipality", "corporation", "borough", "village", "city",
                  "town", "CDP")

TOWN_FIELDS = ["geoid", "state", "name", "census_name", "kind", "county_id", "display", "label", "lat", "lon"]
COUNTY_FIELDS = ["id", "state", "name"]
OTHER_FIELDS = ["geoid", "state", "key", "name", "card", "kind", "scope", "zips", "places", "doors", "sources"]
UNRESOLVED_FIELDS = ["state", "key", "name", "reason", "candidates", "zips", "sources"]
ZIP_FIELDS = ["zip", "state", "land", "towns", "counties"]
PLACE_FIELDS = ["state", "key", "counties"]

RULES = {
    "kept": "CT, DC, DE, MA, MD, ME, NH, NJ, NY, PA, RI, VT: every row of version census-2020.1, unchanged, under "
            "the rules below that name them; each town gains its center.",
    "national places": "Every other state: each Census place of the 2025 Gazetteer, incorporated (active, or the "
                       "balance of a consolidated government) or Census-designated; inactive and nonfunctioning "
                       "places are left out. Name: the Gazetteer name without its kind of place. County: the county "
                       "holding most of its 2020 population (population estimates, place parts by county), else the "
                       "county holding its internal point.",
    "townships": "MI, MN, WI, IL, IN, OH, ND, SD, NE, KS, MO: an active minor civil division is a town when no "
                 "Census place of the state carries its name and a USPS post office of that name serves a ZIP "
                 "holding at least 5% of its land; shown as \"<Name> Township\" or, in WI, \"Town of <Name>\".",
    "national zips": "Outside the kept states, a ZIP's towns and counties are those holding its land, with their "
                     "share (Census 2020 ZCTA x place and ZCTA x county subdivision); a ZIP with no land names none.",
    "national postal": "Outside the kept states, a USPS post office name (locale types P, S, B, C) that is no town's "
                       "name is an other name of the town holding at least half of the land of each of its ZIPs: "
                       "scope name when one town does so for every ZIP with land, scope zip (one row per town) when "
                       "two or more do; otherwise it is unresolved and lists the towns holding 5% or more.",
    "everyday names": "Outside the kept states, a place whose Gazetteer name is an official form (bracketed name, "
                      "city of a consolidated or metro government, urban county or balance, \"Urban \" before or "
                      "\" City\" after the name) is shown (display) by the form that is the USPS physical city of "
                      "the ZIPs in which it holds the most land; else by the name before the brackets or the city of "
                      "the city-county; its name stays the Gazetteer one.",
    "post office boxes": "Outside the kept states, a USPS post office name whose ZIPs hold no land is an other name "
                         "of the town holding at least half the land of the ZIP its post office stands in.",
    "centers": "lat, lon: the internal point the 2025 Gazetteer gives for the town's GEOID (2023 Gazetteer for a "
               "place it no longer lists); a town with neither has none.",
    "puerto rico": "Left out: addresses there name a municipio and an urbanization, which needs rules of its own.",
}


# ------------------------------------------------------------------------------------------------- reading

def _check(path: Path, want: str) -> Path:
    if not path.is_file():
        sys.exit(f"missing source file: {path.name}")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        sys.exit(f"{path.name}: sha256 {h.hexdigest()} is not the expected {want}")
    return path


def _pipe_rows(path: Path, member: str | None = None):
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            name = member or next(n for n in zf.namelist() if n.endswith(".txt"))
            text = zf.read(name).decode("utf-8-sig")
    else:
        text = path.read_text(encoding="utf-8-sig")
    first = text.split("\n", 1)[0]
    reader = csv.reader(io.StringIO(text), delimiter="|" if "|" in first else "\t")
    head = [h.strip() for h in next(reader)]
    for cells in reader:
        yield {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(head)}


def xlsx_rows(path: Path):
    """Rows of the first sheet of an .xlsx file, as lists of text (shared and inline strings)."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as zf:
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            with zf.open("xl/sharedStrings.xml") as fh:
                for _ev, el in ET.iterparse(fh):
                    if el.tag == ns + "si":
                        shared.append("".join(t.text or "" for t in el.iter(ns + "t")))
                        el.clear()
        with zf.open("xl/worksheets/sheet1.xml") as fh:
            for _ev, el in ET.iterparse(fh):
                if el.tag != ns + "row":
                    continue
                cells = {}
                for c in el.iter(ns + "c"):
                    ref = re.match(r"[A-Z]+", c.get("r", "")).group(0)
                    col = 0
                    for ch in ref:
                        col = col * 26 + ord(ch) - 64
                    t = c.get("t")
                    if t == "s":
                        v = c.find(ns + "v")
                        val = shared[int(v.text)] if v is not None else ""
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(ns + "t"))
                    else:
                        v = c.find(ns + "v")
                        val = v.text if v is not None and v.text else ""
                    cells[col - 1] = val.strip()
                el.clear()
                if cells:
                    yield [cells.get(i, "") for i in range(max(cells) + 1)]


class CountyShapes:
    """County polygons of a cartographic boundary shapefile; `county_of(lat, lon)` by even-odd ray casting."""

    def __init__(self, path: Path):
        with zipfile.ZipFile(path) as zf:
            shp = zf.read(next(n for n in zf.namelist() if n.endswith(".shp")))
            dbf = zf.read(next(n for n in zf.namelist() if n.endswith(".dbf")))
        ids = self._dbf_ids(dbf)
        self.shapes = []
        pos = 100
        i = 0
        while pos < len(shp):
            _num, length = struct.unpack(">ii", shp[pos:pos + 8])
            body = shp[pos + 8: pos + 8 + length * 2]
            pos += 8 + length * 2
            stype = struct.unpack("<i", body[:4])[0]
            gid = ids[i]
            i += 1
            if stype != 5:
                continue
            xmin, ymin, xmax, ymax = struct.unpack("<4d", body[4:36])
            nparts, npoints = struct.unpack("<ii", body[36:44])
            parts = list(struct.unpack(f"<{nparts}i", body[44:44 + 4 * nparts]))
            pts = struct.unpack(f"<{2 * npoints}d", body[44 + 4 * nparts: 44 + 4 * nparts + 16 * npoints])
            rings = []
            for j, start in enumerate(parts):
                end = parts[j + 1] if j + 1 < nparts else npoints
                rings.append([(pts[2 * k], pts[2 * k + 1]) for k in range(start, end)])
            self.shapes.append((gid, (xmin, ymin, xmax, ymax), rings))

    @staticmethod
    def _dbf_ids(dbf: bytes) -> list[str]:
        nrec, hlen, rlen = struct.unpack("<IHH", dbf[4:12])
        fields, off, pos = [], 1, 32
        while dbf[pos] != 0x0D:
            name = dbf[pos:pos + 11].split(b"\0")[0].decode()
            flen = dbf[pos + 16]
            fields.append((name, off, flen))
            off += flen
            pos += 32
        f = {n: (o, ln) for n, o, ln in fields}
        o, ln = f["GEOID"]
        return [dbf[hlen + r * rlen + o: hlen + r * rlen + o + ln].decode().strip() for r in range(nrec)]

    def county_of(self, lat: float, lon: float) -> str | None:
        hits = []
        for gid, (x0, y0, x1, y1), rings in self.shapes:
            if not (x0 <= lon <= x1 and y0 <= lat <= y1):
                continue
            inside = False
            for ring in rings:
                n = len(ring)
                for a in range(n):
                    xa, ya = ring[a]
                    xb, yb = ring[a - 1]
                    if (ya > lat) != (yb > lat) and lon < (xb - xa) * (lat - ya) / (yb - ya) + xa:
                        inside = not inside
            if inside:
                hits.append(gid)
        return hits[0] if len(hits) == 1 else None


def place_name(census: str) -> tuple[str, str]:
    """(name, kind) of a Gazetteer place name: "Columbus city" -> ("Columbus", "city")."""
    name = census
    balance = name.endswith(" (balance)")
    if balance:
        name = name[: -len(" (balance)")]
    for suffix in PLACE_SUFFIXES:
        if name.endswith(" " + suffix):
            return name[: -len(suffix) - 1].strip(), suffix.lower()
    return name, "balance" if balance else "place"


GOVERNMENT_KINDS = {"unified government", "consolidated government", "metropolitan government", "metro government",
                    "urban county", "balance"}


def official_forms(t: dict, county_words: set) -> tuple[list[str], str | None]:
    """(everyday names a place's official Census name may stand for, the plain fallback). The forms: the names in
    and before its brackets ("El Paso de Robles (Paso Robles)"), the city of a city-county ("Nashville-Davidson",
    "Louisville/Jefferson County", "Macon-Bibb County", "Lynchburg, Moore County"), the name without "Urban "
    ("Urban Honolulu") or without " City" ("Boise City"). The fallback, used when the Postal Service confirms no
    form, is the name before the brackets or the city of a city-county; a name that only drops "Urban " or "City"
    has none. ([], None) for a name that is already plain."""
    name, census = t["name"], t["census_name"]
    out, fallback = [], None
    m = re.match(r"^(.*?)\s*\((.+)\)$", name)
    if m:
        out += [m.group(2).strip(), m.group(1).strip()]
        name = fallback = m.group(1).strip()
    parts = re.split(r"\s*[-/,]\s*", name, maxsplit=1)
    if len(parts) == 2:
        if (t["kind"] in GOVERNMENT_KINDS or "(balance)" in census
                or (re.search(r" (County|Parish)$", parts[1])
                    and key(re.sub(r" (County|Parish)$", "", parts[1])) in county_words)):
            out.append(parts[0])
            fallback = fallback or parts[0]
    if name.startswith("Urban "):
        out.append(name[len("Urban "):])
    if name.endswith(" City"):
        out.append(name[: -len(" City")])
    return [o for o in out if o and o != t["name"]], fallback


def everyday_name(t: dict, county_words: set, zip_place: dict, zip_land: dict, usps: dict) -> str | None:
    """The name people use for a place whose Census name is an official form: the form that is the city the U.S.
    Postal Service gives the delivery areas of the ZIPs in which the place holds more land than any other place
    (its "physical city", weighted by that land), else the plain fallback of `official_forms`. None for a plain
    name."""
    forms, fallback = official_forms(t, county_words)
    if not forms:
        return fallback
    weight = Counter()
    for z, parts in zip_place.items():
        land = zip_land.get(z) or 0
        for g, a in parts:
            if g == t["geoid"] and land and a and a == max(x for _, x in parts):
                for n in usps.get((t["state"], z), ()):
                    weight[key(n)] += a
    if weight:
        top = weight.most_common(1)[0][0]
        for f in forms:
            if key(f) == top:
                return f
    return fallback


# ------------------------------------------------------------------------------------------------- building

def read_previous(path: Path | None) -> dict:
    if path is None:
        raw = subprocess.run(["git", "-C", str(ROOT), "show",
                              f"{PREVIOUS['commit']}:app/data/geo/{PREVIOUS['file']}"],
                             check=True, capture_output=True).stdout
    else:
        raw = path.read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != PREVIOUS["sha256"]:
        sys.exit(f"the previous reference's sha256 {got} is not {PREVIOUS['sha256']}")
    return json.loads(raw)


def build(src: Path, previous: Path | None) -> tuple[dict, list[str]]:
    files = {s["name"]: _check(src / s["file"], s["sha256"]) for s in SOURCES}
    prev = read_previous(previous)
    odd: list[str] = list(prev["odd"])
    states = set(FIPS)

    # -- counties
    counties = {}
    for r in _pipe_rows(files["gaz_county"]):
        if r["USPS"] in states and r["USPS"] not in KEPT:
            counties[r["GEOID"]] = {"id": r["GEOID"], "state": r["USPS"], "name": r["NAME"]}
    for c in prev["counties"]:
        if c["state"] in KEPT:
            counties[c["id"]] = {k: c[k] for k in COUNTY_FIELDS}
        elif counties.get(c["id"], {}).get("name") != c["name"]:
            odd.append(f"{c['state']} county {c['id']}: version 1 named it {c['name']!r}, the Gazetteer "
                       f"{counties.get(c['id'], {}).get('name')!r}")

    # -- centers
    centers = {}
    for r in _pipe_rows(files["gaz_place_2023"]):
        centers[r["GEOID"]] = (float(r["INTPTLAT"]), float(r["INTPTLONG"]))
    gaz_places = list(_pipe_rows(files["gaz_place"]))
    gaz_cousubs = list(_pipe_rows(files["gaz_cousub"]))
    for r in gaz_places + gaz_cousubs:
        centers[r["GEOID"]] = (float(r["INTPTLAT"]), float(r["INTPTLONG"]))

    # -- population by county part (incorporated places)
    pop_parts: dict[str, Counter] = defaultdict(Counter)
    with files["population"].open(encoding="latin-1", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["SUMLEV"] == "157":
                pop_parts[r["STATE"] + r["PLACE"]][r["STATE"] + r["COUNTY"]] += int(r["ESTIMATESBASE2020"] or 0)
    shapes = CountyShapes(files["county_shapes"])

    # -- ZIP land (2020)
    zip_land: dict[str, int] = {}
    zip_cousub: dict[str, list] = defaultdict(list)
    for r in _pipe_rows(files["zcta_cousub"]):
        z, g = r["GEOID_ZCTA5_20"], r["GEOID_COUSUB_20"]
        if not re.fullmatch(r"\d{5}", z) or not re.fullmatch(r"\d{10}", g):
            continue
        zip_land[z] = int(r["AREALAND_ZCTA5_20"] or 0)
        zip_cousub[z].append((g, int(r["AREALAND_PART"] or 0)))
    zip_place: dict[str, list] = defaultdict(list)
    for r in _pipe_rows(files["zcta_place"]):
        z, g = r["GEOID_ZCTA5_20"], r["GEOID_PLACE_20"]
        if re.fullmatch(r"\d{5}", z) and re.fullmatch(r"\d{7}", g):
            zip_place[z].append((g, int(r["AREALAND_PART"] or 0)))
    zip_state: dict[str, str] = {}
    for z, ps in zip_cousub.items():
        by = Counter()
        for g, a in ps:
            by[g[:2]] += a
        top = by.most_common(1)[0][0] if by else None
        if top in BY_FIPS:
            zip_state[z] = BY_FIPS[top]

    place_zip_parts: dict[str, list] = defaultdict(list)
    for z, ps in zip_place.items():
        for g, a in ps:
            place_zip_parts[g].append((z, a))
    zip_county_land: dict[str, Counter] = defaultdict(Counter)
    for z, ps in zip_cousub.items():
        for g, a in ps:
            zip_county_land[z][g[:5]] += a

    def county_by_zip_land(g: str) -> str | None:
        """The county holding most of the land of the ZIP parts of a place (its ZIPs' counties, by the place's land
        in each ZIP)."""
        tally = Counter()
        for z, a in place_zip_parts.get(g, ()):
            land = zip_land.get(z) or 0
            for c, ca in zip_county_land.get(z, {}).items():
                if land:
                    tally[c] += a * ca / land
        if not tally:
            return None
        (top, n), *rest = tally.most_common()
        return None if rest and rest[0][1] == n else top

    # -- towns: version 1 for the kept states, Census places elsewhere
    towns: dict[str, dict] = {}
    for t in prev["towns"]:
        if t["state"] in KEPT:
            towns[t["geoid"]] = {k: t[k] for k in TOWN_FIELDS if k in t}
    place_names: dict[str, set] = defaultdict(set)   # state -> bare keys of every Census place
    by_county_note = Counter()
    for r in gaz_places:
        st = r["USPS"]
        if st not in states:
            continue
        name, kind = place_name(r["NAME"])
        place_names[st].add(bare(key(name)))
        if st in KEPT or r["FUNCSTAT"] not in PLACE_FUNCSTAT:
            continue
        g = r["GEOID"]
        parts = pop_parts.get(g)
        county = None
        if parts:
            (top, n), *rest = parts.most_common()
            if n > 0 and not (rest and rest[0][1] == n):
                county = top
                by_county_note["population"] += 1
        if county is None:
            county = shapes.county_of(*centers[g])
            by_county_note["internal point"] += 1
        if county is None:
            county = county_by_zip_land(g)
            by_county_note["ZIP land"] += 1
        if county is None or county not in counties:
            odd.append(f"{st} place {g} ({r['NAME']}): no county could be read; left out")
            continue
        towns[g] = {"geoid": g, "state": st, "name": name, "census_name": r["NAME"],
                    "kind": "cdp" if kind == "cdp" else kind, "county_id": county}
    odd.append(f"counties of national places: by population {by_county_note['population']}, "
               f"by internal point {by_county_note['internal point']}, by ZIP land {by_county_note['ZIP land']}")

    # -- USPS post office names: (state, zip) -> {printed name}
    usps: dict[tuple, set] = defaultdict(set)
    usps_city: dict[tuple, set] = defaultdict(set)   # (state, zip) -> {the physical city of its delivery area}
    rows = xlsx_rows(files["usps_locale"])
    head = [h.upper() for h in next(rows)]
    iz, il, it, ist, ic = (head.index(h) for h in ("DELIVERY ZIPCODE", "LOCALE NAME", "LOCALE TYPE",
                                                     "PHYSICAL STATE", "PHYSICAL CITY"))
    ipz = head.index("PHYSICAL ZIP")
    phys_zip: dict[tuple, set] = defaultdict(set)    # (state, zip) -> the ZIPs its post offices stand in
    for r in rows:
        if len(r) > max(iz, ist, ic) and r[ic] and r[iz].zfill(5)[:5].isdigit():
            z = r[iz].zfill(5)[:5]
            st = zip_state.get(z) or r[ist].upper()
            if st in states and st not in KEPT and r[ist].upper() == st:
                usps_city[(st, z)].add(" ".join(r[ic].split()))
        if len(r) <= max(iz, il, it, ist, ic) or r[it] not in USPS_TYPES or not r[il]:
            continue
        z = r[iz].zfill(5)[:5]
        if not z.isdigit():
            continue
        st = zip_state.get(z) or r[ist].upper()
        if st not in states or st in KEPT:
            continue
        if len(r) > ipz and r[ipz].strip().isdigit() and r[ist].upper() == st:
            phys_zip[(st, z)].add(r[ipz].strip().zfill(5)[:5])
        for name in (r[il], r[ic] if r[ist].upper() == st else ""):
            if name:
                usps[(st, z)].add(" ".join(name.split()).title() if name.isupper() else " ".join(name.split()))


    # -- townships
    usps_keys: dict[tuple, set] = defaultdict(set)   # (state, key) -> zips
    for (st, z), names in usps.items():
        for n in names:
            usps_keys[(st, key(n))].add(z)
    cousub_zip_share: dict[str, dict] = defaultdict(dict)  # cousub geoid -> {zip: share of zip land}
    for z, ps in zip_cousub.items():
        land = zip_land.get(z) or 0
        for g, a in ps:
            if land and a:
                cousub_zip_share[g][z] = a / land
    mcd_count = Counter()
    for r in gaz_cousubs:
        st = r["USPS"]
        if st not in MCD_STATES or r["FUNCSTAT"] not in MCD_FUNCSTAT:
            continue
        nm = r["NAME"]
        if nm.endswith(" charter township"):
            base, kind = nm[: -len(" charter township")], "charter township"
        elif nm.endswith(" township"):
            base, kind = nm[: -len(" township")], "township"
        elif st == "WI" and nm.endswith(" town"):
            base, kind = nm[: -len(" town")], "town"
        else:
            continue
        k = key(base)
        if bare(k) in place_names[st]:
            continue
        zips = usps_keys.get((st, k), set())
        if not any(cousub_zip_share[r["GEOID"]].get(z, 0) >= SPAN_MIN for z in zips):
            continue
        g = r["GEOID"]
        if g[:5] not in counties:
            continue
        towns[g] = {"geoid": g, "state": st, "name": base, "census_name": nm, "kind": kind, "county_id": g[:5],
                    "mcd_display": f"Town of {base}" if kind == "town" else f"{base} Township"}
        mcd_count[st] += 1
    odd.append("townships kept as towns: " + ", ".join(f"{s} {n}" for s, n in sorted(mcd_count.items())))

    # -- display and label (new states)
    new = [t for t in towns.values() if t["state"] not in KEPT]
    county_words = defaultdict(set)
    for c in counties.values():
        county_words[c["state"]].add(key(re.sub(r" (County|Parish|Borough|Census Area|Municipality)$", "",
                                                 c["name"])))
    renamed = []
    for t in new:
        t["display"] = t.pop("mcd_display", t["name"])
        if len(t["geoid"]) == 7:
            plain = everyday_name(t, county_words[t["state"]], zip_place, zip_land, usps_city)
            if plain and plain != t["display"]:
                renamed.append(f"{t['state']} {t['display']} -> {plain}")
                t["display"] = plain
    odd.append(f"official names shown by their everyday name ({len(renamed)}): " + "; ".join(sorted(renamed)))
    in_state = Counter((t["state"], t["display"]) for t in new)
    in_county = Counter((t["county_id"], t["display"]) for t in new)
    for t in new:
        county = counties[t["county_id"]]["name"]
        if in_county[(t["county_id"], t["display"])] > 1:
            t["label"] = f"{t['display']} {t['kind']}, {county}"
        elif in_state[(t["state"], t["display"])] > 1:
            t["label"] = f"{t['display']}, {county}"
        else:
            t["label"] = t["display"]
    labels = Counter((t["state"], t["label"]) for t in towns.values())
    for (st, lab), n in sorted(labels.items()):
        if n > 1:
            odd.append(f"{st}: {n} towns share the label {lab!r}")

    # -- centers onto towns (a kept town whose code changed: the one 2025 subdivision of its county and name)
    by_name20 = defaultdict(list)
    for r in gaz_cousubs:
        by_name20[(r["GEOID"][:5], bare(key(r["NAME"])))].append(r["GEOID"])
    no_center = Counter()
    for g, t in towns.items():
        c = centers.get(g)
        if c is None and len(g) == 10:
            same = by_name20.get((g[:5], bare(key(t["name"]))), [])
            if len(same) == 1:
                c = centers[same[0]]
                odd.append(f"{t['state']} {t['name']} ({g}): center from the 2025 subdivision {same[0]} of the "
                           "same county and name")
        if c is None:
            no_center[t["state"]] += 1
            t["lat"] = t["lon"] = None
        else:
            t["lat"], t["lon"] = round(c[0], 6), round(c[1], 6)
    if no_center:
        odd.append("towns with no center: " + ", ".join(f"{s} {n}" for s, n in sorted(no_center.items())))

    # -- ZIPs (new states)
    kept_zips = {z["zip"] for z in prev["zips"]}
    zips_out = [z for z in prev["zips"] if z["state"] in KEPT]
    zip_towns: dict[str, dict] = {}
    for z in sorted(set(zip_cousub) | set(zip_place)):
        st = zip_state.get(z)
        if st is None or st in KEPT or z in kept_zips:
            continue
        land = zip_land.get(z) or 0
        if not land:
            continue
        got = Counter()
        for g, a in zip_place.get(z, ()):
            if g in towns and a:
                got[g] += a
        cnt = Counter()
        for g, a in zip_cousub.get(z, ()):
            if g in towns and a:
                got[g] += a
            if a and g[:5] in counties:
                cnt[g[:5]] += a
        share = {g: round(a / land, 4) for g, a in got.items() if round(a / land, 4) > 0}
        zip_towns[z] = share
        zips_out.append({"zip": z, "state": st, "land": land,
                         "towns": [[g, s, "census zcta"] for g, s in sorted(share.items(), key=lambda x: (-x[1], x[0]))],
                         "counties": [[c, round(a / land, 4)] for c, a in sorted(cnt.items(), key=lambda x: (-x[1], x[0]))
                                      if round(a / land, 4) > 0]})

    # -- other names: version 1 rows for kept and sample states, USPS names elsewhere
    other = {}
    for p in prev["other_names"]:
        if p["state"] in KEPT or p["geoid"] in towns:
            other[(p["state"], p["key"], p["geoid"])] = {k: p[k] for k in OTHER_FIELDS}
    unresolved = [u for u in prev["unresolved"] if u["state"] in KEPT]
    town_keys: dict[str, set] = defaultdict(set)
    for t in towns.values():
        for text in (t["name"], t["display"]):
            town_keys[t["state"]].update({key(text), bare(key(text))})
    printed: dict[tuple, dict] = {}
    for (st, z), names in sorted(usps.items()):
        for n in sorted(names):
            k = key(n)
            if not k or k in town_keys[st] or bare(k) in town_keys[st]:
                continue
            entry = printed.setdefault((st, k), {"names": Counter(), "zips": set()})
            entry["names"][n] += 1
            entry["zips"].add(z)
    for (st, k), entry in sorted(printed.items()):
        name = sorted(entry["names"].items(), key=lambda x: (-x[1], x[0]))[0][0]
        per_town: dict[str, dict] = defaultdict(dict)
        loose, with_land = [], 0
        for z in sorted(entry["zips"]):
            share = zip_towns.get(z) or {}
            if not share:
                continue
            with_land += 1
            top = [(g, s) for g, s in share.items() if s >= HALF and towns[g]["state"] == st]
            if len(top) == 1:
                per_town[top[0][0]][z] = top[0][1]
            else:
                loose.append(z)
        if not per_town and not with_land:
            # Post office boxes only: the post office stands in a ZIP whose land one town holds ("La Jolla").
            for z in sorted({pz for ez in entry["zips"] for pz in phys_zip.get((st, ez), ())}):
                top = [(g, sh) for g, sh in (zip_towns.get(z) or {}).items() if sh >= HALF and towns[g]["state"] == st]
                if len(top) == 1:
                    per_town[top[0][0]][z] = top[0][1]
        if not per_town:
            cands = sorted({g for z in entry["zips"] for g, s in (zip_towns.get(z) or {}).items()
                            if s >= SPAN_MIN and towns[g]["state"] == st})
            reason = ("no ZIP of the name has land (post office boxes or a unique ZIP)" if not with_land else
                      "no town holds half of the land of any of its ZIPs")
            unresolved.append({"state": st, "key": k, "name": name, "reason": reason, "candidates": cands,
                               "zips": sorted(entry["zips"]), "sources": ["usps locale"]})
            continue
        scope = "name" if len(per_town) == 1 else "zip"
        for g, zs in sorted(per_town.items()):
            if (st, k, g) in other:
                continue
            other[(st, k, g)] = {"geoid": g, "state": st, "key": k, "name": name,
                                 "card": f"{name} ({towns[g]['display']})", "kind": "postal", "scope": scope,
                                 "zips": dict(sorted(zs.items())), "places": {}, "doors": [],
                                 "sources": ["usps locale"]}

    pids = Counter(f"{p['geoid']}:{p['key'].replace(' ', '-')}" for p in other.values())
    dup = [p for p, n in pids.items() if n > 1]
    if dup:
        sys.exit(f"two other names share a place id: {dup[:5]}")

    # -- the name-rule table: version 1 rows only (the kept states read it)
    places_out = [p for p in prev["places"] if p["state"] in KEPT]

    counts: dict[str, Counter] = defaultdict(Counter)
    for t in towns.values():
        counts[t["state"]]["towns"] += 1
    for c in counties.values():
        counts[c["state"]]["counties"] += 1
    for p in other.values():
        counts[p["state"]]["other_names"] += 1
    for u in unresolved:
        counts[u["state"]]["unresolved"] += 1
    for z in zips_out:
        counts[z["state"]]["zips"] += 1

    rules = dict(prev["rules"])
    rules.pop("sample", None)
    rules.update(RULES)
    sources = [dict(s) for s in SOURCES] + [{"name": "previous", "file": PREVIOUS["file"],
                                             "sha256": PREVIOUS["sha256"],
                                             "url": "this repository, commit " + PREVIOUS["commit"]}]
    prev_sources = [s for s in prev["sources"] if s.get("name") not in {x["name"] for x in sources}
                    and not str(s.get("name", "")).startswith(("tiger_", "sample"))]
    doc = {
        "about": "Geography reference: every town of the 50 states and the District of Columbia under its Census "
                 "GEOID, with its county, its center, its other names and the names that could not be placed, and "
                 "every ZIP with its towns and counties by land share, from U.S. Census Bureau and USPS public "
                 "files. See \"rules\" and \"sources\".",
        "version": VERSION,
        "format": 2,  # gzip; a header line, then one line per table: {"table", "fields", "rows"}
        "rules": dict(sorted(rules.items())),
        "sources": sources + [{"name": "version 1 inputs", "files": prev_sources}],
        "counts": {s: dict(sorted(c.items())) for s, c in sorted(counts.items())},
        "odd": odd,
        "counties": table(COUNTY_FIELDS, sorted(counties.values(), key=lambda c: c["id"])),
        "towns": table(TOWN_FIELDS, sorted(towns.values(), key=lambda t: t["geoid"])),
        "other_names": table(OTHER_FIELDS, sorted(other.values(), key=lambda p: (p["state"], p["key"], p["geoid"]))),
        "unresolved": table(UNRESOLVED_FIELDS, sorted(unresolved, key=lambda u: (u["state"], u["key"]))),
        "zips": table(ZIP_FIELDS, sorted(zips_out, key=lambda z: z["zip"])),
        "places": table(PLACE_FIELDS, sorted(places_out, key=lambda p: (p["state"], p["key"]))),
    }
    return doc, odd


def table(fields: list[str], rows: list[dict]) -> dict:
    return {"fields": fields, "rows": [[r.get(f) for f in fields] for r in rows]}


TABLES = ("counties", "towns", "other_names", "zips", "unresolved", "places")


def encode(doc: dict) -> bytes:
    """The file's text: one JSON line for the header (everything but the tables), then one line per table, so a
    reader can parse one table at a time and skip the ones it does not need."""
    head = {k: v for k, v in doc.items() if k not in TABLES}
    head["tables"] = list(TABLES)
    lines = [json.dumps(head, ensure_ascii=False, separators=(",", ":"))]
    for name in TABLES:
        lines.append(json.dumps({"table": name, **doc[name]}, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + "\n").encode("utf-8")


def write(doc: dict, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    body = encode(doc)
    data = gzip.compress(body, compresslevel=9, mtime=0)
    path = out / f"geography-{VERSION}.json.gz"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    Path(str(path) + ".sha256").write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    print(f"{path.name}: {len(data):,} bytes (text {len(body):,}), sha256 {digest}, "
          f"text sha256 {hashlib.sha256(body).hexdigest()}")
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", required=True, type=Path, help="the folder holding the SOURCES files")
    ap.add_argument("--previous", type=Path, help="version 1 of the reference (default: from git history)")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    doc, _odd = build(args.src, args.previous)
    write(doc, args.out)
    tot = Counter()
    for st, c in doc["counts"].items():
        tot.update(c)
        print(st, json.dumps(c))
    print("total", json.dumps(dict(tot)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
