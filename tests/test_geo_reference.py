"""The vendored geography reference (`app/data/geo/geography-census-2020.1.json` + `.sha256`) and its
reader `app/geo_reference.py`: loaded once, sha256 verified against the side file and the pin, natural-key lookups
only (name resolution of printed text is not done here).
"""
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app import geo_reference
from app.geo_reference import ChecksumMismatch

PIN = "60cee62a55d83182f4b2e52a1517dd7f770ba27795d095ff3dfc046d05424d5e"
ROOT = Path(__file__).resolve().parent.parent
VENDORED = ROOT / "app" / "data" / "geo" / "geography-census-2020.1.json"


def test_the_vendored_file_is_the_pinned_reference():
    assert geo_reference.PINNED_VERSION == "census-2020.1"
    assert geo_reference.PINNED_SHA256 == PIN
    assert geo_reference.REFERENCE_FILE == VENDORED
    assert hashlib.sha256(VENDORED.read_bytes()).hexdigest() == PIN
    side = Path(str(VENDORED) + ".sha256").read_text(encoding="utf-8").split()
    assert side[0] == PIN


def test_the_reference_loads_once_with_its_counts():
    ref = geo_reference.reference()
    assert ref is geo_reference.reference(), "loaded once (cached)"
    assert ref.version == "census-2020.1" and ref.sha256 == PIN
    assert (len(ref.counties), len(ref.towns), len(ref.places)) == (266, 6327, 11494)


def test_lookups_by_natural_key():
    boston = geo_reference.town("2502507000")
    assert boston["name"] == "Boston" and boston["state"] == "MA" and boston["county_id"] == "25025"
    assert set(boston) >= {"geoid", "state", "name", "display", "label", "kind", "county_id"}
    assert geo_reference.county("25025")["name"] == "Suffolk County"
    assert geo_reference.county("09110")["state"] == "CT"
    assert geo_reference.town("0000000000") is None and geo_reference.county("99999") is None
    assert geo_reference.place("nope") is None


def test_a_place_id_is_geoid_colon_key_with_dashes():
    assert geo_reference.place_id("2502507000", "jamaica plain") == "2502507000:jamaica-plain"
    jp = geo_reference.place("2502507000:jamaica-plain")
    assert jp["card"] == "Jamaica Plain (Boston)" and jp["geoid"] == "2502507000" and jp["scope"] == "name"
    assert jp["id"] == "2502507000:jamaica-plain" and jp["key"] == "jamaica plain"
    # RI Wakefield: two rows on one key, told apart by the parent town.
    sk = geo_reference.place("4400967460:wakefield")
    nar = geo_reference.place("4400948340:wakefield")
    assert sk["card"] == "Wakefield (South Kingstown)" and sk["scope"] == "name"
    assert nar["card"] == "Wakefield (Narragansett)" and nar["scope"] == "zip"


def test_every_place_id_is_unique_and_every_link_resolves():
    ref = geo_reference.reference()
    for p in ref.places.values():
        assert p["id"] == geo_reference.place_id(p["geoid"], p["key"])
        assert p["geoid"] in ref.towns
    for t in ref.towns.values():
        assert t["county_id"] in ref.counties


PLACE_STATES = ("MD", "DE", "AZ", "CA", "CO", "MN", "NC", "NE", "NM", "OH", "OR", "TX", "VA", "WI")


def test_place_states_carry_the_seven_digit_place_id():
    """MD, DE and the sample's states key towns by Census place; the other states by county subdivision."""
    ref = geo_reference.reference()
    lengths = {(t["state"] in PLACE_STATES, len(t["geoid"])) for t in ref.towns.values()}
    assert lengths == {(True, 7), (False, 10)}
    for t in ref.towns.values():
        assert t["county_id"][:2] == t["geoid"][:2]


def _copy(tmp_path, body: bytes | None = None, side: str | None = None) -> Path:
    target = tmp_path / VENDORED.name
    if body is None:
        shutil.copyfile(VENDORED, target)
    else:
        target.write_bytes(body)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    Path(str(target) + ".sha256").write_text((side if side is not None else digest) + "  " + target.name + "\n")
    return target


def test_a_file_that_is_not_its_side_file_is_refused(tmp_path):
    target = _copy(tmp_path, side="0" * 64)
    with pytest.raises(ChecksumMismatch):
        geo_reference.load(target)


def test_a_rebuilt_file_with_a_matching_side_file_is_still_refused(tmp_path):
    """The pin: a different file under the pinned version cannot stand in without a code change."""
    doc = json.loads(VENDORED.read_bytes())
    doc["towns"][0]["label"] = "Changed"
    target = _copy(tmp_path, body=json.dumps(doc).encode())
    with pytest.raises(ChecksumMismatch):
        geo_reference.load(target)


def test_a_missing_side_file_is_refused(tmp_path):
    target = tmp_path / VENDORED.name
    shutil.copyfile(VENDORED, target)
    with pytest.raises(ChecksumMismatch):
        geo_reference.load(target)


def test_the_good_copy_loads(tmp_path):
    ref = geo_reference.load(_copy(tmp_path))
    assert ref.sha256 == PIN and len(ref.towns) == 6327


def test_rows_for_the_database_are_the_natural_keys_only():
    """What a loader of the reference loads: the reference's columns, nothing else (no zips, doors, sources)."""
    ref = geo_reference.reference()
    county_rows, town_rows, place_rows = ref.county_rows(), ref.town_rows(), ref.place_rows()
    assert set(county_rows[0]) == {"id", "state", "name"}
    assert set(town_rows[0]) == {"geoid", "state", "name", "display", "label", "kind", "county_id"}
    assert set(place_rows[0]) == {"id", "state", "key", "name", "card", "kind", "scope", "geoid"}
    assert (len(county_rows), len(town_rows), len(place_rows)) == (266, 6327, 11494)
    assert county_rows == sorted(county_rows, key=lambda r: r["id"])
