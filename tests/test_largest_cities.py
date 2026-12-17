"""The 300 largest U.S. cities, typed by the name people use, are standard towns shown by that name.

tests/data/largest-cities.json is written by tools/largest_cities.py from the Census Bureau's 2025 population
estimates (the 300 largest incorporated places, plus Honolulu, which the Census counts as a place it does not
incorporate). Outside the twelve states whose towns are county subdivisions, the answer is the Census place itself
(same GEOID); in those twelve, it is the town of that name in the state.
"""
import json
import re
from pathlib import Path

import pytest

from app import standard_names as sn

DATA = json.loads((Path(__file__).parent / "data" / "largest-cities.json").read_text(encoding="utf-8"))
CITIES = DATA["cities"]
# New York City is five towns (its boroughs, each its own county). "New York" is the post office name of
# Manhattan, so the typed name settles on Manhattan and is shown as the post office name with its town.
SHOWN = {("NY", "New York"): "New York (Manhattan)"}


def test_the_list_holds_the_300_largest_and_honolulu():
    ranked = [c for c in CITIES if c["rank"]]
    assert len(ranked) == 300 and [c["rank"] for c in ranked] == list(range(1, 301))
    assert {(c["state"], c["name"]) for c in CITIES} >= {
        ("TN", "Nashville"), ("KY", "Louisville"), ("KY", "Lexington"), ("GA", "Augusta"), ("GA", "Athens"),
        ("GA", "Macon"), ("CA", "Ventura"), ("ID", "Boise"), ("HI", "Honolulu"), ("DC", "Washington")}


@pytest.mark.parametrize("city", CITIES, ids=lambda c: f"{c['state']}-{c['name']}")
def test_each_city_is_standard_by_its_everyday_name(city):
    a = sn.answer(city["name"], "town", city["state"])
    assert a.outcome == sn.STANDARD, (a.outcome, [s["name"] for s in a.suggestions], a.reason)
    want = SHOWN.get((city["state"], city["name"]), city["name"])
    assert a.standard["name"] == want
    assert not re.search(r"\(balance\)|-.* County|/| City$", a.standard["name"]) or city["name"].endswith(" City")
    if len(a.standard["geoid"]) == 7:
        assert a.standard["geoid"] == city["geoid"]
    else:
        assert a.standard["geoid"][:2] == city["geoid"][:2]


def test_official_names_stay_underneath():
    a = sn.answer("Nashville", "town", "TN")
    assert a.standard["name"] == "Nashville" and a.standard["geoid"] == "4752006"
    assert a.standard["official_name"] == "Nashville-Davidson"
    a = sn.answer("Honolulu", "town", "HI")
    assert a.standard["name"] == "Honolulu" and a.standard["official_name"] == "Urban Honolulu"
