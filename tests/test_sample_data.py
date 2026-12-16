"""The invented sample directory in `sample-data/`: its records agree with its places table, and every value that
could reach a real office, person or host is one of the reserved, invented kinds.

`offices.json` holds 528 offices: the web app's 480 generated ones (twelve cities) and its 48 hand-written story
records (refs `story-<id>`, in Wisconsin and Oregon). `places.json` holds each one's street, ZIP and map point;
`town-centers.json` holds where the map measures each town from. `small/` is an eight-office cut of the same file.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.sources import FileSource
from app.town_centers import STATE_BY_FIPS

SAMPLE = Path(__file__).resolve().parent.parent / "sample-data"
PHONE = re.compile(r"^\(\d{3}\) 555-01\d\d$")
NPI = re.compile(r"^9\d{9}$")
EMAIL_DOMAINS = {"example.org", "example.com"}
# Towns with no Census place of their own, so the map has no center for them: a neighborhood of Eugene, OR and a
# community inside Salem Lakes, WI. The map then measures from the middle of the results.
NO_TOWN_CENTER = {("Whiteaker", "OR"), ("Trevor", "WI")}


def _load(name: str):
    return json.loads((SAMPLE / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def offices() -> list[dict]:
    return _load("offices.json")["offices"]


@pytest.fixture(scope="module")
def places() -> dict:
    return {row["ref"]: row for row in _load("places.json")}


def test_528_offices_with_unique_refs_equal_to_the_places_table(offices, places):
    refs = [o["ref"] for o in offices]
    assert len(refs) == 528 == len(set(refs))
    assert set(refs) == set(places)
    assert sum(r.startswith("story-") for r in refs) == 48


def test_the_file_source_reads_every_office():
    assert len(FileSource(SAMPLE).load().fetch_offices()) == 528


def test_street_zip_and_point_are_the_places_row(offices, places):
    for o in offices:
        row = places[o["ref"]]
        # The record's street may add a unit ("..., Suite 400") after the table's house number and street.
        assert o["street"] == row["street"] or o["street"].startswith(row["street"] + ", "), o["ref"]
        assert (o["zip"], o["lat"], o["lon"]) == (row["zip"], row["lat"], row["lon"]), o["ref"]


def test_phones_and_faxes_are_in_the_fictional_range(offices):
    for o in offices:
        assert PHONE.match(o["phone"]), o["ref"]
        assert PHONE.match(o["fax"]), o["ref"]


def test_every_npi_is_ten_digits_starting_with_9(offices):
    npis = [c["npi"] for o in offices for c in o.get("clinicians") or []]
    assert npis
    assert all(NPI.match(n) for n in npis)


def test_no_two_offices_share_an_address(offices, places):
    seen = {}
    for o in offices:
        row = places[o["ref"]]
        key = (row["street"].casefold(), row["zip"])
        assert key not in seen, (o["ref"], seen.get(key))
        seen[key] = o["ref"]


def test_websites_and_emails_use_reserved_names(offices):
    for o in offices:
        if o.get("website"):
            host = urlsplit(o["website"]).hostname or ""
            assert host.endswith(".example"), o["ref"]
        if o.get("email"):
            assert o["email"].rsplit("@", 1)[1] in EMAIL_DOMAINS, o["ref"]


def test_every_town_has_a_center_or_is_listed_as_having_none(offices):
    centers = _load("town-centers.json")["towns"]

    def center(town: str, state: str):
        found = centers.get(f"{town}, {state}")
        if found is None:
            found = centers.get(town)
            if found is not None and STATE_BY_FIPS.get(found["geoid"][:2]) != state:
                found = None
        return found

    missing = {(o["town"], o["state"]) for o in offices if center(o["town"], o["state"]) is None}
    assert missing == NO_TOWN_CENTER


def test_insurance_answers_name_the_files_insurers(offices):
    insurers = [i["name"] for i in _load("offices.json")["insurers"]]
    for o in offices:
        assert list(o["insurance"]) == insurers, o["ref"]
        assert set(o["insurance"].values()) <= {"accepted", "declined", "unknown"}


def test_the_small_cut_is_eight_offices_of_the_full_file(offices):
    full = {o["ref"]: o for o in offices}
    small = _load("small/offices.json")["offices"]
    assert len(small) == 8
    for o in small:
        assert o["ref"] in full
        assert o == {k: v for k, v in full[o["ref"]].items() if k != "clinicians"}
