"""Filing an office by a typed town: the one writer every office path calls.

A writer (office form, bulk edit, review-queue remap, change-request approval) sends

    town:  'town:<geoid>'                 the town, as the reference names it
           'own:<town row id>'            or a town the clinic keeps as typed (its own towns row, no geoid)
    place: 'place:<geoid>:<key>'          optional: the other name of that town the office is known by

`parse_typed` checks both against the vendored reference (app/geo_reference.py) and answers a TypedTown, or raises
GeoValueError with one plain sentence (never the typed value). A place alone names its town; a place and a town
must agree. `find_or_make_town` finds the organization's towns row by geoid or makes it from the reference row
(name, state and county name): a town insert takes a geoid or does
not insert. `file_office` sets office.town_id, office.place_alias_id and the location text (the place's card,
else the town's display name).

Text alone is still accepted (open tabs, older app builds): it is kept as the office's own text, never
resolved here (this module holds no name rules), never makes a towns row, and on an edit that changes it the office is
unfiled (town_id and place_alias_id NULL) so the old town no longer answers for it. A later typed town, or the
"Ask to add it" path, files it.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from . import geo_reference, touch
from .geo_ids import format_own, format_place, format_town, parse_location_value
from .models import Office, Town
from .unique_clash import insert_or_refind

NOT_A_TOWN = "Choose the town from the list."
NOT_ON_LIST = "That town is not on the list yet. Pick one from the list, or ask for it to be added."
PLACE_NOT_IN_TOWN = "That place is not part of the town chosen."
MESSAGES = (NOT_A_TOWN, NOT_ON_LIST, PLACE_NOT_IN_TOWN)

# The payload / body keys this module reads.
TOWN_KEY = "town"
PLACE_KEY = "place"
GEO_KEYS = (TOWN_KEY, PLACE_KEY)


class GeoValueError(ValueError):
    """A typed town or place that cannot be used; str() is one of MESSAGES."""


@dataclass(frozen=True)
class TypedTown:
    geoid: str | None
    place_id: str | None
    town: dict
    place: dict | None
    own_id: int | None = None  # the clinic's own towns row (kept as typed), checked against the clinic on filing

    @property
    def location_text(self) -> str:
        # An own town's name is its row's, read when the office is filed (file_office).
        return self.place["card"] if self.place else self.town.get("display", "")

    @property
    def wire(self) -> dict:
        """The typed values as a writer sends them (for a trace)."""
        if self.own_id is not None:
            return {TOWN_KEY: format_own(self.own_id)}
        out = {TOWN_KEY: format_town(self.geoid)}
        if self.place_id:
            out[PLACE_KEY] = format_place(self.place_id)
        return out


def _parse(value, kind: str, also: tuple = ()):
    if not isinstance(value, str):
        raise GeoValueError(NOT_A_TOWN)
    try:
        got_kind, body = parse_location_value(value)
    except ValueError:
        raise GeoValueError(NOT_A_TOWN) from None
    if got_kind != kind and got_kind not in also:
        raise GeoValueError(NOT_A_TOWN)
    return (got_kind, body) if also else body


def parse_typed(town_value=None, place_value=None) -> TypedTown | None:
    """The typed town (and place) a writer sent, checked against the reference; None when neither was sent."""
    if town_value is None and place_value is None:
        return None
    place = None
    if place_value is not None:
        place = geo_reference.place(_parse(place_value, "place"))
        if place is None:
            raise GeoValueError(NOT_ON_LIST)
    if town_value is not None:
        got_kind, geoid = _parse(town_value, "town", also=("own",))
        if got_kind == "own":
            # A clinic's own town has no other names: a place never goes with it.
            if place is not None:
                raise GeoValueError(PLACE_NOT_IN_TOWN)
            return TypedTown(geoid=None, place_id=None, town={}, place=None, own_id=geoid)
        if place is not None and place["geoid"] != geoid:
            raise GeoValueError(PLACE_NOT_IN_TOWN)
    else:
        geoid = place["geoid"]
    town = geo_reference.town(geoid)
    if town is None:
        raise GeoValueError(NOT_ON_LIST)
    return TypedTown(geoid=geoid, place_id=place["id"] if place else None, town=town, place=place)


def typed_or_400(town_value=None, place_value=None) -> TypedTown | None:
    try:
        return parse_typed(town_value, place_value)
    except GeoValueError as exc:
        raise HTTPException(400, str(exc)) from None


def find_or_make_town(db: Session, org_id: str, geoid: str) -> Town:
    """The organization's towns row for this geoid, made from the reference row when absent."""
    row = db.query(Town).filter(Town.org_id == org_id, Town.geoid == geoid).first()
    if row is not None:
        return row
    town = geo_reference.town(geoid)
    if town is None:
        raise GeoValueError(NOT_ON_LIST)
    county = geo_reference.county(town["county_id"]) or {}
    made = Town(org_id=org_id, geoid=geoid, name=town["name"], state=town["state"],
                county=(county.get("name") or "").strip(), is_active=True)
    return insert_or_refind(
        db, made, "uq_towns_org_geoid",
        lambda: db.query(Town).filter(Town.org_id == org_id, Town.geoid == geoid).one())


def file_office(db: Session, org_id: str, office: Office, typed: TypedTown) -> None:
    """office.town_id, office.place_alias_id and office.location from a typed town. An own town must be one of this
    clinic's own rows (400 in plain words otherwise, never the value)."""
    if typed.own_id is not None:
        row = db.query(Town).filter(Town.org_id == org_id, Town.id == typed.own_id, Town.geoid.is_(None)).first()
        if row is None:
            raise HTTPException(400, NOT_ON_LIST)
        office.town_id = row.id
        office.place_alias_id = None
        office.location = row.name
        return
    town = find_or_make_town(db, org_id, typed.geoid)
    office.town_id = town.id
    office.place_alias_id = typed.place_id
    office.location = typed.location_text


def unfile_office(office: Office) -> None:
    """A text-only location change: the old town no longer answers for the office (the search finds it by its text)."""
    office.town_id = None
    office.place_alias_id = None


# ─── the office routes' one line each (routers/offices.py) ──────────────────

def file_created_office(db: Session, user, office: Office, body) -> None:
    """POST /offices: file the new office when the body carries `town`/`place`, and stamp its location."""
    typed = typed_or_400(getattr(body, TOWN_KEY, None), getattr(body, PLACE_KEY, None))
    if typed is None:
        return
    file_office(db, user.org_id, office, typed)
    touch.mark_touched(db, office, "location", user, None)


def _location_before(office: Office):
    """The location text before this request's unflushed edit (the attribute's history), else the current one."""
    history = sa_inspect(office).attrs.location.history
    return history.deleted[0] if history.deleted else office.location


def file_edited_office(db: Session, user, office: Office, body, changed: dict) -> None:
    """PATCH /offices/{id}, right after the text fields were set (nothing flushed since): a typed town files the
    office (and joins the trace, `changed`); a text-only change of the location unfiles it."""
    before_location = _location_before(office)
    typed = typed_or_400(getattr(body, TOWN_KEY, None), getattr(body, PLACE_KEY, None))
    if typed is None:
        if "location" in changed:
            unfile_office(office)
        return
    before_ids = (office.town_id, office.place_alias_id)
    file_office(db, user.org_id, office, typed)
    if office.location != before_location:
        if "location" not in changed:
            touch.mark_touched(db, office, "location", user, before_location)
        changed["location"] = office.location
    elif "location" in changed and office.location == before_location:
        del changed["location"]
    if (office.town_id, office.place_alias_id) != before_ids:
        changed.update(typed.wire)
