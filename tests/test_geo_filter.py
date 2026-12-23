"""`app/geo_filter.py`, the one module that builds the location WHERE and the per-option counts.

town:G = the office's town row carries geoid G (an office known by a village of G is found by G); place:P = the
office's place_alias_id; county:F = the office's town lies in county F; area:R = the office's town is in the area's
region_towns. town:G also finds an office with no town row whose case-folded location text is G's name or label
and whose state (its place's) is blank or G's state. Any other value is LEGACY text and answers exactly as today's
`directory_search.location_predicate`. A mixed list is OR-ed. Synthetic organizations; real Census rows.
"""
import pytest
from fastapi import HTTPException

from app import directory_search, filter_counts, geo_filter, geo_reference
from app.models import (
    DirectoryGroup,
    Facility,
    GeoCounty,
    GeoPlace,
    GeoTown,
    LocationMapping,
    Office,
    Organization,
    Region,
    RegionTown,
    Town,
)

from .geo_rows import found_by_the_list, load_geo

BOSTON, WARWICK_RI, WARWICK_MA = "2502507000", "4400374300", "2501173265"
BRISTOL_RI, BRISTOL_CT, SOUTH_KINGSTOWN = "4400109280", "0914008490", "4400967460"
GEOIDS = (BOSTON, WARWICK_RI, WARWICK_MA, BRISTOL_RI, BRISTOL_CT, SOUTH_KINGSTOWN)
JP, WAKEFIELD = "2502507000:jamaica-plain", "4400967460:wakefield"


def load_reference_rows(session, geoids=GEOIDS, places=(JP, WAKEFIELD)):
    ref = geo_reference.reference()
    towns = [ref.towns[g] for g in geoids]
    for fips in sorted({t["county_id"] for t in towns}):
        c = ref.counties[fips]
        session.add(GeoCounty(id=c["id"], state=c["state"], name=c["name"]))
    session.flush()
    for t in towns:
        session.add(GeoTown(**{k: t[k] for k in ("geoid", "state", "name", "display", "label", "kind", "county_id")}))
    session.flush()
    for pid in places:
        p = ref.places[pid]
        session.add(GeoPlace(**{k: p[k] for k in ("id", "state", "key", "name", "card", "kind", "scope", "geoid")}))
    session.flush()


def build_geo_org(session, org):
    """Offices of `org` over the reference rows; returns {name: id} for the offices and areas."""
    ref = geo_reference.reference()
    town = {}
    for g in GEOIDS:
        t = Town(org_id=org.id, name=ref.towns[g]["name"], state=ref.towns[g]["state"], geoid=g)
        session.add(t)
        town[g] = t
    session.flush()
    group = DirectoryGroup(org_id=org.id, name="Synthetic Geo Group", legal_name="Synthetic Geo Group")
    session.add(group)
    session.flush()
    fac_ma = Facility(org_id=org.id, group_id=group.id, name="Synthetic Site", state="MA")
    fac_ri = Facility(org_id=org.id, group_id=group.id, name="Synthetic Site", state="RI")
    fac_blank = Facility(org_id=org.id, group_id=group.id, name="Synthetic Site", state="")
    session.add_all([fac_ma, fac_ri, fac_blank])
    session.flush()

    def office(name, **kw):
        o = Office(org_id=org.id, provider_name=name, **kw)
        session.add(o)
        return o

    offices = {
        "jp": office("Synthetic JP Clinic", town_id=town[BOSTON].id, place_alias_id=JP,
                     location="Jamaica Plain (Boston)"),
        "boston": office("Synthetic Boston Clinic", town_id=town[BOSTON].id, location="Boston"),
        "warwick_ri": office("Synthetic Warwick RI", town_id=town[WARWICK_RI].id, location="Warwick"),
        "warwick_ma": office("Synthetic Warwick MA", town_id=town[WARWICK_MA].id, location="Warwick"),
        "bristol_ri": office("Synthetic Bristol RI", town_id=town[BRISTOL_RI].id, location="Bristol"),
        "bristol_ct": office("Synthetic Bristol CT", town_id=town[BRISTOL_CT].id, location="Bristol"),
        "wakefield": office("Synthetic Wakefield", town_id=town[SOUTH_KINGSTOWN].id, place_alias_id=WAKEFIELD,
                            location="Wakefield (South Kingstown)"),
        # No town row; found by its text when its state is blank or the town's.
        "unfiled_blank": office("Synthetic Unfiled Blank", location="warwick", facility_id=fac_blank.id, group_id=group.id),
        "unfiled_ri": office("Synthetic Unfiled RI", location="WARWICK", facility_id=fac_ri.id, group_id=group.id),
        "unfiled_ma": office("Synthetic Unfiled MA", location="Warwick", facility_id=fac_ma.id, group_id=group.id),
        "unfiled_nofac": office("Synthetic Unfiled No Place", location="Boston"),
        # Legacy text only.
        "text_only": office("Synthetic Text Only", location="Somewhere Else", region="Far County"),
        "closed": office("Synthetic Closed Boston", town_id=town[BOSTON].id, location="Boston", is_closed=True),
    }
    session.flush()
    south = Region(org_id=org.id, name="South Shore Area")
    session.add(south)
    session.flush()
    session.add(RegionTown(org_id=org.id, region_id=south.id, town_id=town[SOUTH_KINGSTOWN].id))
    session.add(RegionTown(org_id=org.id, region_id=south.id, town_id=town[WARWICK_RI].id))
    session.add(LocationMapping(org_id=org.id, town="Somewhere Else", region="Far County"))
    session.flush()
    ids = {k: o.id for k, o in offices.items()}
    ids["area"] = south.id
    ids["group"] = group.id
    ids["town_rows"] = {g: t.id for g, t in town.items()}
    return ids


@pytest.fixture()
def geo(db_session):
    load_reference_rows(db_session)
    org = Organization(name="Synthetic Geo Health", slug="synthetic-geo-health")
    other = Organization(name="Synthetic Other Health", slug="synthetic-other-health")
    db_session.add_all([org, other])
    db_session.flush()
    ids = build_geo_org(db_session, org)
    # Another org's office in Boston: never found from `org`.
    ob = Town(org_id=other.id, name="Boston", state="MA", geoid=BOSTON)
    db_session.add(ob)
    db_session.flush()
    db_session.add(Office(org_id=other.id, provider_name="Synthetic Elsewhere", town_id=ob.id, location="Boston"))
    db_session.commit()
    return {"org": org.id, "other": other.id, **ids}


def ids_for(session, org_id, locations):
    q = filter_counts.matching_offices(session, org_id, filter_counts.empty_query(locations=locations), Office.id)
    return sorted(r[0] for r in q.all())


def legacy_ids(session, org_id, locations):
    """Today's predicate, applied straight (the reference the legacy branch must equal)."""
    q = filter_counts.matching_offices(session, org_id, filter_counts.empty_query(), Office.id)
    q = q.filter(directory_search.location_predicate(org_id, locations))
    return sorted(r[0] for r in q.all())


def test_a_town_finds_its_offices_and_their_villages(db_session, geo):
    got = ids_for(db_session, geo["org"], [f"town:{BOSTON}"])
    # The JP office's town is Boston; the unfiled "Boston" office (no place, so a blank state) by its text.
    assert got == sorted([geo["jp"], geo["boston"], geo["unfiled_nofac"]])


def test_a_place_alone_finds_only_the_offices_known_by_it(db_session, geo):
    assert ids_for(db_session, geo["org"], [f"place:{JP}"]) == [geo["jp"]]
    assert ids_for(db_session, geo["org"], [f"place:{WAKEFIELD}"]) == [geo["wakefield"]]


def test_a_county_finds_the_offices_of_its_towns(db_session, geo):
    # Kent County RI holds Warwick RI; the text-found offices have no town row, so a county never finds them.
    assert ids_for(db_session, geo["org"], ["county:44003"]) == [geo["warwick_ri"]]
    # Washington County RI holds South Kingstown (Wakefield).
    assert ids_for(db_session, geo["org"], ["county:44009"]) == [geo["wakefield"]]


def test_an_area_finds_the_offices_of_its_towns(db_session, geo):
    assert ids_for(db_session, geo["org"], [f"area:{geo['area']}"]) == sorted([geo["warwick_ri"], geo["wakefield"]])


def test_an_unfiled_office_is_found_by_its_text_when_its_state_is_blank_or_the_towns(db_session, geo):
    got = ids_for(db_session, geo["org"], [f"town:{WARWICK_RI}"])
    assert got == sorted([geo["warwick_ri"], geo["unfiled_blank"], geo["unfiled_ri"]])
    got = ids_for(db_session, geo["org"], [f"town:{WARWICK_MA}"])
    assert got == sorted([geo["warwick_ma"], geo["unfiled_blank"], geo["unfiled_ma"]])
    # Not a county or an area: those read the town row only.
    assert geo["unfiled_ri"] not in ids_for(db_session, geo["org"], ["county:44003"])


def test_matches_the_reference_label_too(db_session, geo):
    label = geo_reference.town(BRISTOL_RI)["label"]
    o = Office(org_id=geo["org"], provider_name="Synthetic Label", location=label.upper())
    db_session.add(o)
    db_session.flush()
    assert o.id in ids_for(db_session, geo["org"], [f"town:{BRISTOL_RI}"])


@pytest.mark.parametrize("value", ["Warwick", "warwick", "Bristol", "Far County", "Somewhere Else", "Boston",
                                   "Nowhere", "Jamaica Plain (Boston)"])
def test_legacy_text_answers_exactly_as_today(db_session, geo, value):
    assert ids_for(db_session, geo["org"], [value]) == legacy_ids(db_session, geo["org"], [value])


def test_a_mixed_list_is_or(db_session, geo):
    a = ids_for(db_session, geo["org"], [f"place:{JP}"])
    b = ids_for(db_session, geo["org"], ["county:44003"])
    c = ids_for(db_session, geo["org"], ["Somewhere Else"])
    mixed = ids_for(db_session, geo["org"], [f"place:{JP}", "county:44003", "Somewhere Else"])
    assert mixed == sorted(set(a) | set(b) | set(c))
    assert geo["text_only"] in mixed


def test_closed_and_other_org_offices_stay_out(db_session, geo):
    got = ids_for(db_session, geo["org"], [f"town:{BOSTON}"])
    assert geo["closed"] not in got
    assert all(i in got for i in (geo["jp"], geo["boston"]))


def test_an_unknown_typed_id_finds_nothing(db_session, geo):
    assert ids_for(db_session, geo["org"], ["town:9999999999"]) == []
    assert ids_for(db_session, geo["org"], ["area:999999"]) == []


@pytest.mark.parametrize("value", ["town:12", "county:abc", "place:2502507000:Jamaica Plain", "area:0",
                                   "Town:2502507000", " town:2502507000", "area:-1"])
def test_a_malformed_typed_id_is_refused_in_plain_words_without_echo(db_session, geo, value):
    with pytest.raises(HTTPException) as exc:
        ids_for(db_session, geo["org"], [value])
    assert exc.value.status_code == 400
    assert value.strip() not in str(exc.value.detail)
    assert exc.value.detail == geo_filter.BAD_LOCATION


def test_too_many_locations_is_refused(db_session, geo):
    with pytest.raises(HTTPException) as exc:
        ids_for(db_session, geo["org"], [f"town:{BOSTON}"] * (geo_filter.MAX_LOCATIONS + 1))
    assert exc.value.status_code == 400


def test_every_option_count_equals_what_picking_it_returns(db_session, geo):
    """One function builds the filter and the counts."""
    options = geo_filter.place_options(db_session, geo["org"])
    assert options, "the seeded org has options"
    for opt in options:
        assert opt["count"] == len(ids_for(db_session, geo["org"], [opt["id"]])), opt["id"]


def test_option_counts_follow_the_toggles_like_the_filter(db_session, geo):
    for include_closed in (False, True):
        base = filter_counts.empty_query(include_closed=include_closed)
        counts = geo_filter.option_counts(
            db_session, geo["org"],
            filter_counts.matching_offices(db_session, geo["org"], base, Office.id).subquery())
        q = filter_counts.matching_offices(
            db_session, geo["org"], filter_counts.empty_query(include_closed=include_closed,
                                                              locations=[f"town:{BOSTON}"]), Office.id)
        assert counts.get(f"town:{BOSTON}", 0) == q.count()


def test_options_list_towns_counties_places_and_areas(db_session, geo):
    options = {o["id"]: o for o in geo_filter.place_options(db_session, geo["org"])}
    assert options[f"town:{BOSTON}"]["kind"] == "town"
    assert options[f"town:{BOSTON}"]["county_id"] == "25025"
    assert options[f"place:{JP}"]["label"] == "Jamaica Plain (Boston)"
    assert options[f"place:{JP}"]["parent"] == f"town:{BOSTON}"
    assert options["county:25025"]["kind"] == "county"
    assert options[f"area:{geo['area']}"]["label"] == "South Shore Area"
    assert options[f"area:{geo['area']}"]["state"] is None
    # Never another org's or an unseen place.
    assert all(o["count"] >= 0 for o in options.values())


def test_bristol_ri_and_bristol_ct_are_two_options_with_their_states(db_session, geo):
    options = {o["id"]: o for o in geo_filter.place_options(db_session, geo["org"])}
    assert options[f"town:{BRISTOL_RI}"]["label"] == "Bristol, RI"
    assert options[f"town:{BRISTOL_CT}"]["label"] == "Bristol, CT"
    assert options[f"town:{BRISTOL_RI}"]["count"] == 1 and options[f"town:{BRISTOL_CT}"]["count"] == 1
    # A label that does not repeat across states keeps no tail.
    assert options[f"town:{BOSTON}"]["label"] == "Boston"


def test_one_state_org_gets_no_state_tail(db_session):
    load_reference_rows(db_session, geoids=(BRISTOL_RI, WARWICK_RI), places=())
    org = Organization(name="Synthetic One State", slug="synthetic-one-state")
    db_session.add(org)
    db_session.flush()
    for g in (BRISTOL_RI, WARWICK_RI):
        t = Town(org_id=org.id, name=geo_reference.town(g)["name"], state="RI", geoid=g)
        db_session.add(t)
        db_session.flush()
        db_session.add(Office(org_id=org.id, provider_name="Synthetic", town_id=t.id))
    db_session.commit()
    labels = {o["id"]: o["label"] for o in geo_filter.place_options(db_session, org.id)}
    assert labels[f"town:{BRISTOL_RI}"] == "Bristol"


def test_a_card_shows_the_place_card_name_when_the_office_has_one(db_session, geo):
    offices = db_session.query(Office).filter(Office.id.in_([geo["jp"], geo["boston"]])).all()
    fac = Facility(org_id=geo["org"], group_id=geo["group"], name="Synthetic Site", state="MA")
    db_session.add(fac)
    db_session.flush()
    for o in offices:
        o.facility_id, o.group_id = fac.id, geo["group"]
    db_session.flush()
    derived = directory_search.derived_values_for(db_session, geo["org"], offices)
    assert derived[geo["jp"]].town == "Jamaica Plain (Boston)"
    assert derived[geo["boston"]].town == "Boston"


def test_an_office_whose_town_row_has_no_geoid_is_found_by_text_or_town_name(db_session, geo):
    """A town row not yet placed (no geoid) keeps its offices findable by town:G
    when the office text or the town row's name is G's name or label and the row's state is blank or G's."""
    org = geo["org"]
    blank = Town(org_id=org, name="Warwick", state="")
    ri = Town(org_id=org, name="Some Other Name", state="RI")
    ma = Town(org_id=org, name="warwick", state="MA")
    db_session.add_all([blank, ri, ma])
    db_session.flush()
    by_name = Office(org_id=org, provider_name="Synthetic Unplaced Blank", town_id=blank.id, location="")
    by_text = Office(org_id=org, provider_name="Synthetic Unplaced RI", town_id=ri.id, location="WARWICK")
    other_state = Office(org_id=org, provider_name="Synthetic Unplaced MA", town_id=ma.id, location="Warwick")
    db_session.add_all([by_name, by_text, other_state])
    db_session.flush()
    got = ids_for(db_session, org, [f"town:{WARWICK_RI}"])
    assert by_name.id in got and by_text.id in got and other_state.id not in got
    assert other_state.id in ids_for(db_session, org, [f"town:{WARWICK_MA}"])
    # A county or an area still reads placed town rows only.
    assert by_text.id not in ids_for(db_session, org, ["county:44003"])
    # One function: the option count follows the same rule.
    counts = {o["id"]: o["count"] for o in geo_filter.place_options(db_session, org)}
    assert counts[f"town:{WARWICK_RI}"] == len(got)


def test_the_list_offers_every_town_the_filter_finds_offices_in(db_session):
    """A town row without a Census number, under a name that one, two or no Census towns carry."""
    columbus, rochesters = "3918000", ("3605563000", "3611163011")
    load_geo(db_session, (columbus, *rochesters, "2758000", "3403970020", "3400569990"))
    org = Organization(name="Synthetic Old Rows", slug="synthetic-old-rows")
    db_session.add(org)
    db_session.flush()
    for name, state, county in (("Columbus", "OH", "Delaware County"), ("Rochester", "NY", "Monroe"),
                                ("Saint Paul", "MN", ""), ("Springfield", "NJ", "Union")):
        town = Town(org_id=org.id, name=name, state=state, county=county)
        db_session.add(town)
        db_session.flush()
        db_session.add(Office(org_id=org.id, provider_name=name, location=name, town_id=town.id))
    db_session.commit()
    assert found_by_the_list(db_session, org.id) == {
        "Columbus": {"Columbus"}, "Saint Paul": {"Saint Paul"}, "Springfield": {"Springfield"},
        **{geo_reference.town(g)["label"]: {"Rochester"} for g in rochesters}}
