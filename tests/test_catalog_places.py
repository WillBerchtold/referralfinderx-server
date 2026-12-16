"""GET /catalog/places, the typed location options of the caller's org, and the routes around it.

`{options:[{id, kind, label, state, county_id?, parent?, count}], legacy:{<text>:[ids]}}`; lite and up, the same
auth as GET /catalog/locations. A pasted URL carrying typed ids answers like the picker; a malformed typed id is a
400 in plain words that never echoes it. The old POST/DELETE /catalog/locations writes are gone.
"""
import pytest

from app import geo_filter
from app.models import Office, Organization, Role, Town, User

from .conftest import auth_headers
from .test_geo_filter import BOSTON, BRISTOL_CT, BRISTOL_RI, JP, build_geo_org, load_reference_rows


@pytest.fixture()
def geo(db_session, seeded):
    load_reference_rows(db_session)
    ids = build_geo_org(db_session, seeded["org"])
    db_session.commit()
    return {"org": seeded["org"].id, **ids}


def _ids(resp):
    assert resp.status_code == 200, resp.text
    return sorted(o["id"] for o in resp.json())


def test_lite_reads_the_places_of_its_own_org(client, geo):
    resp = client.get("/catalog/places", headers=auth_headers("lite@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"options", "legacy"}
    by_id = {o["id"]: o for o in body["options"]}
    assert by_id[f"town:{BOSTON}"]["kind"] == "town"
    assert by_id[f"place:{JP}"]["label"] == "Jamaica Plain (Boston)"
    assert by_id[f"place:{JP}"]["parent"] == f"town:{BOSTON}"
    assert by_id[f"town:{BRISTOL_RI}"]["label"] == "Bristol, RI"
    assert by_id[f"town:{BRISTOL_CT}"]["label"] == "Bristol, CT"
    assert by_id[f"area:{geo['area']}"]["kind"] == "area"
    assert body["legacy"] == {}


def test_the_options_are_the_ones_the_module_builds(client, db_session, geo):
    resp = client.get("/catalog/places", headers=auth_headers("staff@example.org"))
    assert resp.json()["options"] == [
        {k: o.get(k) for k in ("id", "kind", "label", "state", "county_id", "parent", "town_id", "count")}
        for o in geo_filter.place_options(db_session, geo["org"])]


def test_a_town_option_carries_the_orgs_own_town_id(client, db_session, geo):
    """The app logs a picked town's own towns.id for GET /analytics/demand; only town options carry one."""
    resp = client.get("/catalog/places", headers=auth_headers("lite@example.org"))
    rows = {t.geoid: t.id for t in db_session.query(Town).filter(Town.org_id == geo["org"], Town.geoid.isnot(None))}
    seen = 0
    for o in resp.json()["options"]:
        if o["kind"] == "town":
            assert o["town_id"] == rows[o["id"].split(":", 1)[1]]
            seen += 1
        else:
            assert o["town_id"] is None
    assert seen >= 3


def test_legacy_texts_map_through_legacy_to_typed(client, geo):
    resp = client.get("/catalog/places?legacy=Bristol&legacy=Nowhere&legacy=South%20Shore%20Area",
                      headers=auth_headers("lite@example.org"))
    legacy = resp.json()["legacy"]
    assert legacy["Nowhere"] == []
    assert f"town:{BRISTOL_RI}" in legacy["Bristol"] and f"town:{BRISTOL_CT}" in legacy["Bristol"]
    assert legacy["South Shore Area"] == [f"area:{geo['area']}"]


def test_too_many_or_too_long_legacy_texts_are_refused(client, geo):
    many = "&".join(f"legacy=t{i}" for i in range(geo_filter.MAX_LEGACY + 1))
    assert client.get(f"/catalog/places?{many}", headers=auth_headers("lite@example.org")).status_code == 400
    long = "x" * (geo_filter.MAX_LEGACY_LENGTH + 1)
    resp = client.get(f"/catalog/places?legacy={long}", headers=auth_headers("lite@example.org"))
    assert resp.status_code in (400, 422) and long not in resp.text


@pytest.mark.parametrize("headers", [
    {}, auth_headers("nobody@example.org"),
    auth_headers("lite@example.org"), auth_headers("staff@example.org"),
    auth_headers("steward@example.org"), auth_headers("owner@example.org"),
])
def test_role_refusals_match_the_locations_list(client, geo, headers):
    old = client.get("/catalog/locations", headers=headers).status_code
    new = client.get("/catalog/places", headers=headers).status_code
    assert new == old


def test_another_orgs_places_never_show(client, db_session, geo):
    other = Organization(name="Synthetic Second", slug="synthetic-second")
    db_session.add(other)
    db_session.flush()
    db_session.add(User(org_id=other.id, username="x-lite", email="lite@second.example.org", auth_email="lite@second.example.org",
                        role=Role.lite))
    db_session.commit()
    resp = client.get("/catalog/places", headers=auth_headers("lite@second.example.org"))
    assert resp.status_code == 200
    assert resp.json()["options"] == []


@pytest.mark.parametrize("route", ["/offices", "/directory/search"])
def test_a_pasted_url_with_typed_ids_gives_the_same_results(client, db_session, geo, route):
    values = [f"town:{BOSTON}", f"place:{JP}", "county:44003", f"area:{geo['area']}"]
    query = "&".join(f"locations={v}" for v in values)
    resp = client.get(f"{route}?{query}&limit=200", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200, resp.text
    from .test_geo_filter import ids_for
    want = ids_for(db_session, geo["org"], values)
    if route == "/offices":
        assert _ids(resp) == want
    else:
        assert int(resp.headers["X-Total-Count"]) >= 1


def test_every_option_count_equals_the_offices_list_it_opens(client, geo):
    options = client.get("/catalog/places", headers=auth_headers("staff@example.org")).json()["options"]
    for opt in options:
        resp = client.get(f"/offices?locations={opt['id']}&limit=1000", headers=auth_headers("staff@example.org"))
        assert len(_ids(resp)) == opt["count"], opt["id"]


@pytest.mark.parametrize("value", ["town:12", "county:abc", "place:2502507000:Jamaica%20Plain", "area:0",
                                   "TOWN:2502507000"])
@pytest.mark.parametrize("route", ["/offices", "/offices/groups", "/directory/search", "/directory/layer-matches"])
def test_a_malformed_typed_id_is_a_plain_400_that_never_echoes_it(client, geo, value, route):
    resp = client.get(f"{route}?locations={value}", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 400
    assert resp.json()["detail"] == geo_filter.BAD_LOCATION
    assert value.split(":", 1)[1].replace("%20", " ") not in resp.text


def test_old_location_writes_are_out_of_the_api_schema_and_the_read_stays():
    """The two old writes are gone, so the fuzz run and its reach baseline never list them; GET /catalog/locations
    stays."""
    from app.main import app
    paths = app.openapi()["paths"]
    assert "/catalog/locations/{mapping_id}" not in paths
    assert set(paths["/catalog/locations"]) == {"get"}


def test_old_location_list_still_reads(client, geo):
    resp = client.get("/catalog/locations", headers=auth_headers("lite@example.org"))
    assert resp.status_code == 200


# ─── ?scope=reference: the forms' town list (every official town and its places, in the clinic's states) ──────

def test_reference_scope_lists_every_town_of_the_clinics_states(client, db_session, geo):
    from app import geo_reference

    resp = client.get("/catalog/places?scope=reference", headers=auth_headers("lite@example.org"))
    assert resp.status_code == 200, resp.text
    opts = resp.json()["options"]
    by_id = {o["id"]: o for o in opts}
    assert {o["kind"] for o in opts} == {"town", "place", "county"}           # no areas
    ref = geo_reference.reference()
    states = {"MA", "RI", "CT"}                                                 # the clinic's towns' states
    want_towns = {f"town:{g}" for g, t in ref.towns.items() if t["state"] in states}
    assert {o["id"] for o in opts if o["kind"] == "town"} == want_towns
    assert all(o["state"] in states for o in opts)
    # The clinic's own counts and town ids where it has offices; 0 and null elsewhere.
    clinic = {o["id"]: o for o in client.get("/catalog/places", headers=auth_headers("lite@example.org")).json()[
        "options"]}
    assert by_id[f"town:{BOSTON}"]["count"] == clinic[f"town:{BOSTON}"]["count"] > 0
    assert by_id[f"town:{BOSTON}"]["town_id"] == clinic[f"town:{BOSTON}"]["town_id"] is not None
    providence = by_id["town:4400759000"]
    assert providence["count"] == 0 and providence["town_id"] is None and providence["label"] == "Providence"
    assert by_id[f"place:{JP}"]["parent"] == f"town:{BOSTON}" and by_id[f"place:{JP}"]["count"] > 0
    assert by_id[f"place:{JP}"]["label"] == "Jamaica Plain (Boston)"
    assert by_id[f"town:{BRISTOL_RI}"]["label"] == "Bristol, RI"
    # The places are the ones a person picks (villages, postal names, neighborhoods), each card once a town.
    cards = [(o["parent"], o["label"]) for o in opts if o["kind"] == "place"]
    assert len(cards) == len(set(cards))
    assert "town:2502507000:jp" not in by_id and "place:2502507000:jp" not in by_id   # a short form is not listed
    assert not [o for o in opts if o["kind"] == "town" and o["id"] not in want_towns]
    # Every county of those states, so a form shows a town's county from its county_id.
    want_counties = {f"county:{f}" for f, c in ref.counties.items() if c["state"] in states}
    assert {o["id"] for o in opts if o["kind"] == "county"} == want_counties
    assert all(f"county:{o['county_id']}" in want_counties for o in opts if o["kind"] == "town")
    assert by_id[f"county:{clinic[f'town:{BOSTON}']['county_id']}"]["count"] > 0


def test_reference_scope_is_built_once_per_state_per_process(client, geo):
    from app import geo_filter as gf

    gf._reference_state_options.cache_clear()
    client.get("/catalog/places?scope=reference", headers=auth_headers("lite@example.org"))
    first = gf._reference_state_options.cache_info()
    client.get("/catalog/places?scope=reference", headers=auth_headers("lite@example.org"))
    second = gf._reference_state_options.cache_info()
    assert first.misses == 3 and second.misses == 3 and second.hits == first.hits + 3


def test_reference_scope_of_a_clinic_with_no_towns_is_empty_and_bad_scope_is_refused(client, db_session, geo):
    other = Organization(name="Synthetic Second", slug="synthetic-second-ref")
    db_session.add(other)
    db_session.flush()
    db_session.add(User(org_id=other.id, username="y-lite", email="lite@third.example.org", auth_email="lite@third.example.org",
                        role=Role.lite))
    db_session.commit()
    resp = client.get("/catalog/places?scope=reference", headers=auth_headers("lite@third.example.org"))
    assert resp.status_code == 200 and resp.json()["options"] == []
    assert client.get("/catalog/places?scope=planet", headers=auth_headers("lite@example.org")).status_code == 422
