#!/usr/bin/env python3
"""Write deploy/map/states.json: the boxes the setup cuts street-level map tiles for, one or two per state.

    python tools/map_states.py            # writes deploy/map/states.json
    python tools/map_states.py --check    # exit 1 if the file is not what this would write

Each state's box is the smallest box that holds the center of every one of its towns in the shipped geography
reference (app/data/geo, U.S. Census Bureau places and county subdivisions), widened by MARGIN degrees on every side,
so a town on the state line keeps its streets around it. A box is a box: it also takes in some of the neighboring
states and water, which the setup counts in the sizes it shows. Alaska's towns west of the 180th meridian (the
western Aleutians) get a second box, so no box crosses it.

Standard library only.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GEO = sorted((ROOT / "app" / "data" / "geo").glob("geography-*.json.gz"))[-1]
OUT = ROOT / "deploy" / "map" / "states.json"
MARGIN = 0.2  # degrees, about 22 km north to south


def boxes() -> dict:
    points: dict[str, list[tuple[float, float]]] = {}
    with gzip.open(GEO, "rt", encoding="utf-8") as fh:
        for line in fh:
            table = json.loads(line)
            if table.get("table") != "towns":
                continue
            f = table["fields"]
            i_state, i_lat, i_lon = f.index("state"), f.index("lat"), f.index("lon")
            for row in table["rows"]:
                if row[i_lat] is None or row[i_lon] is None:
                    continue
                points.setdefault(row[i_state], []).append((float(row[i_lon]), float(row[i_lat])))
    states = {}
    for state in sorted(points):
        groups = [[p for p in points[state] if p[0] <= 0], [p for p in points[state] if p[0] > 0]]
        out = []
        for g in groups:
            if not g:
                continue
            w = max(-180.0, min(p[0] for p in g) - MARGIN)
            e = min(180.0, max(p[0] for p in g) + MARGIN)
            s = max(-85.0, min(p[1] for p in g) - MARGIN)
            n = min(85.0, max(p[1] for p in g) + MARGIN)
            out.append([round(w, 3), round(s, 3), round(e, 3), round(n, 3)])
        states[state] = out
    return {
        "_note": ("Boxes [west, south, east, north] the setup cuts street-level map tiles for. Written by "
                  "tools/map_states.py from " + GEO.name + ": every town's center, widened by "
                  f"{MARGIN} degrees. U.S. Census Bureau data, public domain."),
        "states": states,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="only check that the file is current")
    args = ap.parse_args()
    text = json.dumps(boxes(), indent=1) + "\n"
    if args.check:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT.relative_to(ROOT)} is not current: run python tools/map_states.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(json.loads(text)['states'])} states)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
