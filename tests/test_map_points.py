"""The map's schema (point columns, the map switch, the geocode cache) and GET /offices/points.

The pins route answers the directory's own question (GET /offices' filters, organization and sign-in)
in a smaller shape: [{id, lat, lon, address?, townCenter?}] for the filtered offices that have a point, in the list's
default order, with X-Total-Count equal to the list's (offices without a point included) and X-Unplaced-Count beside
it. Two data sets: the invented sample directory (`sample-data/`, 528 made-up offices with points, seeded through the
directory source, and its towns' Census centers) and the fictional 500-office `.example` org.
"""
from __future__ import annotations

import inspect
import os
import statistics
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from sqlalchemy import create_engine, text

from app import auth as auth_module
from app import migrations
from app.db import Base
from app.main import app
from app.migrations import unmapped
from app.models import Office

from ._minimal_insert import minimal_insert
from .conftest import auth_headers
from .map_points_fixture import load_sample, make_example_org, sample_records, sample_town_center

BACKEND = Path(__file__).resolve().parent.parent
POINTS = "/offices/points"
CACHE = "geocode_cache"


def _get(client, path, email, **params):
    query = urlencode(params, doseq=True)
    return client.get(f"{path}?{query}" if query else path, headers=auth_headers(email))


def _points(db, org_id):
    """{office id: (lat, lon)} for the organization's offices that have a point, read straight from the table."""
    rows = db.query(Office.id, Office.lat, Office.lon).filter(Office.org_id == org_id, Office.lat.isnot(None))
    return {r.id: (r.lat, r.lon) for r in rows}


@pytest.fixture()
def example(db_session, seeded):
    """The fictional 500-office organization, map on. 450 have a point; 20 are closed (10 of them with a point)."""
    return make_example_org(db_session)


@pytest.fixture()
def sample(db_session, seeded):
    """The invented sample directory in the seeded organization (2 offices of its own beside it), map on."""
    org = seeded["org"]
    org.map_view = True
    db_session.commit()
    return load_sample(db_session, org)


# What the sample file itself says: every count below is read from the data, never typed in.
SAMPLE_OFFICES = len(sample_records())
SAMPLE_PLACED = sum(1 for r in sample_records() if r.get("lat") is not None)


# ─── 1. The schema: the point columns, their checks and the cache, from the baseline ──────────────────────────


BAD_POINTS = ("lat = 91, lon = 0", "lat = 0, lon = 181", "lat = 41.8, lon = NULL")


def _baseline_engine(url):
    engine = create_engine(url)
    migrations.upgrade(engine)
    with engine.begin() as conn:
        minimal_insert(conn, "organizations", id="org-a", name="Synthetic A", slug="synthetic-a", kind="tenant")
        minimal_insert(conn, "offices", org_id="org-a", provider_name="Alder Cardiology", postal_code="")
    return engine


def _assert_points_checked(engine):
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM offices WHERE lat IS NOT NULL OR lon IS NOT NULL")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM organizations WHERE map_view")).scalar() == 0
        assert conn.execute(text(f"SELECT count(*) FROM {CACHE}")).scalar() == 0
    # A point off the globe, or half a point, is refused; so is a matched cache row with no point.
    for bad in BAD_POINTS:
        with pytest.raises(Exception):
            with engine.begin() as conn:
                conn.execute(text(f"UPDATE offices SET {bad} WHERE org_id = 'org-a'"))
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(text(f"INSERT INTO {CACHE} (key, match_status) VALUES ('1 test st', 'matched')"))
    with engine.begin() as conn:
        conn.execute(text(f"INSERT INTO {CACHE} (key, match_status) VALUES ('1 test st', 'no_match')"))
        conn.execute(text("UPDATE offices SET lat = 41.8, lon = -71.4 WHERE org_id = 'org-a'"))


def test_the_baseline_checks_every_point_sqlite(tmp_path):
    engine = _baseline_engine(f"sqlite:///{tmp_path}/points.db")
    try:
        _assert_points_checked(engine)
    finally:
        engine.dispose()


RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL", "")


@pytest.mark.skipif(not RFX_TEST_PG_URL, reason="set RFX_TEST_PG_URL to a loopback Postgres server to run the "
                                                "Postgres checks")
def test_the_baseline_checks_every_point_and_locks_the_cache_postgres():
    from sqlalchemy.engine import make_url

    url = make_url(RFX_TEST_PG_URL)
    assert url.host in ("127.0.0.1", "localhost"), "loopback Postgres only"
    name = f"rfx_map_points_{os.getpid()}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name}"))
        conn.execute(text(f"CREATE DATABASE {name}"))
    engine = _baseline_engine(url.set(database=name))
    try:
        _assert_points_checked(engine)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT relrowsecurity FROM pg_class WHERE relname = :t"),
                                {"t": CACHE}).scalar() is True
            assert conn.execute(text("SELECT count(*) FROM pg_policies WHERE tablename = :t"),
                                {"t": CACHE}).scalar() == 0
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {name}"))
        admin.dispose()


# ─── 2. Two organizations: each sees only its own pins ─────────────────────────────────────────────────────────


def test_two_orgs_each_see_only_their_own_pins(client, db_session, seeded, sample, example):
    a_org, b_org = seeded["org"], example["org"]
    a_pins = _get(client, POINTS, "staff@example.org")
    b_pins = _get(client, POINTS, example["users"]["staff"].email)
    assert a_pins.status_code == b_pins.status_code == 200, (a_pins.text, b_pins.text)
    a_ids = {p["id"] for p in a_pins.json()}
    b_ids = {p["id"] for p in b_pins.json()}
    assert sample["report"].added == SAMPLE_OFFICES
    # The list hides some kinds of office from referral search (the sample's primary care); the pins hide them too.
    shown = set(_list_ids(client, "staff@example.org")[1])
    assert a_ids == set(_points(db_session, a_org.id)) & shown == set(sample["placed"]) & shown
    assert 0 < len(a_ids) <= SAMPLE_PLACED
    open_b = {o.id for o in db_session.query(Office).filter(Office.org_id == b_org.id, Office.is_closed.is_(False),
                                                             Office.lat.isnot(None))}
    assert b_ids == open_b
    assert not a_ids & b_ids
    # Each point is the stored one, and the answer carries nothing else: the point, the street line and the town's
    # center, each of the caller's own offices.
    stored = _points(db_session, a_org.id)
    for pin in a_pins.json():
        assert set(pin) <= {"id", "lat", "lon", "address", "townCenter"}
        assert (pin["lat"], pin["lon"]) == pytest.approx(stored[pin["id"]])
    # The example organization's offices have no street and no town: the bare point.
    assert all(set(pin) == {"id", "lat", "lon"} for pin in b_pins.json())


# ─── 3. The pins' total is the list's total, and a filter moves both ──────────────────────────────────────────


def _list_ids(client, email, **params):
    resp = _get(client, "/offices", email, limit=1000, **params)
    assert resp.status_code == 200, resp.text
    return resp, [o["id"] for o in resp.json()]


@pytest.mark.parametrize("params", [
    {},
    {"specialty": "Cardiology"},
    {"specialty": "Neurology"},
    {"include_closed": "true"},
    {"specialty": "Cardiology", "include_closed": "true"},
    {"name": "Alder"},
    {"name": "Birchwood"},
    {"name": "no office has this name"},
    {"pedi_only": "true"},
    {"age_from_months": "24", "age_under_months": "60", "show_unknown": "false"},
], ids=["all", "cardiology", "neurology", "closed-too", "cardiology-closed-too", "name-unplaced", "name",
         "nothing", "child", "age-known-only"])
def test_the_pins_total_is_the_list_total_and_follows_the_filters(client, db_session, example, params):
    email = example["users"]["staff"].email
    placed = _points(db_session, example["org"].id)
    listed, list_ids = _list_ids(client, email, **params)
    pins = _get(client, POINTS, email, **params)
    assert pins.status_code == 200, pins.text
    assert pins.headers["X-Total-Count"] == listed.headers["X-Total-Count"]
    pin_ids = [p["id"] for p in pins.json()]
    # The list's offices that have a point, in the list's own (default) order.
    assert pin_ids == [i for i in list_ids if i in placed]
    assert int(pins.headers["X-Unplaced-Count"]) == len([i for i in list_ids if i not in placed])
    assert int(pins.headers["X-Total-Count"]) == len(pin_ids) + int(pins.headers["X-Unplaced-Count"])


def test_a_filter_change_moves_the_list_and_the_pins_together(client, example):
    email = example["users"]["staff"].email
    cardio_list, _ = _list_ids(client, email, specialty="Cardiology")
    neuro_list, _ = _list_ids(client, email, specialty="Neurology")
    cardio = _get(client, POINTS, email, specialty="Cardiology")
    neuro = _get(client, POINTS, email, specialty="Neurology")
    assert {p["id"] for p in cardio.json()}.isdisjoint({p["id"] for p in neuro.json()})
    # Endocrinology has closed offices with a point (25, 125, ...); they join the pins and the total together.
    endo = _get(client, POINTS, email, specialty="Endocrinology")
    closed_too = _get(client, POINTS, email, specialty="Endocrinology", include_closed="true")
    assert len(closed_too.json()) > len(endo.json())
    assert int(closed_too.headers["X-Total-Count"]) > int(endo.headers["X-Total-Count"])
    assert cardio.headers["X-Total-Count"] == cardio_list.headers["X-Total-Count"]
    assert neuro.headers["X-Total-Count"] == neuro_list.headers["X-Total-Count"]


def test_the_sample_total_counts_the_offices_without_a_point(client, sample):
    listed, list_ids = _list_ids(client, "staff@example.org")
    pins = _get(client, POINTS, "staff@example.org")
    shown = set(list_ids)
    # Every sample office has a point; the seeded organization's own two offices have none: counted, never pinned.
    assert len(sample["unplaced"]) == SAMPLE_OFFICES - SAMPLE_PLACED + 2
    assert int(pins.headers["X-Unplaced-Count"]) == len(shown & set(sample["unplaced"])) > 0
    assert pins.headers["X-Total-Count"] == listed.headers["X-Total-Count"] == str(len(shown))
    assert len(pins.json()) == len(shown & set(sample["placed"]))
    assert int(pins.headers["X-Total-Count"]) == len(pins.json()) + int(pins.headers["X-Unplaced-Count"])
    assert not {p["id"] for p in pins.json()} & set(sample["unplaced"])


def test_a_closed_office_never_pins_unless_the_list_shows_it(client, db_session, example):
    email = example["users"]["staff"].email
    closed = {o.id for o in db_session.query(Office).filter(Office.org_id == example["org"].id,
                                                             Office.is_closed.is_(True), Office.lat.isnot(None))}
    assert closed
    assert not closed & {p["id"] for p in _get(client, POINTS, email).json()}
    assert closed <= {p["id"] for p in _get(client, POINTS, email, include_closed="true").json()}


def test_the_pins_page_like_the_list_within_its_safety_ceiling(client, example):
    email = example["users"]["staff"].email
    whole = _get(client, POINTS, email).json()
    assert len(whole) == 440  # a map takes the whole filtered set in one call (up to the list's 1000 ceiling)
    first = _get(client, POINTS, email, limit=100, offset=0).json()
    second = _get(client, POINTS, email, limit=100, offset=100).json()
    assert [p["id"] for p in first + second] == [p["id"] for p in whole[:200]]
    assert _get(client, POINTS, email, limit=1001).status_code == 422
    assert _get(client, POINTS, email, limit=0).status_code == 422


# ─── 5. Who may see the directory may see the pins, and nobody else ───────────────────────────────────────────


@pytest.mark.parametrize("role", ["lite", "staff", "steward", "owner"])
def test_every_role_that_sees_the_directory_gets_the_pins(client, example, role):
    resp = _get(client, POINTS, example["users"][role].email)
    assert resp.status_code == 200 and len(resp.json()) == 440


def test_a_password_only_session_gets_no_pins_when_the_second_factor_is_required(client, example, monkeypatch):
    monkeypatch.setattr(auth_module, "MFA_ENFORCED", True)
    headers = {**auth_headers(example["users"]["staff"].email), "X-Dev-AAL": "aal1"}
    listed, pins = client.get("/offices", headers=headers), client.get(POINTS, headers=headers)
    assert listed.status_code == 403 and listed.json() == {"detail": "mfa_required"}
    assert (pins.status_code, pins.json()) == (listed.status_code, listed.json())


def test_no_account_gets_no_pins(client, example):
    assert client.get(POINTS).status_code == client.get("/offices").status_code
    assert client.get(POINTS).status_code in (401, 403)


# ─── 6. The map switch ────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["lite", "staff", "steward", "owner"])
def test_map_view_off_is_404_for_every_role(client, db_session, seeded, role):
    assert seeded["org"].map_view is False
    resp = _get(client, POINTS, f"{role}@example.org")
    assert resp.status_code == 404
    assert resp.json() == client.get("/no-such-route", headers=auth_headers(f"{role}@example.org")).json()
    assert _get(client, "/offices", f"{role}@example.org").status_code == 200  # the list is unchanged


@pytest.mark.parametrize("params", [
    {"bbox": "not,a,box"}, {"bbox": "x" * 201}, {"limit": 0}, {"limit": 5000}, {"offset": -1},
    {"search_field": "nonsense"}, {"locations": "town:not-a-geoid"},
], ids=lambda p: repr(p)[:40])
def test_map_view_off_is_404_before_any_parameter_is_checked(client, seeded, params):
    resp = _get(client, POINTS, "staff@example.org", **params)
    assert resp.status_code == 404 and resp.json() == {"detail": "Not Found"}, resp.text


def test_the_unplaced_count_is_readable_from_the_app(client, example):
    """A cross-origin fetch reads a response header only when CORS names it (app/main.py expose_headers)."""
    resp = client.get(POINTS, headers={**auth_headers(example["users"]["staff"].email),
                                        "Origin": "http://localhost:5173"})
    assert resp.status_code == 200
    exposed = {h.strip().lower() for h in resp.headers["access-control-expose-headers"].split(",")}
    assert {"x-unplaced-count", "x-total-count"} <= exposed


def test_me_carries_the_map_switch(client, db_session, seeded, example):
    assert client.get("/me", headers=auth_headers("staff@example.org")).json()["map_view"] is False
    assert client.get("/me", headers=auth_headers(example["users"]["staff"].email)).json()["map_view"] is True


# ─── 7. The box ───────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bbox", [
    "", "1,2,3", "1,2,3,4,5", "a,b,c,d", "-71.5,41.5,-71.0", "nan,41,-71,42", "-inf,41,-71,42",
    "-71,41,-72,42",        # west east of east
    "-72,42,-71,41",        # south north of north
    "-72,41,-72,42",        # no width
    "-181,41,-71,42", "-72,-91,-71,42", "-72,41,181,42", "-72,41,-71,91",
    "-72;41;-71;42", " -72,41,-71,42 x",
], ids=lambda b: repr(b))
def test_a_bad_box_is_422(client, example, bbox):
    resp = _get(client, POINTS, example["users"]["staff"].email, bbox=bbox)
    assert resp.status_code == 422, resp.text


def test_a_box_narrows_the_pins_and_leaves_the_totals(client, db_session, example):
    email = example["users"]["staff"].email
    box = (-71.5, 41.6, -71.1, 42.0)
    whole = _get(client, POINTS, email)
    inside = _get(client, POINTS, email, bbox=",".join(str(v) for v in box))
    assert inside.status_code == 200, inside.text
    west, south, east, north = box
    want = [p["id"] for p in whole.json() if west <= p["lon"] <= east and south <= p["lat"] <= north]
    assert 0 < len(want) < len(whole.json())
    assert [p["id"] for p in inside.json()] == want
    assert inside.headers["X-Total-Count"] == whole.headers["X-Total-Count"]
    assert inside.headers["X-Unplaced-Count"] == whole.headers["X-Unplaced-Count"]


def test_a_box_never_reaches_another_orgs_pin(client, db_session, sample, example):
    """The whole globe as the box, and a box around the other organization's pins: still only the caller's own."""
    a = {p["id"] for p in _get(client, POINTS, "staff@example.org", bbox="-180,-90,180,90").json()}
    assert a == {p["id"] for p in _get(client, POINTS, "staff@example.org").json()}
    assert a and a <= set(sample["placed"])
    west, south, east, north = (-71.9, 41.3, -70.9, 42.5)  # every example pin lies in this box
    assert _get(client, POINTS, "staff@example.org", bbox=f"{west},{south},{east},{north}").json() == []
    b_email = example["users"]["staff"].email
    b = {p["id"] for p in _get(client, POINTS, b_email, bbox="-180,-90,180,90").json()}
    assert b and not b & a
    # A box around the sample's Columbus offices, asked by the other organization: nothing.
    assert _get(client, POINTS, b_email, bbox="-83.2,39.8,-82.8,40.2").json() == []


# ─── 7b. What a pin carries: the street line and the town's center ────────────────────────────────────────────


def test_a_pin_carries_the_offices_street_line_and_its_towns_center(client, db_session, sample):
    pins = {p["id"]: p for p in _get(client, POINTS, "staff@example.org").json()}
    records = {r["ref"]: r for r in sample_records()}
    seeded_pins = {ref: oid for ref, oid in sample["by_ref"].items() if oid in pins}
    assert len(seeded_pins) == len(pins) - len(set(pins) - set(sample["by_ref"].values())) > 0
    for ref, office_id in seeded_pins.items():
        rec, pin = records[ref], pins[office_id]
        assert (pin["lat"], pin["lon"]) == pytest.approx((rec["lat"], rec["lon"]))
        assert pin["address"] == rec["street"]                 # the street line with its unit, as stored
        center = sample_town_center(rec)
        if center is None:
            assert "townCenter" not in pin
        else:
            assert pin["townCenter"] == pytest.approx({"lat": center["lat"], "lon": center["lon"]})


def test_a_pin_leaves_out_what_the_office_lacks(client, db_session, sample):
    from app.models import Town, TownCenter

    shown = {p["id"] for p in _get(client, POINTS, "staff@example.org").json()}
    office_id = next(i for i in sample["by_ref"].values() if i in shown)
    office = db_session.get(Office, office_id)
    office.address_line = "  "
    # Its town loses its center: the pin says nothing, never the middle of the results.
    town = db_session.get(Town, office.town_id)
    db_session.query(TownCenter).filter(TownCenter.state == town.state, TownCenter.name == town.name).delete()
    db_session.commit()
    pin = next(p for p in _get(client, POINTS, "staff@example.org").json() if p["id"] == office_id)
    assert set(pin) == {"id", "lat", "lon"}



# ─── 8. The route table, and the job's cache ──────────────────────────────────────────────────────────────────


def test_the_pins_route_is_guarded_like_the_list():
    from route_audit import _endpoint_routes, _guard_for

    routes = {(m, r.path): r for r in _endpoint_routes(app.routes) for m in r.methods}
    assert ("GET", POINTS) in routes, "GET /offices/points is not served"
    assert _guard_for(routes[("GET", POINTS)]) == _guard_for(routes[("GET", "/offices")]) == "require_verified_user"
    # Declared before /{office_id}, so "points" is never read as an office id.
    paths = [r.path for r in _endpoint_routes(app.routes) if r.path.startswith("/offices/")]
    assert paths.index(POINTS) < paths.index("/offices/{office_id}")


def test_the_geocode_cache_is_reachable_by_no_route():
    from route_audit import _endpoint_routes

    assert CACHE in unmapped.metadata.tables
    assert CACHE not in Base.metadata.tables, "the cache has a model, so an ORM read path"
    for route in _endpoint_routes(app.routes):
        source = Path(inspect.getsourcefile(route.endpoint)).read_text(encoding="utf-8")
        assert CACHE not in source, f"{route.path} lives in a module that names the cache"
    # No app module names it in code but its own table definition.
    naming = sorted(str(p.relative_to(BACKEND)) for p in (BACKEND / "app").rglob("*.py")
                    if CACHE in p.read_text(encoding="utf-8"))
    assert naming == ["app/migrations/unmapped.py"], naming


# ─── 9. Speed on the 500-office organization (recorded, not asserted) ─────────────────────────────────────────


def test_record_the_pins_query_time_on_500_offices(client, example):
    email = example["users"]["staff"].email
    _get(client, POINTS, email)  # warm
    timings = {}
    for label, path in (("pins", POINTS), ("list (limit 1000)", "/offices?limit=1000")):
        runs = []
        for _ in range(7):
            started = time.perf_counter()
            resp = client.get(path, headers=auth_headers(email))
            runs.append((time.perf_counter() - started) * 1000)
            assert resp.status_code == 200
        timings[label] = runs
    for label, runs in timings.items():
        print(f"\nMAP-POINTS-TIMING {label} on 500 offices (SQLite, TestClient): median "
              f"{statistics.median(runs):.1f} ms, min {min(runs):.1f} ms, max {max(runs):.1f} ms")
