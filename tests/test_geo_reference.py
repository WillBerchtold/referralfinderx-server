"""The vendored geography reference (`app/data/geo/geography-census-2025.1.json.gz` + `.sha256`) and its
reader `app/geo_reference.py`: loaded once, sha256 verified against the side file and the pin, natural-key lookups
only (typed names are matched in app/geo_names.py, tests/test_geo_names.py).
"""
import gzip
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app import geo_reference
from app.geo_reference import ChecksumMismatch

PIN = geo_reference.PINNED_SHA256
ROOT = Path(__file__).resolve().parent.parent
VENDORED = ROOT / "app" / "data" / "geo" / "geography-census-2025.1.json.gz"
COUNTS = (3144, 32919, 13076)   # counties, towns, other names
# The twelve states version 1 covered in full keep every row: sha256 of their rows (sorted JSON), as version 1 had them.
KEPT = {"CT", "DC", "DE", "MA", "MD", "ME", "NH", "NJ", "NY", "PA", "RI", "VT"}
KEPT_DIGESTS = {
    "towns": "7e8b8b981aef01225ae550ab762aae7ec8c94f43365d71e8c860b20ce39c07a5",
    "places": "9cb53bbd346e67bd2594daa5180112307f5d9d25f10d1f8a39a324b22a9f9b37",
    "counties": "00d264b2c265a005860450fc401a4b675b599b20bce5cf9c904207ebb8f5f1d8",
}
STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
          "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
          "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"}


def test_the_vendored_file_is_the_pinned_reference():
    assert geo_reference.PINNED_VERSION == "census-2025.1"
    assert len(PIN) == 64
    assert geo_reference.REFERENCE_FILE == VENDORED
    assert hashlib.sha256(VENDORED.read_bytes()).hexdigest() == PIN
    side = Path(str(VENDORED) + ".sha256").read_text(encoding="utf-8").split()
    assert side[0] == PIN


def test_the_reference_loads_once_with_its_counts():
    ref = geo_reference.reference()
    assert ref is geo_reference.reference(), "loaded once (cached)"
    assert ref.version == "census-2025.1" and ref.sha256 == PIN
    assert (len(ref.counties), len(ref.towns), len(ref.places)) == COUNTS
    assert {t["state"] for t in ref.towns.values()} == STATES, "the 50 states and DC; no Puerto Rico"


def _digest(rows) -> str:
    rows = sorted(rows, key=lambda r: json.dumps(r, sort_keys=True))
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def test_the_twelve_states_of_version_1_keep_every_row():
    ref = geo_reference.reference()
    assert _digest(t for t in ref.towns.values() if t["state"] in KEPT) == KEPT_DIGESTS["towns"]
    assert _digest(p for p in ref.places.values() if p["state"] in KEPT) == KEPT_DIGESTS["places"]
    assert _digest(c for c in ref.counties.values() if c["state"] in KEPT) == KEPT_DIGESTS["counties"]


def test_every_town_has_a_center():
    ref = geo_reference.reference()
    assert set(ref.centers) == set(ref.towns)
    for lat, lon in ref.centers.values():
        assert 17 < lat < 72 and (-180 < lon < -64 or 172 < lon < 180)   # the Aleutians cross 180
    lat, lon = ref.centers["2965000"]          # St. Louis, MO
    assert abs(lat - 38.64) < 0.1 and abs(lon + 90.24) < 0.1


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


SUBDIVISION_STATES = KEPT - {"MD", "DE"}
TOWNSHIP_STATES = {"MI", "MN", "WI", "IL", "IN", "OH", "ND", "SD", "NE", "KS", "MO"}


def test_towns_carry_a_place_id_or_a_subdivision_id():
    """New England, NY, NJ, PA and DC key towns by county subdivision (10 digits); every other state by Census place
    (7 digits), plus, in the township states, the townships people write as their town."""
    ref = geo_reference.reference()
    for t in ref.towns.values():
        assert t["county_id"][:2] == t["geoid"][:2]
        if t["state"] in SUBDIVISION_STATES:
            assert len(t["geoid"]) == 10, t
        elif len(t["geoid"]) == 10:
            assert t["state"] in TOWNSHIP_STATES and t["kind"] in ("township", "charter township", "town"), t
        else:
            assert len(t["geoid"]) == 7, t


def test_a_township_kept_as_a_town_is_labeled_apart():
    canton = geo_reference.town("2616313120")
    assert canton["name"] == "Canton" and canton["display"] == "Canton Township" and canton["state"] == "MI"
    ref = geo_reference.reference()
    for t in ref.towns.values():
        if len(t["geoid"]) == 10 and t["state"] in TOWNSHIP_STATES:
            assert t["display"] in (f"{t['name']} Township", f"Town of {t['name']}")


def test_labels_are_unique_within_a_state():
    ref = geo_reference.reference()
    seen = set()
    for t in ref.towns.values():
        assert (t["state"], t["label"]) not in seen, t
        seen.add((t["state"], t["label"]))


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
    lines = gzip.decompress(VENDORED.read_bytes()).split(b"\n")
    i = next(i for i, line in enumerate(lines) if line.startswith(b'{"table":"towns"'))
    towns = json.loads(lines[i])
    towns["rows"][0][7] = "Changed"
    lines[i] = json.dumps(towns).encode()
    target = _copy(tmp_path, body=gzip.compress(b"\n".join(lines), mtime=0))
    with pytest.raises(ChecksumMismatch):
        geo_reference.load(target)


def test_a_missing_side_file_is_refused(tmp_path):
    target = tmp_path / VENDORED.name
    shutil.copyfile(VENDORED, target)
    with pytest.raises(ChecksumMismatch):
        geo_reference.load(target)


def test_the_good_copy_loads(tmp_path):
    ref = geo_reference.load(_copy(tmp_path))
    assert ref.sha256 == PIN and len(ref.towns) == COUNTS[1]


def test_rows_for_the_database_are_the_natural_keys_only():
    """What a loader of the reference loads: the reference's columns, nothing else (no zips, doors, sources)."""
    ref = geo_reference.reference()
    county_rows, town_rows, place_rows = ref.county_rows(), ref.town_rows(), ref.place_rows()
    assert set(county_rows[0]) == {"id", "state", "name"}
    assert set(town_rows[0]) == {"geoid", "state", "name", "display", "label", "kind", "county_id"}
    assert set(place_rows[0]) == {"id", "state", "key", "name", "card", "kind", "scope", "geoid"}
    assert (len(county_rows), len(town_rows), len(place_rows)) == COUNTS
    assert county_rows == sorted(county_rows, key=lambda r: r["id"])
