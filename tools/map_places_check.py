"""Check the address lookup against the real U.S. Census Bureau geocoder, gently: ONE file of public buildings (a
state capitol, or a city hall, in each of the 50 states and DC), from `tests/data/map_places/capitols.csv`.

    python tools/map_places_check.py --send --save tests/data/map_places/capitols-answer.csv
    python tools/map_places_check.py --answer tests/data/map_places/capitols-answer.csv   # no network

Each building's known point is its Wikidata coordinate (the item id is in the file's last column). A building
passes when the answer places it in the right state within 500 m of its known point, or leaves it unplaced (it is
then listed as unmatched). Any point in the wrong state or farther than 500 m fails the check. The file goes
through the same code the server uses (`app/map_places.py`: the file, the answer's reading and the believability
rule), so only a row number, street, town, state and ZIP are sent. Without `--send` nothing leaves the machine.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import map_places  # noqa: E402

BUILDINGS = ROOT / "tests" / "data" / "map_places" / "capitols.csv"
NEAR_METERS = 500.0


def metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def buildings() -> list[dict]:
    with BUILDINGS.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def rows_of(items: list[dict]) -> list[tuple[int, str, map_places.Address]]:
    out = []
    for i, b in enumerate(items):
        a = map_places.Address(street=b["street"], town=b["town"], state=b["state"], zip=b["zip"])
        out.append((i, a.key(), a))
    return out


def check(items: list[dict], answers: dict[int, map_places.Answer]) -> tuple[list[str], int]:
    lines, failures = [], 0
    for n, b in enumerate(items, start=1):
        a = map_places.Address(street=b["street"], town=b["town"], state=b["state"], zip=b["zip"])
        answer = answers.get(n)
        if answer is None:
            lines.append(f"{b['state']}  no answer line        {b['building']}")
            failures += 1
            continue
        status, reason = map_places.judge(a, answer)
        if status != "placed":
            lines.append(f"{b['state']}  unmatched ({reason:9}) {b['building']}")
            continue
        d = metres(float(b["lat"]), float(b["lon"]), answer.lat, answer.lon)
        state_ok = answer.matched.split(",")[-2].strip().upper() == b["state"]
        ok = state_ok and d <= NEAR_METERS
        failures += 0 if ok else 1
        lines.append(f"{b['state']}  {'ok  ' if ok else 'FAIL'} {d:7.0f} m          {b['building']}")
    return lines, failures


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--send", action="store_true", help="send the one file to the real geocoder")
    ap.add_argument("--save", help="with --send: write the geocoder's answer, as it came, to this file")
    ap.add_argument("--answer", help="read a saved answer instead of sending")
    args = ap.parse_args(argv)
    items = buildings()
    if args.send:
        raw = {}

        def transport(url, data, file_bytes, headers, timeout):
            status, hdrs, text = map_places._httpx_transport(url, data, file_bytes, headers, timeout)
            raw.update(status=status, headers=hdrs, text=text)
            return status, hdrs, text

        answers = map_places.send(rows_of(items), transport)
        print(f"HTTP {raw['status']}, {raw['headers'].get('content-type', '')}, {len(answers)} answer lines")
        if args.save:
            Path(args.save).write_text(raw["text"], encoding="utf-8")
    elif args.answer:
        answers = map_places.parse_answer(Path(args.answer).read_text(encoding="utf-8"))
    else:
        ap.error("give --send or --answer")
    lines, failures = check(items, answers)
    print("\n".join(lines))
    placed = sum(1 for line in lines if " ok " in line or "FAIL" in line)
    print(f"{placed} placed, {len(items) - placed} unmatched, {failures} wrong")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
