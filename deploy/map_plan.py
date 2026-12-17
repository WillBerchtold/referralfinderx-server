"""The map step's small jobs, for `./setup`. Standard library only; it runs inside the pinned Python image.

    python map_plan.py latest                 prints the newest Protomaps daily build, as YYYYMMDD
    python map_plan.py has BUILD              exit 0 when that build can still be downloaded, 1 when it is gone
    python map_plan.py regions RI,MA DIR      writes DIR/country.geojson and DIR/states.geojson

The builds come from Protomaps (https://docs.protomaps.com/basemaps/downloads): every build of the past week, and
the latest build of each version, kept on build.protomaps.com. The list of them is the one their builds page reads.
The boxes come from deploy/map/states.json (tools/map_states.py).
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

BUILDS = os.environ.get("RFX_MAP_BUILDS_URL", "https://build.protomaps.com")
BUILD_LIST = os.environ.get("RFX_MAP_BUILD_LIST", "https://build-metadata.protomaps.dev/builds.json")
STATES = Path(__file__).resolve().parent / "map" / "states.json"
AGENT = {"User-Agent": "ReferralFinderX-setup (map download)"}


def latest() -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(BUILD_LIST, headers=AGENT), timeout=30) as resp:
            builds = json.load(resp)
    except (OSError, ValueError) as exc:
        print(f"the list of map builds could not be read ({type(exc).__name__})", file=sys.stderr)
        return 1
    keys = sorted(b["key"][:8] for b in builds if isinstance(b, dict)
                  and re.fullmatch(r"\d{8}\.pmtiles", str(b.get("key", "")))
                  and str(b.get("version", "0")).split(".")[0].isdigit()
                  and int(str(b.get("version", "0")).split(".")[0]) >= 4)
    if not keys:
        print("the list of map builds has no build", file=sys.stderr)
        return 1
    print(keys[-1])
    return 0


def has(build: str) -> int:
    if not re.fullmatch(r"\d{8}", build):
        return 1
    req = urllib.request.Request(f"{BUILDS}/{build}.pmtiles", method="HEAD", headers=AGENT)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 0 if resp.status == 200 else 1
    except (OSError, urllib.error.HTTPError):
        return 1


def _feature(boxes: list[list[float]]) -> dict:
    polys = [[[[w, s], [e, s], [e, n], [w, n], [w, s]]] for (w, s, e, n) in boxes]
    return {"type": "Feature", "properties": {}, "geometry": {"type": "MultiPolygon", "coordinates": polys}}


def regions(codes: str, out: str) -> int:
    states = json.loads(STATES.read_text(encoding="utf-8"))["states"]
    wanted = [c.strip().upper() for c in codes.split(",") if c.strip()]
    unknown = [c for c in wanted if c not in states]
    if unknown or not wanted:
        print(f"not a state: {', '.join(unknown) or '(none given)'}", file=sys.stderr)
        return 1
    folder = Path(out)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "country.geojson").write_text(json.dumps(_feature([b for v in states.values() for b in v])))
    (folder / "states.geojson").write_text(json.dumps(_feature([b for c in wanted for b in states[c]])))
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["latest"] and len(argv) == 1:
        return latest()
    if argv[:1] == ["has"] and len(argv) == 2:
        return has(argv[1])
    if argv[:1] == ["regions"] and len(argv) == 3:
        return regions(argv[1], argv[2])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
