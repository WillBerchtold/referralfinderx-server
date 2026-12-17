"""A person places an office on the map (app/map_places.py, app/routers/map_places.py, docs/map.md).

The Census Bureau's closest match, when it was turned away in the same state, is kept as a suggestion: words on the
Master settings list, a point only on the office's own place read, never a pin. The people who may change an office's
address directly (a steward and above) may take it, place the pin themselves, take it off the map, undo their last
change, or keep a place whose address changed. Each change is in the office's history and the Logs. Invented data
only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from app import map_places, migrations
from app.models import ChangeRequest, Office, OfficePoint, Organization, TownCenter, UsageEvent

from .conftest import auth_headers
from .test_map_places import Fake, _office, _point, _row, _town, _turn_on

T0 = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
MASTER = auth_headers("owner@example.org")
STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")
LITE = auth_headers("lite@example.org")
NEAR_LAT, NEAR_LON = 34.0496, -118.2551
CENTER_LAT, CENTER_LON = 43.0731, -89.4012


@pytest.fixture()
def lookups_allowed(monkeypatch):
    monkeypatch.setenv("ADDRESS_LOOKUPS", "1")


def _near_match(rows):
    """The real service's answer shape for "630 W 5th St, Los Angeles 90071": a near match one ZIP over."""
    return 200, {}, "\n".join(Fake.line(r, exact="Non_Exact", zip5="90013", lat=NEAR_LAT, lon=NEAR_LON)
                              if "5th" in r[1] else Fake.line(r, status="No_Match") for r in rows)


@pytest.fixture()
def near(client, db_session, seeded, lookups_allowed):
    """An office whose address the Census Bureau matched only to a street one ZIP over, after one pass."""
    office = _office(db_session, seeded["org"], "Library Example Clinic", "630 W 5th St, Suite 4",
                     town="Los Angeles", state="CA", zip5="90071")
    _turn_on(client)
    map_places.run_pass(db_session, transport=Fake(_near_match), now=T0)
    return office


def _centered(db, org, office):
    """Give the office's town a center, matched by its name and state (app/town_centers.py)."""
    town = db.get(Office, office.id).town
    db.add(TownCenter(geoid="5599990", state=town.state, name=town.name, lat=CENTER_LAT, lon=CENTER_LON))
    db.commit()


# ── 1 and 4. The closest match is a suggestion, and its reason says the ZIP differs ────────────────────────────


def test_a_near_match_with_another_zip_is_a_suggestion_never_a_pin(client, db_session, near):
    row = _row(db_session, near.id)
    assert (row.status, row.reason) == ("unplaced", "zip_differs")
    assert row.suggest_address == "630 W 5th St, Los Angeles, CA 90013"
    assert _point(db_session, near.id) == (None, None)
    state = client.get("/map/places", headers=MASTER).json()
    group = next(g for g in state["reasons"] if g["reason"] == "zip_differs")
    assert group["label"] == "The Census Bureau's closest match has a different ZIP code"
    assert group["offices"] == [{"id": near.id, "name": "Library Example Clinic", "town": "Los Angeles",
                                 "suggestion": "630 W 5th St, Los Angeles, CA 90013"}]
    # The list carries the words only; the numbers are read one office at a time.
    assert "34.0496" not in client.get("/map/places", headers=MASTER).text
    assert client.get("/offices/points", headers=MASTER).json() == []


def test_the_office_place_read_offers_the_match_and_opens_at_its_street(client, db_session, near):
    place = client.get(f"/offices/{near.id}/place", headers=STEWARD).json()
    assert place["status"] == "unplaced" and place["reason"] == "zip_differs"
    assert place["reason_label"] == "The Census Bureau's closest match has a different ZIP code"
    assert place["suggestion"] == {"address": "630 W 5th St, Los Angeles, CA 90013", "lat": NEAR_LAT,
                                   "lon": NEAR_LON}
    assert place["start"] == {"lat": NEAR_LAT, "lon": NEAR_LON, "near": "street"}
    assert place["point"] is None and place["can_place"] is True and place["can_undo"] is False


def test_a_match_in_another_state_is_never_suggested(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Border Example Clinic", "100 Main St")
    _turn_on(client)
    map_places.run_pass(db_session, transport=Fake(lambda rows: (200, {}, "\n".join(
        Fake.line(r, state="IL", exact="Non_Exact") for r in rows))), now=T0)
    row = _row(db_session, office.id)
    assert (row.reason, row.suggest_address, row.suggest_lat) == ("disagrees", "", None)
    assert client.get(f"/offices/{office.id}/place", headers=STEWARD).json()["suggestion"] is None


# ── 5. A town only, or a PO box: "Place it myself", nothing suggested ──────────────────────────────────────────


@pytest.mark.parametrize("street,reason", [("", "no_street"), ("PO Box 12", "po_box")])
def test_an_office_with_no_street_opens_at_its_towns_center_with_nothing_suggested(
        client, db_session, seeded, lookups_allowed, street, reason):
    office = _office(db_session, seeded["org"], "Town Only Example", street)
    _centered(db_session, seeded["org"], office)
    _turn_on(client)
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert all(office.provider_name not in str(f) for f in fake.files)
    place = client.get(f"/offices/{office.id}/place", headers=STEWARD).json()
    assert place["reason"] == reason and place["suggestion"] is None and place["can_place"] is True
    assert place["start"] == {"lat": CENTER_LAT, "lon": CENTER_LON, "near": "town"}
    resp = client.put(f"/offices/{office.id}/place", json={"lat": 43.08, "lon": -89.39}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"] == "person" and _point(db_session, office.id) == (43.08, -89.39)


def test_with_no_town_center_the_map_opens_on_the_whole_country(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Nowhere Example", "", town=None, state=None, zip5="")
    _turn_on(client)
    assert client.get(f"/offices/{office.id}/place", headers=STEWARD).json()["start"] is None


# ── 2. Placed by a person: kept on later runs; an address change lists it once ─────────────────────────────────


def test_using_the_match_places_it_as_a_persons_and_logs_it(client, db_session, near, seeded):
    resp = client.put(f"/offices/{near.id}/place", json={"use_suggestion": True}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "placed" and body["source"] == "person" and body["can_undo"] is True
    assert body["point"] == {"lat": NEAR_LAT, "lon": NEAR_LON} and body["suggestion"] is None
    row = _row(db_session, near.id)
    assert (row.source, row.suggest_address, row.suggest_lat) == ("person", "", None)
    cr = db_session.query(ChangeRequest).filter_by(office_id=near.id, change_type="direct_edit").one()
    assert cr.payload == {"place": "Placed at the Census Bureau's closest match"} and cr.status == "Applied"
    event = db_session.query(UsageEvent).filter_by(event_type="office.edited").one()
    assert event.details["fields"] == ["place"] and event.details["office_id"] == near.id
    history = client.get(f"/offices/{near.id}/history", headers=STEWARD).json()
    assert "Placed at the Census Bureau's closest match" in str(history)
    assert str(NEAR_LAT) not in str(history)


def test_a_persons_place_is_never_moved_by_a_later_run(client, db_session, near):
    client.put(f"/offices/{near.id}/place", json={"lat": 34.05, "lon": -118.25}, headers=STEWARD)
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=5))
    assert fake.files == [] and _point(db_session, near.id) == (34.05, -118.25)


def test_an_address_change_keeps_the_place_and_lists_it_once_to_check(client, db_session, near):
    client.put(f"/offices/{near.id}/place", json={"lat": 34.05, "lon": -118.25}, headers=STEWARD)
    db_session.get(Office, near.id).address_line = "700 W 5th St"
    db_session.commit()
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=5))
    assert fake.files == [] and _point(db_session, near.id) == (34.05, -118.25)
    state = client.get("/map/places", headers=MASTER).json()
    assert state["check"]["label"] == "Address changed: check its place"
    assert [o["id"] for o in state["check"]["offices"]] == [near.id] and state["check"]["count"] == 1
    assert all(near.id not in [o["id"] for o in g["offices"]] for g in state["reasons"])
    assert state["placed"] == 1
    # A second run lists it once still.
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=10))
    assert client.get("/map/places", headers=MASTER).json()["check"]["count"] == 1
    assert client.get(f"/offices/{near.id}/place", headers=STEWARD).json()["check_place"] is True
    resp = client.post(f"/offices/{near.id}/place/keep", headers=STEWARD)
    assert resp.status_code == 200 and resp.json()["check_place"] is False
    assert client.get("/map/places", headers=MASTER).json()["check"]["count"] == 0
    assert client.post(f"/offices/{near.id}/place/keep", headers=STEWARD).status_code == 409


# ── 3. Remove, undo, and who may ───────────────────────────────────────────────────────────────────────────────


def test_remove_from_the_map_then_undo(client, db_session, near):
    client.put(f"/offices/{near.id}/place", json={"lat": 34.05, "lon": -118.25}, headers=STEWARD)
    resp = client.delete(f"/offices/{near.id}/place", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["reason"] == "removed" and resp.json()["reason_label"] == "Taken off the map by hand"
    assert _point(db_session, near.id) == (None, None)
    # No later run puts it back by itself.
    fake = Fake(_near_match)
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=5))
    assert fake.files == [] and _point(db_session, near.id) == (None, None)
    resp = client.post(f"/offices/{near.id}/place/undo", headers=STEWARD)
    assert resp.status_code == 200 and resp.json()["source"] == "person"
    assert _point(db_session, near.id) == (34.05, -118.25)
    assert client.post(f"/offices/{near.id}/place/undo", headers=STEWARD).status_code == 409
    words = sorted(cr.payload["place"] for cr in db_session.query(ChangeRequest).filter_by(office_id=near.id))
    assert words == ["Placed on the map by hand", "Put back as it was", "Taken off the map"]


def test_undo_of_a_taken_match_brings_the_suggestion_back(client, db_session, near):
    client.put(f"/offices/{near.id}/place", json={"use_suggestion": True}, headers=STEWARD)
    body = client.post(f"/offices/{near.id}/place/undo", headers=STEWARD).json()
    assert body["status"] == "unplaced" and body["reason"] == "zip_differs"
    assert body["suggestion"]["address"] == "630 W 5th St, Los Angeles, CA 90013"
    assert _point(db_session, near.id) == (None, None)


@pytest.mark.parametrize("headers", [STAFF, LITE])
def test_only_those_who_change_an_address_directly_may_place(client, db_session, near, headers):
    place = client.get(f"/offices/{near.id}/place", headers=headers)
    assert place.status_code == 200 and place.json()["can_place"] is False
    for method, path, body in (("PUT", "place", {"use_suggestion": True}), ("DELETE", "place", None),
                               ("POST", "place/undo", None), ("POST", "place/keep", None)):
        resp = client.request(method, f"/offices/{near.id}/{path}", json=body, headers=headers)
        assert resp.status_code == 403, (method, path, resp.status_code)
    assert _point(db_session, near.id) == (None, None)


def test_the_master_settings_list_says_who_may_place(client, db_session, near):
    assert client.get("/map/places", headers=MASTER).json()["can_place"] is True


@pytest.mark.parametrize("body,status", [
    ({"lat": 91, "lon": 0}, 409),
    ({"lat": 34.0, "lon": -181}, 409),
    ({"lat": 34.0}, 422),
    ({}, 422),
    ({"lat": 34.0, "lon": -118.0, "name": "x"}, 422),
])
def test_a_place_must_be_on_the_map(client, db_session, near, body, status):
    assert client.put(f"/offices/{near.id}/place", json=body, headers=STEWARD).status_code == status
    assert _point(db_session, near.id) == (None, None)


def test_using_a_match_that_is_gone_is_refused(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "No Match Example", "1 Invented Way")
    _turn_on(client)
    resp = client.put(f"/offices/{office.id}/place", json={"use_suggestion": True}, headers=STEWARD)
    assert resp.status_code == 409 and "closest match" in resp.json()["detail"]


def test_with_the_map_off_every_place_route_is_a_404(client, db_session, seeded):
    office = _office(db_session, seeded["org"], "Map Off Example", "100 Main St")
    for headers in (MASTER, STEWARD, STAFF, LITE):
        assert client.get(f"/offices/{office.id}/place", headers=headers).status_code == 404
    assert client.put(f"/offices/{office.id}/place", json={"lat": 43.0, "lon": -89.0},
                      headers=MASTER).status_code == 404
    assert client.delete(f"/offices/{office.id}/place", headers=MASTER).status_code == 404
    assert _point(db_session, office.id) == (None, None)


def test_a_person_may_place_with_address_lookups_off(client, db_session, seeded):
    """The map on by the admin command, no lookups: a person still places by hand, and nothing is sent."""
    office = _office(db_session, seeded["org"], "Hand Only Example", "100 Main St")
    seeded["org"].map_view = True
    db_session.commit()
    resp = client.put(f"/offices/{office.id}/place", json={"lat": 43.07, "lon": -89.4}, headers=STEWARD)
    assert resp.status_code == 200 and resp.json()["source"] == "person"
    assert _row(db_session, office.id).source == "person"


def test_another_clinics_office_cannot_be_placed(client, db_session, tenant_pair, lookups_allowed):
    b = tenant_pair["b"]
    b_office = _office(db_session, b["org"], "Other Clinic Example", "100 Main St")
    for org in (tenant_pair["a"]["org"], b["org"]):
        db_session.get(Organization, org.id).map_view = True
    db_session.commit()
    assert client.get(f"/offices/{b_office.id}/place", headers=MASTER).status_code == 404
    assert client.put(f"/offices/{b_office.id}/place", json={"lat": 43.0, "lon": -89.0},
                      headers=MASTER).status_code == 404
    assert _point(db_session, b_office.id) == (None, None)
    assert db_session.get(OfficePoint, b_office.id) is None


# ── The revision keeps every row ───────────────────────────────────────────────────────────────────────────────


def test_revisions_0005_and_0006_keep_every_office_point_row(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    upto = list(migrations.REVISIONS).index("0004_office_points")
    with engine.begin() as conn:
        for rev in migrations.REVISIONS[:upto + 1]:
            migrations._module(rev).upgrade(conn)
            migrations.record(conn, rev)
        conn.execute(text("INSERT INTO organizations (id, name, slug, kind) VALUES ('o1', 'Invented', 'invented', "
                          "'tenant')"))
        # A bare engine leaves SQLite's foreign keys off: the row stands for an office without building one.
        conn.execute(text("INSERT INTO office_points (office_id, org_id, status, source, reason, address_key, "
                          "attempts) VALUES (7, 'o1', 'unplaced', '', 'disagrees', 'k', 0)"))
    assert migrations.upgrade(engine) == ["0005_office_place_suggestions", "0006_office_point_unreadable"]
    with engine.begin() as conn:
        row = conn.execute(text("SELECT reason, suggest_address, suggest_lat, check_place FROM office_points")).one()
        # The new reason is taken.
        conn.execute(text("INSERT INTO office_points (office_id, org_id, status, source, reason, address_key, "
                          "attempts) VALUES (8, 'o1', 'unplaced', '', 'unreadable', 'k', 0)"))
    assert tuple(row) == ("disagrees", "", None, 0)
