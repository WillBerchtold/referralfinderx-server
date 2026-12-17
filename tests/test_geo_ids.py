"""Typed location values on the wire (`app/geo_ids.py`).

    town:<geoid>          10-digit Census county subdivision id, or the 7-digit MD/DE place id the reference uses
    county:<fips5>        5 digits (CT: the planning region id)
    place:<geoid>:<key>   an other name of a town; <key> = the reference key with spaces as '-'
    area:<region id>      the clinic's own area, a positive integer

A value that starts with one of the four prefixes but is malformed raises ValueError (the router answers 400);
anything else is LEGACY text, answered by today's predicate for this release only.
"""
import pytest

from app import geo_ids
from app.geo_ids import parse_location_value


@pytest.mark.parametrize("value, expected", [
    ("town:2502507000", ("town", "2502507000")),
    ("town:2404125", ("town", "2404125")),            # MD/DE: the 7-digit place id
    ("county:25025", ("county", "25025")),
    ("county:09110", ("county", "09110")),            # CT planning region
    ("place:2502507000:jamaica-plain", ("place", "2502507000:jamaica-plain")),
    ("place:4400967460:wakefield", ("place", "4400967460:wakefield")),
    ("place:2404125:x1", ("place", "2404125:x1")),
    ("area:1", ("area", 1)),
    ("area:2147483647", ("area", 2147483647)),
])
def test_typed_values_parse(value, expected):
    assert parse_location_value(value) == expected


@pytest.mark.parametrize("value", [
    "Columbus", "Franklin", "Franklin County", "Jamaica Plain (Boston)", "South County", "", "  ",
    "Boston, MA", "townsend", "areaway", "placerville", "county line", "Town of Bristol", "St. Mary's",
    "2502507000",
])
def test_anything_else_is_legacy_text_unchanged(value):
    assert parse_location_value(value) == ("legacy", value)


@pytest.mark.parametrize("value", [
    "town:", "town:123", "town:12345678", "town:25025070001", "town:250250700a", "town: 2502507000",
    "town:2502507000 ", "TOWN:2502507000", "Town:2502507000",
    "county:", "county:2502", "county:250250", "county:2502a", "county:x",
    "place:", "place:2502507000", "place:2502507000:", "place:2502507000:Jamaica-Plain",
    "place:2502507000:jamaica plain", "place:2502507000:-jamaica", "place:2502507000:jamaica-",
    "place:2502507000:jamaica--plain", "place:123:jamaica", "place:2502507000:a:b", "place::jamaica",
    "place:2502507000:" + "a" * 81,
    "area:", "area:0", "area:-1", "area:01", "area:1.5", "area:x", "area:2147483648", "area: 1",
    " town:2502507000", "Area:3",
])
def test_a_known_prefix_that_is_malformed_raises(value):
    with pytest.raises(ValueError):
        parse_location_value(value)


def test_a_non_text_value_raises():
    with pytest.raises(ValueError):
        parse_location_value(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_location_value(12)  # type: ignore[arg-type]


def test_the_error_never_echoes_the_value():
    """The router turns the ValueError into a 400; the message names the kind, never the clinic's text."""
    with pytest.raises(ValueError) as caught:
        parse_location_value("place:2502507000:Secret Clinic Text")
    assert "Secret" not in str(caught.value)


def test_format_round_trips():
    assert geo_ids.format_town("2502507000") == "town:2502507000"
    assert geo_ids.format_county("25025") == "county:25025"
    assert geo_ids.format_place("2502507000:jamaica-plain") == "place:2502507000:jamaica-plain"
    assert geo_ids.format_area(7) == "area:7"
    for value in ("town:2502507000", "county:25025", "place:2502507000:jamaica-plain", "area:7"):
        kind, parsed = parse_location_value(value)
        assert geo_ids.format_value(kind, parsed) == value


def test_format_refuses_what_parse_would_refuse():
    for call, bad in ((geo_ids.format_town, "123"), (geo_ids.format_county, "2502"),
                      (geo_ids.format_place, "2502507000:Jamaica Plain"), (geo_ids.format_area, 0)):
        with pytest.raises(ValueError):
            call(bad)


def test_the_prefixes_are_the_four_kinds():
    assert geo_ids.KINDS == ("town", "county", "place", "area", "own")
