"""Office writes file the office by a typed town.

POST /offices and PATCH /offices/{id} accept `town: 'town:<geoid>'` and an optional `place: 'place:<geoid>:<key>'`
beside the text fields. The API finds or makes the clinic's towns row by geoid (name, state and county from the
reference), sets office.town_id, office.place_alias_id and the location text (the place's card, else the town's
display name). A typed value the reference does not hold is refused with a plain 400 and nothing is written. Text
alone is still accepted but never makes a towns row (nor a location_mappings row); a text change on a
filed office unfiles it. Synthetic clinic; the towns are real Census rows from the vendored reference.
"""
import pytest

from app import geo_write
from app.models import ChangeRequest, LocationMapping, Office, Town

from .conftest import auth_headers
from .geo_rows import (
    BOSTON_MA,
    JAMAICA_PLAIN,
    NARRAGANSETT_RI,
    SOUTH_KINGSTOWN_RI,
    WAKEFIELD_SK,
    WARWICK_RI,
    load_geo,
)

STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")


@pytest.fixture()
def geo(db_session, seeded):
    load_geo(db_session)
    db_session.commit()
    return seeded


def _towns(db_session, org_id):
    return db_session.query(Town).filter(Town.org_id == org_id).order_by(Town.id).all()


def _mappings(db_session, org_id):
    return db_session.query(LocationMapping).filter(LocationMapping.org_id == org_id).count()


# ─── the helper ──────────────────────────────────────────────────────────────

def test_parse_typed_town_and_place(geo):
    t = geo_write.parse_typed(f"town:{WARWICK_RI}")
    assert (t.geoid, t.place_id, t.location_text) == (WARWICK_RI, None, "Warwick")
    p = geo_write.parse_typed(None, f"place:{JAMAICA_PLAIN}")
    assert (p.geoid, p.place_id, p.location_text) == (BOSTON_MA, JAMAICA_PLAIN, "Jamaica Plain (Boston)")
    both = geo_write.parse_typed(f"town:{SOUTH_KINGSTOWN_RI}", f"place:{WAKEFIELD_SK}")
    assert (both.geoid, both.place_id) == (SOUTH_KINGSTOWN_RI, WAKEFIELD_SK)
    assert geo_write.parse_typed(None, None) is None


@pytest.mark.parametrize("town,place", [
    ("Warwick", None),                              # text where a typed id belongs
    ("town:9999999999", None),                      # well formed, not in the reference
    ("county:44003", None),                         # a county is not a town
    (f"town:{NARRAGANSETT_RI}", f"place:{WAKEFIELD_SK}"),   # a place of another town
    (None, "place:4400967460:no-such-name"),
    (1234, None),
])
def test_parse_typed_refuses_in_plain_words(geo, town, place):
    with pytest.raises(geo_write.GeoValueError) as exc:
        geo_write.parse_typed(town, place)
    message = str(exc.value)
    assert message in geo_write.MESSAGES
    assert "Warwick" not in message and "9999999999" not in message


def test_find_or_make_town_makes_one_row_by_geoid_from_the_reference(db_session, geo):
    org_id = geo["org"].id
    first = geo_write.find_or_make_town(db_session, org_id, WARWICK_RI)
    again = geo_write.find_or_make_town(db_session, org_id, WARWICK_RI)
    assert first.id == again.id
    assert (first.geoid, first.name, first.state, first.county) == (WARWICK_RI, "Warwick", "RI", "Kent County")
    assert [t.geoid for t in _towns(db_session, org_id)] == [WARWICK_RI]


def test_find_or_make_town_refuses_a_geoid_the_reference_lacks(db_session, geo):
    with pytest.raises(geo_write.GeoValueError):
        geo_write.find_or_make_town(db_session, geo["org"].id, "9999999999")
    assert _towns(db_session, geo["org"].id) == []


# ─── POST /offices ───────────────────────────────────────────────────────────

def test_create_with_a_typed_town_files_the_office(client, db_session, geo):
    resp = client.post("/offices", json={"provider_name": "Synthetic Ortho", "town": f"town:{WARWICK_RI}"},
                       headers=STEWARD)
    assert resp.status_code == 201, resp.text
    assert resp.json()["location"] == "Warwick"
    office = db_session.get(Office, resp.json()["id"])
    town = db_session.get(Town, office.town_id)
    assert (town.org_id, town.geoid) == (geo["org"].id, WARWICK_RI)
    assert office.place_alias_id is None
    assert "location" in (office.touched_fields or {})


def test_create_with_a_place_files_its_town_and_writes_the_card(client, db_session, geo):
    resp = client.post("/offices", json={"provider_name": "Synthetic Derm", "place": f"place:{WAKEFIELD_SK}",
                                         "location": "typed text is replaced"}, headers=STEWARD)
    assert resp.status_code == 201, resp.text
    office = db_session.get(Office, resp.json()["id"])
    assert office.location == "Wakefield (South Kingstown)"
    assert office.place_alias_id == WAKEFIELD_SK
    assert db_session.get(Town, office.town_id).geoid == SOUTH_KINGSTOWN_RI


def test_two_offices_in_one_town_share_one_towns_row(client, db_session, geo):
    for name in ("Synthetic A", "Synthetic B"):
        assert client.post("/offices", json={"provider_name": name, "town": f"town:{WARWICK_RI}"},
                           headers=STEWARD).status_code == 201
    assert [t.geoid for t in _towns(db_session, geo["org"].id)] == [WARWICK_RI]


@pytest.mark.parametrize("extra", [
    {"town": "town:9999999999"},
    {"town": "Warwick"},
    {"town": f"town:{NARRAGANSETT_RI}", "place": f"place:{WAKEFIELD_SK}"},
])
def test_create_with_an_unknown_typed_value_is_refused_and_writes_nothing(client, db_session, geo, extra):
    before = db_session.query(Office).count()
    resp = client.post("/offices", json={"provider_name": "Synthetic Refused", **extra}, headers=STEWARD)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] in geo_write.MESSAGES
    db_session.rollback()
    assert db_session.query(Office).count() == before
    assert _towns(db_session, geo["org"].id) == []


def test_create_with_text_only_never_invents_a_town(client, db_session, geo):
    resp = client.post("/offices", json={"provider_name": "Synthetic Text", "location": "Nowhereville",
                                         "region": "Nowhere County"}, headers=STEWARD)
    assert resp.status_code == 201, resp.text
    office = db_session.get(Office, resp.json()["id"])
    assert (office.location, office.town_id, office.place_alias_id) == ("Nowhereville", None, None)
    assert _towns(db_session, geo["org"].id) == []
    assert _mappings(db_session, geo["org"].id) == 2   # conftest's two, untouched


# ─── PATCH /offices/{id} ─────────────────────────────────────────────────────

def test_edit_with_a_typed_town_files_the_office_and_traces_it(client, db_session, geo):
    office = geo["offices"]["cardio_pdvc"]
    resp = client.patch(f"/offices/{office.id}", json={"place": f"place:{JAMAICA_PLAIN}"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.refresh(office)
    assert office.location == "Jamaica Plain (Boston)"
    assert office.place_alias_id == JAMAICA_PLAIN
    assert db_session.get(Town, office.town_id).geoid == BOSTON_MA
    trace = db_session.query(ChangeRequest).filter_by(office_id=office.id, change_type="direct_edit").one()
    assert trace.payload["location"] == "Jamaica Plain (Boston)"
    assert trace.payload["place"] == f"place:{JAMAICA_PLAIN}"
    assert trace.payload["town"] == f"town:{BOSTON_MA}"


def test_edit_with_an_unknown_typed_town_is_refused(client, db_session, geo):
    office = geo["offices"]["cardio_pdvc"]
    resp = client.patch(f"/offices/{office.id}", json={"town": "town:9999999999"}, headers=STEWARD)
    assert resp.status_code == 400
    db_session.rollback()
    db_session.refresh(office)
    assert (office.location, office.town_id) == ("Waukesha", None)


def test_a_text_change_unfiles_a_filed_office_and_an_unrelated_edit_does_not(client, db_session, geo):
    office = geo["offices"]["cardio_pdvc"]
    assert client.patch(f"/offices/{office.id}", json={"place": f"place:{WAKEFIELD_SK}"},
                        headers=STEWARD).status_code == 200
    assert client.patch(f"/offices/{office.id}", json={"phone": "262-555-0100"},
                        headers=STEWARD).status_code == 200
    db_session.refresh(office)
    assert office.place_alias_id == WAKEFIELD_SK and office.town_id is not None
    # Resending the same text is no change.
    assert client.patch(f"/offices/{office.id}", json={"location": office.location},
                        headers=STEWARD).status_code == 200
    db_session.refresh(office)
    assert office.town_id is not None
    assert client.patch(f"/offices/{office.id}", json={"location": "Somewhere Else"},
                        headers=STEWARD).status_code == 200
    db_session.refresh(office)
    assert (office.location, office.town_id, office.place_alias_id) == ("Somewhere Else", None, None)
    assert [t.geoid for t in _towns(db_session, geo["org"].id)] == [SOUTH_KINGSTOWN_RI]


def test_staff_cannot_write_offices_directly(client, geo):
    office = geo["offices"]["cardio_pdvc"]
    assert client.patch(f"/offices/{office.id}", json={"town": f"town:{WARWICK_RI}"},
                        headers=STAFF).status_code == 403


# ─── the office read carries its own filing (the app tells "same town re-picked" from a real change) ──────────

def test_the_office_read_carries_its_typed_town_and_place(client, db_session, geo):
    resp = client.post("/offices", json={"provider_name": "Synthetic Derm", "place": f"place:{WAKEFIELD_SK}"},
                       headers=STEWARD)
    assert resp.status_code == 201, resp.text
    assert resp.json()["town"] == f"town:{SOUTH_KINGSTOWN_RI}"
    assert resp.json()["place"] == f"place:{WAKEFIELD_SK}"
    oid = resp.json()["id"]
    one = client.get(f"/offices/{oid}", headers=STAFF).json()
    assert (one["town"], one["place"]) == (f"town:{SOUTH_KINGSTOWN_RI}", f"place:{WAKEFIELD_SK}")
    town_only = client.post("/offices", json={"provider_name": "Synthetic Ortho", "town": f"town:{WARWICK_RI}"},
                            headers=STEWARD).json()
    assert (town_only["town"], town_only["place"]) == (f"town:{WARWICK_RI}", None)
    listed = {o["id"]: o for o in client.get("/offices", params={"limit": 200}, headers=STAFF).json()}
    assert (listed[oid]["town"], listed[oid]["place"]) == (f"town:{SOUTH_KINGSTOWN_RI}", f"place:{WAKEFIELD_SK}")
    # An office filed under no town (text only): both null. One under a town row with no Census town (the clinic's
    # own town, kept as typed): its own id.
    unplaced = Town(org_id=geo["org"].id, name="Synthetic Hamlet", state="RI")
    db_session.add(unplaced)
    db_session.flush()
    text_only = Office(org_id=geo["org"].id, provider_name="Synthetic Text", location="Somewhere")
    hamlet = Office(org_id=geo["org"].id, provider_name="Synthetic Hamlet Office", location="Synthetic Hamlet",
                    town_id=unplaced.id)
    db_session.add_all([text_only, hamlet])
    db_session.commit()
    body = client.get(f"/offices/{text_only.id}", headers=STAFF).json()
    assert (body["town"], body["place"]) == (None, None)
    body = client.get(f"/offices/{hamlet.id}", headers=STAFF).json()
    assert (body["town"], body["place"]) == (f"own:{unplaced.id}", None)
