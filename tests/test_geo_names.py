"""A typed town name -> the standard town (app/geo_names.py): the same spelling rules in every state, a name two
towns carry settled only by a ZIP or county, never picked, and nothing matched kept as typed."""
import json
from pathlib import Path

import pytest

from app import geo_names
from app.geo_names import bare, key, resolve

CASES = json.loads((Path(__file__).resolve().parent / "data" / "typed-towns.json").read_text(encoding="utf-8"))["cases"]
STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
          "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
          "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"}


def _town(text, state, **kw):
    got = resolve(text, state, **kw)
    assert got.status == "town", (text, state, kw, got)
    return got.geoid


def _unsettled(text, state, **kw):
    got = resolve(text, state, **kw)
    assert got.status == "unsettled" and got.geoid is None, (text, state, kw, got)
    return set(got.candidates)


# --- the spelling rules -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("a, b", [
    ("St. Louis", "Saint Louis"), ("ST LOUIS", "saint louis"), ("Ste. Genevieve", "Sainte Genevieve"),
    ("Mt. Pleasant", "Mount Pleasant"), ("Ft Worth", "Fort Worth"), ("Coeur d'Alene", "Coeur dAlene"),
    ("Española", "Espanola"), ("Winston-Salem", "Winston Salem"), ("  Boston  ", "boston"),
    ("N. Little Rock", "North Little Rock"), ("Washington Twp", "Washington Township"),
])
def test_spellings_that_compare_equal(a, b):
    assert key(a) == key(b)


def test_a_type_word_and_a_city_of_come_off_the_bare_form():
    assert bare(key("City of Boston")) == "boston"
    assert bare(key("Union City")) == "union"
    assert bare(key("Canton Charter Township")) == "canton"
    assert bare(key("Boston")) == "boston"


@pytest.mark.parametrize("typed", ["St. Louis", "ST LOUIS", "Saint Louis", "saint louis, MO", "St Louis, Missouri",
                                   "St. Louis city", "City of St. Louis"])
def test_every_spelling_of_st_louis_is_the_city(typed):
    assert _town(typed, "MO") == "2965000"


def test_the_state_can_come_from_the_text():
    assert _town("Boston, MA", None) == "2502507000"
    assert resolve("Boston, NH", "MA").status == "none"


# --- names two towns carry -----------------------------------------------------------------------------------------

def test_springfield_is_settled_by_zip_or_county_never_picked():
    assert _unsettled("Springfield", "NJ") == {"3400569990", "3403970020"}
    assert _town("Springfield", "NJ", zip5="07081") == "3403970020"
    assert _town("Springfield Township", "NJ", county="Union County") == "3403970020"
    assert len(_unsettled("Springfield", "PA")) >= 6
    assert _town("Springfield", "PA", county="Delaware County") == "4204573032"
    # one Springfield in the state: no question
    assert _town("Springfield", "IL") == "1772000"
    assert _town("Springfield", "MA") == "2501367000"
    assert _town("Springfield", "MO") == "2970000"


def test_washington_township_needs_its_county_or_zip():
    towns = _unsettled("Washington Township", "NJ")
    assert {"3400377135", "3402777240"} <= towns
    assert _town("Washington Township", "NJ", county="Morris") == "3402777240"
    assert _town("Washington Township", "NJ", county="Morris Co.") == "3402777240"
    assert _town("Washington Township", "NJ", zip5="07676") == "3400377135"
    assert len(_unsettled("Washington", "NJ")) == 6   # the borough and five townships


def test_st_louis_and_st_louis_county_stay_apart():
    """St. Louis city is its own county; a ZIP or county of St. Louis County never makes an office the city's."""
    assert _town("St. Louis", "MO", zip5="63101") == "2965000"
    assert _unsettled("Saint Louis", "MO", zip5="63122") == {"2965000"}          # Kirkwood's ZIP
    assert _unsettled("St. Louis", "MO", county="St. Louis County") == {"2965000"}
    assert resolve("St. Louis County", "MO").status == "none"                 # a county, not a town


def test_a_name_with_and_without_its_type_word():
    assert _unsettled("Lebanon", "NJ") == {"3401939630", "3401939660"}
    assert _town("Lebanon Township", "NJ") == "3401939660"
    assert _town("Lebanon borough", "NJ") == "3401939630"
    assert _town("Union City", "NJ") == "3401774630"
    assert _town("Waukesha", "WI") == "5584250"           # a city and a village: the one city
    assert _town("Waukesha village", "WI") == "5584275"
    assert _town("Waukesha", "WI", zip5="53186") == "5584250"
    assert _town("Rochester", "NY") == "3605563000"       # the city, not the towns of Rochester
    assert _unsettled("Springfield", "PA")                 # townships only: no city decides


# --- other names ---------------------------------------------------------------------------------------------------

def test_an_other_name_files_into_its_town():
    got = resolve("Jamaica Plain", "MA")
    assert got.geoid == "2502507000" and got.place_id == "2502507000:jamaica-plain"
    got = resolve("Hollywood", "CA")
    assert got.geoid == "0644000" and got.place_id == "0644000:hollywood"


def test_a_post_office_name_of_several_towns_waits_for_a_zip():
    assert _unsettled("Fort Lowell", "AZ") == {"0411230", "0472000", "0477000"}
    got = resolve("Fort Lowell", "AZ", zip5="85750")
    assert got.status == "town"


def test_a_city_is_found_by_its_everyday_name_before_any_post_office_name():
    for text, state, geoid in (("Nashville", "TN", "4752006"), ("Louisville", "KY", "2148006"),
                               ("Augusta", "GA", "1304204"), ("Athens", "GA", "1303440"),
                               ("Butte", "MT", "3011397"), ("Honolulu", "HI", "1571550"),
                               ("Lexington", "KY", "2146027"), ("Macon", "GA", "1349008"),
                               ("Ventura", "CA", "0665042"), ("Boise", "ID", "1608830"),
                               ("Nashville-Davidson", "TN", "4752006"), ("Paso Robles", "CA", "0622300"),
                               ("El Paso de Robles", "CA", "0622300")):
        assert _town(text, state) == geoid, text


def test_dc_and_the_post_office_of_new_york():
    for text in ("DC", "D.C.", "Washington", "Washington, DC", "District of Columbia"):
        assert _town(text, "DC") == "1100150000", text
    got = resolve("New York", "NY")                       # the post office name of Manhattan
    assert got.geoid == "3606144919" and got.place_id == "3606144919:new-york"
    assert resolve("New York", "NY", zip5="11201").geoid == "3604710022"   # a Brooklyn ZIP: Brooklyn
    assert _town("La Jolla", "CA") == "0666000"           # a post office of box ZIPs, standing in San Diego


def test_a_township_people_write_as_their_town():
    assert _town("Canton", "MI") == "2616313120"
    assert _town("Canton Township", "MI") == "2616313120"


def test_nothing_matched_is_kept_as_typed():
    for text, state in (("Nowhere Special", "IL"), ("", "MA"), ("Boston", "ZZ"), ("Washington Twp", "OH")):
        got = resolve(text, state)
        assert got.status == "none" and got.geoid is None and not got.candidates and got.reason


# --- twenty typed names per state, answered by the Census Gazetteer -----------------------------------------------

def test_the_cases_cover_every_state():
    per_state = {}
    for c in CASES:
        per_state[c["state"]] = per_state.get(c["state"], 0) + (c["zip"] is None)
    assert set(per_state) == STATES
    assert per_state.pop("DC") == 1, "DC is one town"
    assert all(n == 20 for n in per_state.values()), per_state
    assert any(c["expect"] == "unsettled" for c in CASES) and any(c["zip"] for c in CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['state']}-{c['typed'].strip()}-{c['zip'] or ''}")
def test_a_typed_name_resolves_as_the_gazetteer_says(case):
    got = geo_names.resolve(case["typed"], case["state"], zip5=case["zip"])
    if case["expect"] == "unsettled":
        assert got.status == "unsettled" and set(case["namesakes"]) <= set(got.candidates), got
    else:
        assert got.status == "town" and got.geoid == case["expect"], got
