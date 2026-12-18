"""Write tests/data/typed-towns.json: for every state and DC, 20 town names typed the ways people type them, each
with the answer the Census Gazetteer gives, independently of the app's matching.

    python3 tools/typed_town_cases.py --src DIR

DIR holds 2025_Gaz_place_national.zip, 2025_Gaz_cousubs_national.zip, sub-est2025.csv and
tab20_zcta520_place20_natl.txt / tab20_zcta520_cousub20_natl.txt (the files tools/build_geography.py names; their
checksums are checked there). The answer for a typed name:

* one Gazetteer town of that name in the state (a place outside New England, NY, NJ, PA and DC; an active county
  subdivision inside them): that town's GEOID;
* two or more, exactly one of them a city (the rest towns, townships, villages or CDPs): that city's GEOID ("Rochester",
  NY is the city, not the town of Rochester);
* two or more otherwise: "unsettled", and a second case gives the ZIP whose land the town holds most of while every other
  town of the name holds less than 1% (and it at least 1%): that town's GEOID.

Towns are picked by 2025 population, largest, middle and smallest, and by a fixed seed; each name is typed one of
ten ways (as written, upper case, lower case, with ", ST", the Census name with its kind, "City of", Saint/St.,
Mount/Mt. and Fort/Ft. swapped, accents dropped, extra spaces, hyphens as spaces).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import random
import unicodedata
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "data" / "typed-towns.json"
SUBDIVISION_STATES = {"CT", "DC", "MA", "ME", "NH", "NJ", "NY", "PA", "RI", "VT"}
PLACE_FUNCSTAT = {"A", "B", "S", "F"}
SUFFIXES = ("unified government", "consolidated government", "metropolitan government", "metro government",
            "urban county", "city and borough", "charter township", "municipality", "corporation", "township",
            "borough", "village", "city", "town", "CDP", "plantation")
PER_STATE = 20


def _rows(path: Path):
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf:
            text = zf.read(next(n for n in zf.namelist() if n.endswith(".txt"))).decode("utf-8-sig")
    else:
        text = path.read_text(encoding="utf-8-sig")
    first = text.split("\n", 1)[0]
    reader = csv.reader(io.StringIO(text), delimiter="|" if "|" in first else "\t")
    head = [h.strip() for h in next(reader)]
    for cells in reader:
        yield {h: (cells[i].strip() if i < len(cells) else "") for i, h in enumerate(head)}


def base_name(census: str) -> tuple[str, str]:
    name = census[: -len(" (balance)")] if census.endswith(" (balance)") else census
    for s in SUFFIXES:
        if name.endswith(" " + s):
            return name[: -len(s) - 1], s
    return name, ""


def typed(name: str, census: str, kind: str, state: str, way: int) -> str:
    swaps = (("Saint ", "St. "), ("St. ", "Saint "), ("Mount ", "Mt. "), ("Mt. ", "Mount "), ("Fort ", "Ft. "),
             ("Ft. ", "Fort "))
    if way == 1:
        return name.upper()
    if way == 2:
        return name.lower()
    if way == 3:
        return f"{name}, {state}"
    if way == 4:
        return census
    if way == 5:
        return f"City of {name}" if kind == "city" else f"Town of {name}" if kind == "town" else f"{name} {state}"
    if way == 6:
        for a, b in swaps:
            if a in name:
                return name.replace(a, b, 1)
        return name.replace(".", "").replace("'", "")
    if way == 7:
        return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    if way == 8:
        return "  " + name.replace(" ", "  ") + " "
    if way == 9:
        return name.replace("-", " ")
    return name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    src = args.src

    pop = {}
    with (src / "sub-est2025.csv").open(encoding="latin-1", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["SUMLEV"] == "162":
                pop[r["STATE"] + r["PLACE"]] = int(r["POPESTIMATE2025"] or 0)
            elif r["SUMLEV"] == "061":
                pop[r["STATE"] + r["COUNTY"] + r["COUSUB"]] = int(r["POPESTIMATE2025"] or 0)

    towns = defaultdict(list)  # state -> [(geoid, name, census name, kind)]
    for r in _rows(src / "2025_Gaz_place_national.zip"):
        st = r["USPS"]
        if st == "PR" or st in SUBDIVISION_STATES or r["FUNCSTAT"] not in PLACE_FUNCSTAT:
            continue
        name, kind = base_name(r["NAME"])
        towns[st].append((r["GEOID"], name, r["NAME"], kind))
    for r in _rows(src / "2025_Gaz_cousubs_national.zip"):
        st = r["USPS"]
        if st not in SUBDIVISION_STATES or r["FUNCSTAT"] not in {"A", "B", "C", "F", "N"} and st != "DC":
            continue
        name, kind = base_name(r["NAME"])
        if kind in ("", "CDP") and st != "DC":
            continue
        towns[st].append((r["GEOID"], name, r["NAME"], kind))

    land = defaultdict(dict)  # geoid -> {zip: share of the zip's land}
    for f, col in (("tab20_zcta520_place20_natl.txt", "GEOID_PLACE_20"),
                   ("tab20_zcta520_cousub20_natl.txt", "GEOID_COUSUB_20")):
        for r in _rows(src / f):
            z, g = r["GEOID_ZCTA5_20"], r[col]
            total = int(r["AREALAND_ZCTA5_20"] or 0)
            if z and g and total:
                land[g][z] = land[g].get(z, 0) + int(r["AREALAND_PART"] or 0) / total

    cases = []
    for st in sorted(towns):
        rows = towns[st]
        by_name = defaultdict(list)
        kind_of = {}
        for g, name, _census, kind in rows:
            by_name[name.casefold()].append(g)
            kind_of[g] = kind
        ranked = sorted(rows, key=lambda t: (-pop.get(t[0], 0), t[0]))
        rnd = random.Random(f"typed-towns-{st}")
        picks = ranked[:6]
        middle = ranked[6:len(ranked) // 2]
        tail = ranked[len(ranked) // 2:]
        picks += rnd.sample(middle, min(7, len(middle))) + rnd.sample(tail, min(7, len(tail)))
        # a name two towns carry, when the state has one
        dupes = sorted(n for n, gs in by_name.items() if len(gs) > 1)
        if dupes:
            n = rnd.choice(dupes)
            picks[-1] = next(t for t in rows if t[1].casefold() == n)
        seen, picked = set(), []
        for t in picks + ranked:    # the ranked list tops up a short pick
            if t[0] not in seen and len(picked) < PER_STATE:
                seen.add(t[0])
                picked.append(t)
        for i, (g, name, census, kind) in enumerate(picked[:PER_STATE]):
            same = by_name[name.casefold()]
            text = typed(name, census, kind, st, i % 10)
            cities = [o for o in same if kind_of[o] == "city"]
            if len(same) > 1 and len(cities) == 1 and not (kind and text.casefold().endswith(" " + kind.casefold())
                                                           and g != cities[0]):
                cases.append({"state": st, "typed": text, "zip": None, "expect": cities[0], "gazetteer": census,
                              "namesakes": sorted(same)})
            elif len(same) == 1:
                cases.append({"state": st, "typed": text, "zip": None, "expect": g, "gazetteer": census})
                continue
            else:
                cases.append({"state": st, "typed": text, "zip": None, "expect": "unsettled", "gazetteer": census,
                              "namesakes": sorted(same)})
            others = [o for o in same if o != g]
            good = [z for z, s in sorted(land.get(g, {}).items(), key=lambda x: (-x[1], x[0]))
                    if s >= 0.01 and all(land.get(o, {}).get(z, 0) < 0.01 for o in others)]
            if good:
                cases.append({"state": st, "typed": name, "zip": good[0], "expect": g, "gazetteer": census})
    args.out.parent.mkdir(parents=True, exist_ok=True)
    body = {"about": "Typed town names and the answer the Census Gazetteer gives (tools/typed_town_cases.py).",
            "cases": cases}
    args.out.write_text(json.dumps(body, indent=0, ensure_ascii=False) + "\n", encoding="utf-8")
    print(len(cases), "cases,", Counter(c["state"] for c in cases).most_common(3))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
