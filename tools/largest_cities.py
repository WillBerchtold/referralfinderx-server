"""Write tests/data/largest-cities.json: the 300 largest U.S. cities by their everyday name, for the town check.

    python3 tools/largest_cities.py --src DIR

DIR holds the Census Bureau's 2025 population estimates for incorporated places (sub-est2025.csv, the file
tools/build_geography.py names under "population"). The 300 incorporated places with the largest 2025 estimate
are taken, and each is written by the name people use: the Census name without its type word ("city", "town",
"(balance)", "metropolitan government" ...), or, for the few official forms below, the everyday name written
here by hand. Honolulu is added: the Census counts it as a place it does not incorporate (Urban Honolulu CDP), so
the estimates file does not hold it.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "data" / "largest-cities.json"
SOURCE = {"file": "sub-est2025.csv", "sha256": "e3508f5201465913476d4ddf91740f191f7977c9f2614a2a7e30b5fd22027934"}
COUNT = 300
TYPE_WORDS = (" unified government", " consolidated government", " metropolitan government", " metro government",
              " urban county", " city and borough", " municipality", " borough", " village", " city", " town",
              " CDP")
# The official Census forms among large cities, written by the name people use.
EVERYDAY = {
    "Nashville-Davidson": "Nashville", "Louisville/Jefferson County": "Louisville", "Lexington-Fayette": "Lexington",
    "Augusta-Richmond County": "Augusta", "Athens-Clarke County": "Athens", "Macon-Bibb County": "Macon",
    "San Buenaventura (Ventura)": "Ventura", "Boise City": "Boise", "Urban Honolulu": "Honolulu",
}
STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY",
    "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH",
    "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC", "North Dakota": "ND",
    "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI",
    "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT",
    "Virginia": "VA", "Washington": "WA", "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
}


def everyday(census: str) -> str:
    name = census.replace(" (balance)", "")
    for w in TYPE_WORDS:
        if name.endswith(w):
            name = name[: -len(w)]
            break
    return EVERYDAY.get(name, name)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", required=True, type=Path)
    args = ap.parse_args(argv)
    path = args.src / SOURCE["file"]
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if sha != SOURCE["sha256"]:
        raise SystemExit(f"{path.name}: sha256 {sha} is not {SOURCE['sha256']}")
    rows = []
    with path.open(encoding="latin-1", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["SUMLEV"] != "162" or r["STNAME"] not in STATES:
                continue
            rows.append((int(r["POPESTIMATE2025"]), r["STATE"] + r["PLACE"], r["NAME"], STATES[r["STNAME"]]))
    rows.sort(key=lambda x: (-x[0], x[1]))
    cities = [{"rank": i + 1, "state": st, "name": everyday(nm), "census_name": nm, "geoid": g, "population": p}
              for i, (p, g, nm, st) in enumerate(rows[:COUNT])]
    cities.append({"rank": None, "state": "HI", "name": "Honolulu", "census_name": "Urban Honolulu CDP",
                   "geoid": "1571550", "population": None})
    for c in cities:
        assert not re.search(r"[()/]|-.*County", c["name"]), c
    OUT.parent.mkdir(parents=True, exist_ok=True)
    doc = {"about": __doc__.split("\n\n")[0], "source": {"file": SOURCE["file"], "sha256": sha}, "cities": cities}
    OUT.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    print(f"{OUT.name}: {len(cities)} cities")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
