"""A town a clinic keeps as typed works like any other town.

A town no Census town names (a state the geography does not cover, or a name the person kept) is the clinic's own
towns row, with no geoid. It has a location id of its own, `own:<towns.id>`: an option with its count in the
"Town or county" filter, a value saved searches and links carry, and a town the office editor can pick. Its offices
have no map point. Invented data only.
"""
from __future__ import annotations

import pytest

from app import geo_filter, geo_ids
from app.models import Office, Organization, Town

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")
STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")

COLUMNS = ["name", "specialty", "town", "state", "phone"]
ROWS = [["Prairie Heart Example", "Cardiology", "Cheyenne", "WY", "307-555-0101"],
        ["Prairie Skin Example", "Dermatology", "cheyenne", "WY", "307-555-0102"],
        ["Prairie Eye Example", "Ophthalmology", "Laramie", "WY", "307-555-0103"]]


@pytest.fixture()
def wyoming(client, db_session, seeded):
    res = client.post("/list-import/apply", json={"columns": COLUMNS, "rows": ROWS}, headers=OWNER)
    assert res.status_code == 200 and res.json()["added"] == 3
    org_id = seeded["org"].id
    towns = {t.name: t for t in db_session.query(Town).filter(Town.org_id == org_id, Town.geoid.is_(None))}
    return {"org_id": org_id, "cheyenne": towns["Cheyenne"], "laramie": towns["Laramie"]}


def _names(rows) -> set:
    return {r["provider_name"] for r in rows}


def test_the_id_reads_and_writes():
    assert geo_ids.parse_location_value("own:12") == ("own", 12)
    assert geo_ids.format_own(12) == "own:12"
    assert geo_ids.format_value("own", 12) == "own:12"
    for bad in ("own:0", "own:x", "own:", "OWN:12", " own:12", "own:12a"):
        with pytest.raises(ValueError):
            geo_ids.parse_location_value(bad)


def test_an_own_town_is_a_town_option_with_its_count(client, wyoming):
    options = client.get("/catalog/places", headers=STAFF).json()["options"]
    cheyenne = next(o for o in options if o["id"] == f"own:{wyoming['cheyenne'].id}")
    assert (cheyenne["kind"], cheyenne["label"], cheyenne["state"], cheyenne["count"]) == ("town", "Cheyenne", "WY", 2)
    assert cheyenne["town_id"] == wyoming["cheyenne"].id
    laramie = next(o for o in options if o["id"] == f"own:{wyoming['laramie'].id}")
    assert laramie["count"] == 1
    counts = {p["value"]: p["count"] for p in client.get("/directory/filter-counts", headers=STAFF).json()["places"]}
    assert counts[f"own:{wyoming['cheyenne'].id}"] == 2


def test_picking_it_finds_its_offices_in_the_list_and_the_search(client, wyoming):
    pick = f"own:{wyoming['cheyenne'].id}"
    listed = client.get("/offices", params={"locations": [pick]}, headers=STAFF).json()
    assert _names(listed) == {"Prairie Heart Example", "Prairie Skin Example"}
    both = client.get("/offices", params={"locations": [pick, f"own:{wyoming['laramie'].id}"]}, headers=STAFF).json()
    assert len(both) == 3
    search = client.get("/directory/search", params={"locations": [pick], "limit": 50}, headers=STAFF)
    assert search.status_code == 200 and search.headers["X-Total-Site-Count"] == "2"


def test_another_clinics_own_town_finds_nothing(client, db_session, wyoming):
    other = Organization(name="Second Example Clinic", slug="second-example")
    db_session.add(other)
    db_session.flush()
    theirs = Town(org_id=other.id, name="Cheyenne", state="WY", geoid=None, is_active=True)
    db_session.add(theirs)
    db_session.flush()
    db_session.add(Office(org_id=other.id, provider_name="Their Example Office", town_id=theirs.id,
                          location="Cheyenne"))
    db_session.commit()
    assert client.get("/offices", params={"locations": [f"own:{theirs.id}"]}, headers=STAFF).json() == []
    options = client.get("/catalog/places", headers=STAFF).json()["options"]
    assert f"own:{theirs.id}" not in {o["id"] for o in options}


def test_a_malformed_own_id_is_a_400(client, wyoming):
    resp = client.get("/offices", params={"locations": ["own:abc"]}, headers=STAFF)
    assert resp.status_code == 400 and "abc" not in resp.text


def test_the_office_editor_can_pick_it_and_reads_it_back(client, db_session, wyoming):
    reference = client.get("/catalog/places", params={"scope": "reference"}, headers=STAFF).json()["options"]
    assert {f"own:{wyoming['cheyenne'].id}", f"own:{wyoming['laramie'].id}"} <= {o["id"] for o in reference}
    office = db_session.query(Office).filter_by(org_id=wyoming["org_id"], provider_name="Prairie Eye Example").one()
    got = client.get(f"/offices/{office.id}", headers=STAFF).json()
    assert got["town"] == f"own:{wyoming['laramie'].id}" and got["place"] is None
    pick = f"own:{wyoming['cheyenne'].id}"
    resp = client.patch(f"/offices/{office.id}", json={"town": pick}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    office = db_session.get(Office, office.id)
    assert office.town_id == wyoming["cheyenne"].id and office.location == "Cheyenne"
    assert client.get(f"/offices/{office.id}", headers=STAFF).json()["town"] == pick


def test_the_editor_refuses_another_clinics_town_and_a_place_with_it(client, db_session, wyoming):
    other = Organization(name="Third Example Clinic", slug="third-example")
    db_session.add(other)
    db_session.flush()
    theirs = Town(org_id=other.id, name="Casper", state="WY", geoid=None, is_active=True)
    db_session.add(theirs)
    db_session.commit()
    office = db_session.query(Office).filter_by(org_id=wyoming["org_id"], provider_name="Prairie Eye Example").one()
    refused = client.patch(f"/offices/{office.id}", json={"town": f"own:{theirs.id}"}, headers=STEWARD)
    assert refused.status_code == 400 and "Casper" not in refused.text
    with_place = client.patch(f"/offices/{office.id}", json={"town": f"own:{wyoming['laramie'].id}",
                                                             "place": "place:4400374300:apponaug"}, headers=STEWARD)
    assert with_place.status_code == 400


def test_a_new_office_can_be_added_in_it(client, db_session, wyoming):
    resp = client.post("/offices", json={"provider_name": "Prairie Lungs Example",
                                         "town": f"own:{wyoming['laramie'].id}"}, headers=STEWARD)
    assert resp.status_code in (200, 201), resp.text
    made = db_session.query(Office).filter_by(provider_name="Prairie Lungs Example").one()
    assert made.town_id == wyoming["laramie"].id and made.location == "Laramie"


def test_an_area_is_still_census_towns_only(client, wyoming):
    resp = client.post("/catalog/areas", json={"name": "Prairie", "towns": [f"own:{wyoming['cheyenne'].id}"]},
                       headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "That town is not on the list yet. Pick one from the list, or ask for it to be added."


def test_the_option_counts_use_the_one_key_relation(db_session, wyoming):
    counts = geo_filter.option_counts(db_session, wyoming["org_id"],
                                      geo_filter.select(Office.id).where(Office.org_id == wyoming["org_id"]))
    assert counts[f"own:{wyoming['cheyenne'].id}"] == 2 and counts[f"own:{wyoming['laramie'].id}"] == 1


def test_a_town_row_a_census_town_names_is_not_placed_yet_not_an_own_town(client, db_session, seeded):
    """A row kept as typed under a name Census towns carry ("Lincoln", two Maine towns, no ZIP or county to settle
    it) is a town not placed yet: found under each town of that name, as such rows always were, and never a second
    option of its own."""
    from app.models import GeoCounty, GeoTown

    db_session.add_all([GeoCounty(id="23017", state="ME", name="Oxford County"),
                        GeoCounty(id="23019", state="ME", name="Penobscot County")])
    db_session.flush()
    for geoid, county in (("2301739422", "23017"), ("2301939475", "23019")):
        db_session.add(GeoTown(geoid=geoid, state="ME", name="Lincoln", display="Lincoln",
                               label=f"Lincoln, {'Oxford' if county == '23017' else 'Penobscot'} County",
                               kind="town", county_id=county))
    db_session.commit()
    res = client.post("/list-import/apply", json={"columns": ["name", "town", "county", "state"], "rows": [
        ["Pine Heart Example", "Lincoln", "", "ME"], ["Pine Lung Example", "Lincoln", "Penobscot", "ME"],
        ["Pine Skin Example", "Lincoln", "Oxford", "ME"]]}, headers=OWNER)
    assert res.json()["added"] == 3
    counts = {o["id"]: o["count"] for o in client.get("/catalog/places", headers=STAFF).json()["options"]}
    assert not [k for k in counts if k.startswith("own:")]
    assert counts["town:2301739422"] == 2 and counts["town:2301939475"] == 2
    heart = db_session.query(Office).filter_by(provider_name="Pine Heart Example").one()
    assert client.get(f"/offices/{heart.id}", headers=STAFF).json()["town"] is None
