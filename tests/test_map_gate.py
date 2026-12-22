"""The map switch (`organizations.map_view`) is enforced on the server.

1. With the switch off, GET /offices/points is a 404 for every role, a Master included, even when the clinic's
   offices have points and its towns have centers.
2. No other route carries an office's point or its town's center, but one office's own place read
   (GET /offices/{id}/place, map-gated the same way: tests/test_map_places_person.py). GET /offices/home, the box
   the search map opens on, is map-gated the same way and carries a box with a margin, never a point. Every read
   route of the walk
   (tests/test_tenant_isolation.py's tables) is called with the map ON, and no answer holds a `lat`, `lon` or
   `townCenter` key, or the points' own numbers, anywhere in its body (the Logs export included).
3. Only the admin command and a Master's own switch in Master settings (`PUT /map/switch`, app/map_places.py,
   tests/test_map_places.py) change it: no other code writes it, no request body names `map_view`, and
   `python -m app.admin org map` is a dry run by default, records an `organization.map_switched` row in the clinic's
   Logs, and refuses a clinic it does not know.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.admin import cli, org_map
from app.main import app
from app.models import Office, Organization, Role, Town, TownCenter, UsageEvent, User

from .conftest import auth_headers
from .test_tenant_isolation import (
    LIST_ROUTES,
    OBJECT_ROUTES,
    VALUE_ROUTES,
    _fill,
    tenant_pair,  # noqa: F401  (the walk's own fixture, reused)
)

APP = Path(__file__).resolve().parent.parent / "app"
POINTS = "/offices/points"
# One office's own place, for its page and the map a person places it on: 404 while the switch is off.
PLACE = "/offices/{office_id}/place"
# Where the search map opens (a box around the clinic's offices, never a point): 404 while the switch is off.
HOME = "/offices/home"
# Made-up numbers no other value of the fixture holds, so finding one in a body can only be a leaked point.
OFFICE_LAT, OFFICE_LON = 12.345678, -98.765432
CENTER_LAT, CENTER_LON = 23.456789, -87.654321
NUMBERS = ("12.345678", "98.765432", "23.456789", "87.654321")
FORBIDDEN_KEYS = {"lat", "lon", "townCenter", "town_center", "latitude", "longitude"}


def _place_everything(db, org: Organization) -> None:
    """Every office of `org` gets the made-up point and a town; every town of `org` gets a center."""
    town = db.query(Town).filter_by(org_id=org.id).first()
    if town is None:
        # One town name per organization: two centers of one name in one state would be ambiguous (no center).
        town = Town(org_id=org.id, name=f"Pointville {org.slug}", state="OH")
        db.add(town)
        db.flush()
    for office in db.query(Office).filter_by(org_id=org.id):
        office.lat, office.lon = OFFICE_LAT, OFFICE_LON
        office.town_id = office.town_id or town.id
        office.address_line = office.address_line or "100 Example Street, Suite 1"
    db.flush()
    have = {g for (g,) in db.query(TownCenter.geoid)}
    for t in db.query(Town).filter_by(org_id=org.id).order_by(Town.id):
        t.state = t.state or "OH"
        geoid = t.geoid or next(f"39{n:05d}" for n in range(90000, 99999) if f"39{n:05d}" not in have)
        if geoid not in have:
            db.add(TownCenter(geoid=geoid, state=t.state, name=t.name, lat=CENTER_LAT, lon=CENTER_LON))
            have.add(geoid)
    db.commit()


def _keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | set().union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value)) if value else set()
    return set()


def _assert_no_point(resp, what: str) -> None:
    for number in NUMBERS:
        assert number not in resp.text, f"{what} carries a point's number"
    try:
        body = resp.json()
    except ValueError:
        return
    leaked = _keys(body) & FORBIDDEN_KEYS
    assert not leaked, f"{what} carries {sorted(leaked)}"


@pytest.fixture()
def placed(db_session, tenant_pair):  # noqa: F811
    """The walk's two organizations, both with every office placed and every town centered; A's map ON."""
    for side in ("a", "b"):
        _place_everything(db_session, tenant_pair[side]["org"])
    tenant_pair["a"]["org"].map_view = True
    db_session.commit()
    return tenant_pair


# --- 1. the switch off: 404 for everyone -------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["lite", "staff", "steward", "owner"])
def test_with_the_switch_off_every_role_including_a_master_gets_404(client, db_session, placed, role):
    b_email = f"{role}@second-tenant.example.org"
    assert placed["b"]["org"].map_view is False
    for params in ({}, {"bbox": "-180,-90,180,90"}, {"limit": 0}, {"bbox": "nonsense"}):
        resp = client.get(POINTS, params=params, headers=auth_headers(b_email))
        assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"}), resp.text
    assert client.get("/me", headers=auth_headers(b_email)).json()["map_view"] is False
    # The same organization's switch on: the same account gets its own pins and town centers.
    placed["b"]["org"].map_view = True
    db_session.commit()
    pins = client.get(POINTS, headers=auth_headers(b_email))
    assert pins.status_code == 200 and pins.json()
    assert all(p["townCenter"] == pytest.approx({"lat": CENTER_LAT, "lon": CENTER_LON}) for p in pins.json())


def test_the_points_route_is_the_only_one_that_carries_points(client, placed):
    """The sanity half of the walk below: the data is there, and the points route shows it."""
    resp = client.get(POINTS, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200 and resp.json()
    assert {"lat", "lon", "townCenter", "address"} <= _keys(resp.json())
    assert "12.345678" in resp.text and "23.456789" in resp.text


# --- 2. no other route carries a point ---------------------------------------------------------------------------


READ_OBJECT_ROUTES = sorted(path for (method, path) in OBJECT_ROUTES if method == "GET")
READ_LIST_ROUTES = sorted(path for (method, path) in LIST_ROUTES if method == "GET" and path != POINTS)
READ_VALUE_ROUTES = sorted(path for (method, path) in VALUE_ROUTES if method == "GET")
# The vocabulary reads the tenancy walk allow-lists (they read the shipped vocabulary file and the shared reference
# lists, no clinic row), and the spreadsheet screen's opening read (counts, state codes and standard tag names only).
READ_OTHER_ROUTES = {"/vocabulary/library": {}, "/vocabulary/suggest": {"q": "Card", "kind": "specialty"},
                     "/vocabulary/standard": {"value": "Cardio", "kind": "specialty"}, "/list-import": {}}


def test_the_walk_covers_every_read_route_but_the_points_route():
    from route_audit import _endpoint_routes

    served = {r.path for r in _endpoint_routes(app.routes) if "GET" in r.methods
              and r.path not in ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc")}
    walked = set(READ_OBJECT_ROUTES) | set(READ_LIST_ROUTES) | set(READ_VALUE_ROUTES) | set(READ_OTHER_ROUTES)
    # The hosting check and the account itself (`/me`: its `map_view` is the switch, never a point) are read in
    # the tests above; a new read route fails this test until it is walked.
    assert served - walked == {"/health", "/me", POINTS, PLACE, HOME}, sorted(served - walked)


@pytest.mark.parametrize("role", ["lite", "staff", "steward", "owner"])
def test_the_opening_area_is_404_with_the_switch_off_and_a_box_never_a_point_with_it_on(client, db_session, placed,
                                                                                       role):
    b_email = f"{role}@second-tenant.example.org"
    resp = client.get(HOME, headers=auth_headers(b_email))
    assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})
    resp = client.get(HOME, headers=auth_headers(f"{role}@example.org"))
    assert resp.status_code == 200 and resp.json()["bounds"] is not None
    _assert_no_point(resp, "GET /offices/home")


@pytest.mark.parametrize("path", sorted(READ_OTHER_ROUTES))
def test_no_vocabulary_file_read_carries_a_point(client, placed, path):
    resp = client.get(path, params=READ_OTHER_ROUTES[path], headers=auth_headers("owner@example.org"))
    # The library answers 409 for a clinic that is not on the standard lists: a refusal, still checked.
    assert resp.status_code in (200, 409), resp.text[:300]
    _assert_no_point(resp, f"GET {path}")


def test_me_and_health_carry_no_point(client, placed):
    for path in ("/me", "/health"):
        _assert_no_point(client.get(path, headers=auth_headers("owner@example.org")), f"GET {path}")


@pytest.mark.parametrize("path", READ_OBJECT_ROUTES)
def test_no_object_read_carries_a_point(client, placed, path):
    bundle_key, _body = OBJECT_ROUTES[("GET", path)]
    resp = client.get(_fill(path, placed["a"][bundle_key].id), headers=auth_headers("owner@example.org"))
    assert resp.status_code != 404, resp.text[:300]
    _assert_no_point(resp, f"GET {path}")


@pytest.mark.parametrize("path", READ_LIST_ROUTES)
def test_no_list_read_carries_a_point(client, placed, path):
    spec = LIST_ROUTES[("GET", path)]
    params = spec(placed["b"]) if callable(spec) else spec
    resp = client.get(path, params=params, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text[:300]
    _assert_no_point(resp, f"GET {path}")


@pytest.mark.parametrize("path", READ_VALUE_ROUTES)
def test_no_vocabulary_read_carries_a_point(client, placed, db_session, path):
    office = db_session.query(Office).filter(Office.org_id == placed["a"]["org"].id, Office.specialty != "").first()
    value = office.specialty if path.startswith("/specialties") else (office.subspecialty or "Example")
    resp = client.get(_fill(path, value), headers=auth_headers("owner@example.org"))
    _assert_no_point(resp, f"GET {path}")


@pytest.mark.parametrize("path", ["/offices", "/offices/groups", "/directory/search"])
def test_no_list_read_carries_a_point_at_any_role_or_page_size(client, placed, path):
    for role in ("lite", "staff", "steward", "owner"):
        resp = client.get(path, params={"limit": 100}, headers=auth_headers(f"{role}@example.org"))
        assert resp.status_code == 200, resp.text[:300]
        _assert_no_point(resp, f"GET {path} as {role}")


@pytest.mark.parametrize("path", ["/logs/export", "/list-export"])
def test_no_export_carries_a_point(client, placed, path):
    resp = client.post(path, headers=auth_headers("owner@example.org"), json={})
    assert resp.status_code == 200, resp.text[:300]
    _assert_no_point(resp, f"POST {path}")


# --- 3. only the admin command changes the switch ----------------------------------------------------------------


def test_no_route_writes_the_switch_and_no_request_names_it():
    writes = re.compile(r"\.map_view\s*=(?!=)|setattr\([^)]*map_view")
    writers = sorted(str(p.relative_to(APP)) for p in APP.rglob("*.py") if writes.search(p.read_text(encoding="utf-8")))
    assert writers == ["admin/org_map.py", "map_places.py"], writers
    schemas = app.openapi()["components"]["schemas"]
    naming = sorted(name for name, schema in schemas.items() if "map_view" in (schema.get("properties") or {}))
    assert naming == ["MeOut"], naming


def _master_logs(client, email="owner@example.org") -> list[dict]:
    resp = client.get("/logs", params={"event_type": org_map.EVENT}, headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"]


def test_the_switch_command_is_a_dry_run_by_default_and_records_what_it_changes(client, db_session, seeded):
    slug = seeded["org"].slug
    dry = org_map.switch(db_session, slug, True, apply=False)
    assert (dry.was, dry.now, dry.applied) == (False, True, False) and "would be turned on" in dry.sentence()
    db_session.expire_all()
    assert db_session.get(Organization, seeded["org"].id).map_view is False and _master_logs(client) == []
    assert client.get(POINTS, headers=auth_headers("owner@example.org")).status_code == 404

    done = org_map.switch(db_session, slug, True, apply=True)
    assert done.applied and "now on" in done.sentence()
    assert client.get(POINTS, headers=auth_headers("owner@example.org")).status_code == 200
    rows = _master_logs(client)
    assert len(rows) == 1 and rows[0]["details"] == {"map_view": True, "was": False, "source": "admin_command"}
    system = db_session.get(User, rows[0]["user_id"])
    assert system.org_id == seeded["org"].id and system.role != Role.owner

    again = org_map.switch(db_session, slug, True, apply=True)
    assert not again.applied and "already on" in again.sentence() and len(_master_logs(client)) == 1

    org_map.switch(db_session, slug, False, apply=True)
    assert client.get(POINTS, headers=auth_headers("owner@example.org")).status_code == 404
    assert [r["details"]["map_view"] for r in _master_logs(client)] == [False, True]


def test_the_switch_never_reaches_another_clinic(client, db_session, tenant_pair):  # noqa: F811
    org_map.switch(db_session, tenant_pair["a"]["org"].slug, True, apply=True)
    assert client.get(POINTS, headers=auth_headers("owner@second-tenant.example.org")).status_code == 404
    assert db_session.query(UsageEvent).filter_by(org_id=tenant_pair["b"]["org"].id,
                                                  event_type=org_map.EVENT).count() == 0


def _admin(url: str, *argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_org_map_command(tmp_path):
    url = f"sqlite:///{tmp_path / 'map.db'}"
    assert _admin(url, "db", "upgrade")[0] == 0
    engine = create_engine(url)
    try:
        with Session(engine) as db:
            db.add_all([Organization(name="Example Map Clinic", slug="map-clinic"),
                        Organization(name="Example Core", slug="example-core", kind="core")])
            db.commit()
        code, out, _ = _admin(url, "org", "map", "--org", "map-clinic", "on")
        assert code == 0 and "would be turned on" in out and "Dry run" in out
        code, out, _ = _admin(url, "org", "map", "--org", "map-clinic", "on", "--apply")
        assert code == 0 and "now on" in out and "Logs" in out
        with Session(engine) as db:
            assert db.query(Organization).filter_by(slug="map-clinic").one().map_view is True
            events = db.query(UsageEvent).filter_by(event_type=org_map.EVENT).all()
            assert len(events) == 1 and json.loads(json.dumps(events[0].details))["map_view"] is True
        for slug in ("no-such-clinic", "example-core"):
            code, _out, err = _admin(url, "org", "map", "--org", slug, "on", "--apply")
            assert code == cli.REFUSED and "There is no clinic" in err
    finally:
        engine.dispose()
