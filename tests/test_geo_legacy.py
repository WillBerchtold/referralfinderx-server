"""`app/geo_legacy.py: legacy_to_typed(session, org_id, text) -> list[str]`.

Text equal (case-folded) to an org town's name -> `town:` of every org town with that name (all states; towns with a
geoid only); to a county name or "<County> (<ST>)" -> `county:` (the counties the org's towns lie in); to an area
name -> `area:`; to a place card or its bare name -> `place:` (places some office of the org carries). Several hits
are all returned, sorted. Synthetic organizations; the towns are real Census rows from the vendored reference.
"""
import pytest

from app import geo_reference
from app.geo_legacy import legacy_to_typed
from app.models import GeoCounty, GeoPlace, GeoTown, Office, Organization, Region, RegionTown, Town

TOWNS_A = ("4400109280", "0914008490", "4400374300", "4400967460", "1021200")   # Bristol RI, Bristol CT, Warwick RI,
#                                                                                 South Kingstown RI, Dover DE
TOWNS_B = ("2501173265", "2502507000")                                          # Warwick MA, Boston MA
PLACES = ("4400967460:wakefield", "2502507000:jamaica-plain")


def _reference_rows(session):
    ref = geo_reference.reference()
    towns = [ref.towns[g] for g in TOWNS_A + TOWNS_B]
    for fips in sorted({t["county_id"] for t in towns}):
        c = ref.counties[fips]
        session.add(GeoCounty(id=c["id"], state=c["state"], name=c["name"]))
    session.flush()
    for t in towns:
        session.add(GeoTown(**{k: t[k] for k in ("geoid", "state", "name", "display", "label", "kind", "county_id")}))
    session.flush()
    for pid in PLACES:
        p = ref.places[pid]
        session.add(GeoPlace(**{k: p[k] for k in ("id", "state", "key", "name", "card", "kind", "scope", "geoid")}))
    session.flush()


@pytest.fixture()
def orgs(db_session):
    _reference_rows(db_session)
    a = Organization(name="Synthetic Health A", slug="synthetic-health-a")
    b = Organization(name="Synthetic Health B", slug="synthetic-health-b")
    db_session.add_all([a, b])
    db_session.flush()
    ref = geo_reference.reference()
    towns = {}
    for org, geoids in ((a, TOWNS_A), (b, TOWNS_B)):
        for g in geoids:
            t = Town(org_id=org.id, name=ref.towns[g]["name"], state=ref.towns[g]["state"], geoid=g)
            db_session.add(t)
            towns[(org.id, g)] = t
    # A town no one has filed yet (no geoid): never a typed hit.
    db_session.add(Town(org_id=a.id, name="Coventry", state="RI"))
    db_session.flush()
    south = Region(org_id=a.id, name="South County")
    kent_area = Region(org_id=a.id, name="Kent")
    other = Region(org_id=b.id, name="North Shore")
    db_session.add_all([south, kent_area, other])
    db_session.flush()
    db_session.add(RegionTown(org_id=a.id, region_id=south.id, town_id=towns[(a.id, "4400967460")].id))
    db_session.add(Office(org_id=a.id, provider_name="Synthetic Cardiology", town_id=towns[(a.id, "4400967460")].id,
                          place_alias_id="4400967460:wakefield"))
    db_session.add(Office(org_id=b.id, provider_name="Synthetic Dermatology", town_id=towns[(b.id, "2502507000")].id,
                          place_alias_id="2502507000:jamaica-plain"))
    db_session.flush()
    return {"a": a.id, "b": b.id, "south": south.id, "kent_area": kent_area.id, "other_area": other.id}


def test_a_town_name_maps_to_every_org_town_of_that_name_in_every_state(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "Warwick") == ["town:4400374300"]
    # Bristol RI and Bristol CT, and Bristol County RI (a value that was both a town and a county: all returned).
    assert legacy_to_typed(db_session, orgs["a"], "Bristol") == [
        "county:44001", "town:0914008490", "town:4400109280"]


def test_case_and_outer_spaces_are_folded(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "  WARWICK ") == ["town:4400374300"]
    assert legacy_to_typed(db_session, orgs["a"], "south kingstown") == ["town:4400967460"]


def test_another_orgs_towns_places_and_areas_never_answer(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["b"], "Warwick") == ["town:2501173265"]
    assert legacy_to_typed(db_session, orgs["a"], "Boston") == []
    assert legacy_to_typed(db_session, orgs["a"], "Jamaica Plain") == []
    assert legacy_to_typed(db_session, orgs["a"], "North Shore") == []
    assert legacy_to_typed(db_session, orgs["b"], "South County") == []


def test_a_town_without_a_geoid_is_not_a_typed_hit(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "Coventry") == []


def test_county_names_with_or_without_the_word_and_with_a_state(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "Bristol County") == ["county:44001"]
    assert legacy_to_typed(db_session, orgs["a"], "Washington County") == ["county:44009"]
    assert legacy_to_typed(db_session, orgs["a"], "Washington") == ["county:44009"]
    assert legacy_to_typed(db_session, orgs["a"], "Kent (RI)") == ["county:44003"]
    assert legacy_to_typed(db_session, orgs["a"], "Kent County (DE)") == ["county:10001"]
    assert legacy_to_typed(db_session, orgs["a"], "kent county (ri)") == ["county:44003"]
    # A county no town of the org lies in: no hit (Kent County MD).
    assert legacy_to_typed(db_session, orgs["a"], "Kent (MD)") == []


def test_a_name_that_is_a_county_and_an_area_returns_both(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "Kent") == sorted(
        [f"area:{orgs['kent_area']}", "county:10001", "county:44003"])


def test_an_area_name_maps_to_the_area(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "South County") == [f"area:{orgs['south']}"]


def test_a_place_card_or_its_bare_name_maps_to_the_place(db_session, orgs):
    assert legacy_to_typed(db_session, orgs["a"], "Wakefield (South Kingstown)") == ["place:4400967460:wakefield"]
    assert legacy_to_typed(db_session, orgs["a"], "wakefield") == ["place:4400967460:wakefield"]
    assert legacy_to_typed(db_session, orgs["b"], "Jamaica Plain (Boston)") == ["place:2502507000:jamaica-plain"]


def test_blank_and_unknown_text_map_to_nothing(db_session, orgs):
    for text in ("", "   ", "Nowhere", "Wakefield (Narragansett)"):
        assert legacy_to_typed(db_session, orgs["a"], text) == []


def test_duplicate_town_rows_on_one_geoid_answer_once(db_session, orgs):
    """Two org rows on one geoid cannot coexist (uq_towns_org_geoid), but an inactive same-name row with no geoid
    and the active filed row still give one hit."""
    db_session.add(Town(org_id=orgs["a"], name="Warwick", state="", is_active=False))
    db_session.flush()
    assert legacy_to_typed(db_session, orgs["a"], "Warwick") == ["town:4400374300"]


def test_the_output_is_deterministic(db_session, orgs):
    first = legacy_to_typed(db_session, orgs["a"], "Bristol")
    assert first == sorted(first) and first == legacy_to_typed(db_session, orgs["a"], "bristol")
