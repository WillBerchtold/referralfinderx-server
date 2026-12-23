"""Test helper: load chosen rows of the vendored geography reference into a test database.

A real deployment loads the whole reference; a test loads only the towns it names (their
counties and every other name of theirs), so the foreign keys from towns.geoid and
offices.place_alias_id hold.
"""
from app import geo_filter, geo_reference
from app.models import GeoCounty, GeoPlace, GeoTown, Office

WARWICK_RI = "4400374300"
PROVIDENCE_RI = "4400759000"
CRANSTON_RI = "4400719180"
TIVERTON_RI = "4400570880"
SOUTH_KINGSTOWN_RI = "4400967460"
NARRAGANSETT_RI = "4400948340"
BOSTON_MA = "2502507000"
WAKEFIELD_SK = "4400967460:wakefield"
WAKEFIELD_NARR = "4400948340:wakefield"
JAMAICA_PLAIN = "2502507000:jamaica-plain"

DEFAULT_TOWNS = (WARWICK_RI, PROVIDENCE_RI, CRANSTON_RI, TIVERTON_RI, SOUTH_KINGSTOWN_RI, NARRAGANSETT_RI, BOSTON_MA)


def load_geo(session, geoids=DEFAULT_TOWNS) -> None:
    ref = geo_reference.reference()
    towns = [ref.towns[g] for g in geoids]
    have_counties = {c for (c,) in session.query(GeoCounty.id)}
    have_towns = {g for (g,) in session.query(GeoTown.geoid)}
    for fips in sorted({t["county_id"] for t in towns} - have_counties):
        c = ref.counties[fips]
        session.add(GeoCounty(id=c["id"], state=c["state"], name=c["name"]))
    session.flush()
    for t in towns:
        if t["geoid"] not in have_towns:
            session.add(GeoTown(**{k: t[k] for k in geo_reference.TOWN_FIELDS}))
    session.flush()
    wanted = set(geoids) - have_towns
    for _pid, p in sorted(ref.places.items()):
        if p["geoid"] in wanted:
            session.add(GeoPlace(**{k: p[k] for k in geo_reference.PLACE_FIELDS}))
    session.flush()


def found_by_the_list(session, org_id) -> dict:
    """{option label: its offices} of the "Town or county" list, once every option finds an office and every office
    with a town is found by an option."""
    found = {}
    for option in geo_filter.place_options(session, org_id):
        rows = session.query(Office.provider_name).filter(
            Office.org_id == org_id, geo_filter.location_clause(org_id, [option["id"]])).all()
        found[option["label"]] = {name for (name,) in rows}
        assert len(rows) == option["count"] > 0, option
    with_town = {n for (n,) in session.query(Office.provider_name).filter(Office.org_id == org_id,
                                                                          Office.town_id.isnot(None))}
    assert with_town <= set().union(*found.values()), with_town
    return found
