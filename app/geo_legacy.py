"""Old location text -> typed ids.

`legacy_to_typed(session, org_id, text)` is the one mapping used by GET /catalog/places' `legacy` answer, the
saved-search rewrite and the before/after proof. The text is compared case-folded, outer spaces dropped:

    an org town's name           -> town:<geoid> of every org town with that name, in every state
                                    (only filed towns, geoid not null)
    a county name                -> county:<fips>; "Kent", "Kent County", "Kent (RI)", "Kent County (RI)";
                                    only the counties the org's filed towns lie in
    an org area's name           -> area:<regions.id>
    a place card or its name     -> place:<geo_places.id>; only places some office of the org carries
                                    ("Jamaica Plain (Boston)" or "Jamaica Plain")

Every hit is returned (a name that is both a town and a county gives both), sorted, each once. Unknown or blank text
gives []. Reads only; never logs the text.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .geo_ids import format_area, format_county, format_place, format_town
from .models import GeoCounty, GeoPlace, GeoTown, Office, Region, Town

_STATE_TAIL = re.compile(r"^(.*?)\s*\(([a-z]{2})\)$")
_COUNTY_WORDS = (" county", " planning region")


def _fold(value: str) -> str:
    return (value or "").strip().casefold()


def _county_keys(name: str) -> set[str]:
    folded = _fold(name)
    keys = {folded}
    for tail in _COUNTY_WORDS:
        if folded.endswith(tail):
            keys.add(folded[: -len(tail)])
    return keys


def legacy_to_typed(session: Session, org_id: str, text: str) -> list[str]:
    wanted = _fold(text)
    if not wanted:
        return []
    hits: set[str] = set()

    # Towns: the org's filed rows.
    towns = session.execute(
        select(Town.name, Town.geoid).where(Town.org_id == org_id, Town.geoid.isnot(None))).all()
    for name, geoid in towns:
        if _fold(name) == wanted:
            hits.add(format_town(geoid))

    # Counties: those the org's filed towns lie in.
    geoids = {geoid for _, geoid in towns}
    if geoids:
        counties = session.execute(
            select(GeoCounty.id, GeoCounty.name, GeoCounty.state)
            .join(GeoTown, GeoTown.county_id == GeoCounty.id)
            .where(GeoTown.geoid.in_(sorted(geoids)))
            .distinct()).all()
        tail = _STATE_TAIL.match(wanted)
        bare, state = (tail.group(1), tail.group(2)) if tail else (wanted, None)
        for fips, name, county_state in counties:
            if state is not None and county_state.casefold() != state:
                continue
            if bare in _county_keys(name):
                hits.add(format_county(fips))

    # Areas: the org's own regions.
    for region_id, name in session.execute(select(Region.id, Region.name).where(Region.org_id == org_id)):
        if _fold(name) == wanted:
            hits.add(format_area(region_id))

    # Places: those some office of the org carries.
    carried = (select(Office.place_alias_id)
               .where(Office.org_id == org_id, Office.place_alias_id.isnot(None))
               .distinct()
               .scalar_subquery())
    for pid, card, name in session.execute(
            select(GeoPlace.id, GeoPlace.card, GeoPlace.name).where(GeoPlace.id.in_(carried))):
        if wanted in (_fold(card), _fold(name)):
            hits.add(format_place(pid))

    return sorted(hits)
