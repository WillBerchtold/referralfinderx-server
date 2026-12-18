"""Typed location values on the wire.

A location filter value is one of:

    town:<geoid>          the Census county subdivision id (10 digits), or the 7-digit MD/DE place id, exactly as the
                          engine reference (app/data/geo/) gives it
    county:<fips5>        5 digits (CT: the planning region id)
    place:<geoid>:<key>   an other name of that town; <key> is the reference key with spaces as '-'
    area:<region id>      the clinic's own area (regions.id), a positive integer
    own:<town row id>     a town the clinic keeps as typed, with no Census town (towns.id, geoid NULL), a positive
                          integer; read only inside the clinic that owns the row

`parse_location_value` answers (kind, value): the id as text for town, county and place (a place's value is the
whole place id '<geoid>:<key>', geo_places.id), an int for area and own, and ('legacy', text) for anything that does
not start with one of the five prefixes -- old option text answered by today's predicate for this release only. A value that
starts with a known prefix (any case, any leading space) but is not the exact lower-case form raises ValueError, which
the router turns into a 400. The message names the kind only, never the value (clinic text stays out of logs).
"""
from __future__ import annotations

import re
from collections.abc import Callable

KINDS = ("town", "county", "place", "area", "own")

_GEOID = r"(?:\d{10}|\d{7})"
_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
MAX_SLUG = 80
MAX_AREA_ID = 2**31 - 1  # regions.id is an integer

_TOWN = re.compile(rf"{_GEOID}")
_COUNTY = re.compile(r"\d{5}")
_PLACE = re.compile(rf"{_GEOID}:{_SLUG}")
_AREA = re.compile(r"[1-9]\d{0,9}")
_PREFIX = re.compile(r"\s*(town|county|place|area|own):", re.IGNORECASE)


def _bad(kind: str) -> ValueError:
    return ValueError(f"not a valid {kind} id")


def _check_place(value: str) -> str:
    if not _PLACE.fullmatch(value) or len(value.split(":", 1)[1]) > MAX_SLUG:
        raise _bad("place")
    return value


def _check_area(value) -> int:
    text = str(value)
    if not _AREA.fullmatch(text) or int(text) > MAX_AREA_ID:
        raise _bad("area")
    return int(text)


def _check_own(value) -> int:
    text = str(value)
    if not _AREA.fullmatch(text) or int(text) > MAX_AREA_ID:
        raise _bad("own town")
    return int(text)


def parse_location_value(value: str) -> tuple[str, str | int]:
    """('town'|'county'|'place'|'area'|'legacy', value). See the module docstring."""
    if not isinstance(value, str):
        raise ValueError("a location value must be text")
    head = _PREFIX.match(value)
    if head is None:
        return ("legacy", value)
    kind = head.group(1).lower()
    if not value.startswith(f"{kind}:"):
        raise _bad(kind)
    body = value[len(kind) + 1:]
    if kind == "town":
        if not _TOWN.fullmatch(body):
            raise _bad(kind)
        return (kind, body)
    if kind == "county":
        if not _COUNTY.fullmatch(body):
            raise _bad(kind)
        return (kind, body)
    if kind == "place":
        return (kind, _check_place(body))
    if kind == "own":
        return (kind, _check_own(body))
    return (kind, _check_area(body))


def format_town(geoid: str) -> str:
    if not isinstance(geoid, str) or not _TOWN.fullmatch(geoid):
        raise _bad("town")
    return f"town:{geoid}"


def format_county(fips: str) -> str:
    if not isinstance(fips, str) or not _COUNTY.fullmatch(fips):
        raise _bad("county")
    return f"county:{fips}"


def format_place(place_id: str) -> str:
    if not isinstance(place_id, str):
        raise _bad("place")
    return f"place:{_check_place(place_id)}"


def format_area(region_id: int) -> str:
    if isinstance(region_id, bool) or not isinstance(region_id, int):
        raise _bad("area")
    return f"area:{_check_area(region_id)}"


def format_own(town_row_id: int) -> str:
    if isinstance(town_row_id, bool) or not isinstance(town_row_id, int):
        raise _bad("own town")
    return f"own:{_check_own(town_row_id)}"


_FORMAT: dict[str, Callable[..., str]] = {"town": format_town, "county": format_county, "place": format_place, "area": format_area,
           "own": format_own}


def format_value(kind: str, value) -> str:
    """The wire value of a parsed (kind, value); legacy text comes back unchanged."""
    if kind == "legacy":
        return value
    if kind not in _FORMAT:
        raise ValueError("unknown location kind")
    return _FORMAT[kind](value)
