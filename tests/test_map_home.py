"""Where the search map opens before any search (GET /offices/home, app/map_home.py): the area of the clinic's own
placed offices, far-off strays left out, with a little margin; nothing when none is placed; 404 while the map is
off (tests/test_map_gate.py)."""
from __future__ import annotations

import random

import pytest

from app.map_home import home_box
from app.models import Office, Organization

from .conftest import auth_headers
from .test_map_places import _office

MASTER = auth_headers("owner@example.org")
LITE = auth_headers("lite@example.org")

rng = random.Random(7)
# Invented points: around Milwaukee, across Wisconsin, and over the lower 48.
MILWAUKEE = [(43.04 + rng.uniform(-0.12, 0.12), -87.95 + rng.uniform(-0.12, 0.12)) for _ in range(40)]
WISCONSIN = [(rng.uniform(42.6, 46.5), rng.uniform(-92.5, -87.6)) for _ in range(60)]
MANY_STATES = [(rng.uniform(26.0, 48.0), rng.uniform(-122.0, -72.0)) for _ in range(120)]
MIAMI, LOS_ANGELES = (25.77, -80.19), (34.05, -118.25)


def _inside(box, point):
    (w, s), (e, n) = box
    return w <= point[1] <= e and s <= point[0] <= n


def test_a_trial_clinic_in_one_city_opens_on_that_city():
    box = home_box(MILWAUKEE)
    (w, s), (e, n) = box
    assert all(_inside(box, p) for p in MILWAUKEE)
    assert e - w < 0.5 and n - s < 0.5  # the metro, not the state


def test_a_few_far_off_offices_are_left_out():
    box = home_box(MILWAUKEE + [MIAMI])
    assert box == home_box(MILWAUKEE) and not _inside(box, MIAMI)
    state = home_box(WISCONSIN + [MIAMI, LOS_ANGELES])
    assert all(_inside(state, p) for p in WISCONSIN)
    assert not _inside(state, MIAMI) and not _inside(state, LOS_ANGELES)
    (w, s), (e, n) = state
    assert e - w < 7 and n - s < 5  # the state, not the country


def test_offices_in_many_states_open_on_all_of_them():
    box = home_box(MANY_STATES)
    assert all(_inside(box, p) for p in MANY_STATES)


def test_most_of_them_decides_where_they_lie_in_two_places():
    # Nine in ten in Milwaukee, the rest in Los Angeles: Milwaukee.
    box = home_box(MILWAUKEE[:36] + [LOS_ANGELES] * 4)
    assert not _inside(box, LOS_ANGELES)
    # Half and half: no place holds most of them, so the box holds both.
    both = home_box(MILWAUKEE[:20] + [LOS_ANGELES] * 20)
    assert _inside(both, LOS_ANGELES) and _inside(both, MILWAUKEE[0])


def test_a_little_margin_and_no_box_without_offices():
    (w, s), (e, n) = home_box([(43.07, -89.4)])
    assert w < -89.4 < e and s < 43.07 < n and e - w < 0.1
    assert home_box([]) is None
    assert home_box([(None, None)]) is None


def test_the_route_answers_the_box_of_the_callers_open_placed_offices(client, db_session, seeded):
    org = seeded["org"]
    org.map_view = True
    db_session.commit()
    assert client.get("/offices/home", headers=MASTER).json() == {"bounds": None}
    for n, (lat, lon) in enumerate(MILWAUKEE[:12]):
        _office(db_session, org, f"Home Example {n}", f"{100 + n} Main St", lat=lat, lon=lon)
    _office(db_session, org, "Far Example", "1 Ocean Dr", town="Miami", state="FL", zip5="33139",
            lat=MIAMI[0], lon=MIAMI[1])
    _office(db_session, org, "Closed Example", "2 Ocean Dr", town="Miami", state="FL", zip5="33139",
            lat=MIAMI[0] + 0.01, lon=MIAMI[1], is_closed=True)
    resp = client.get("/offices/home", headers=LITE)
    assert resp.status_code == 200
    (w, s), (e, n) = resp.json()["bounds"]
    assert all(w <= lon <= e and s <= lat <= n for lat, lon in MILWAUKEE[:12])
    assert not (w <= MIAMI[1] <= e)


def test_each_clinic_opens_on_its_own_offices(client, db_session, seeded):
    org = seeded["org"]
    other = Organization(name="Invented Other Clinic", slug="invented-other-clinic", map_view=True)
    db_session.add(other)
    db_session.flush()
    org.map_view = True
    db_session.commit()
    _office(db_session, org, "Ours", "100 Main St", lat=MILWAUKEE[0][0], lon=MILWAUKEE[0][1])
    db_session.add(Office(org_id=other.id, provider_name="Theirs", specialty="Cardiology", location="Miami",
                          address_line="1 Ocean Dr", postal_code="33139", phone="305-555-0100", fax="305-555-0101",
                          lat=MIAMI[0], lon=MIAMI[1]))
    db_session.commit()
    (w, s), (e, n) = client.get("/offices/home", headers=MASTER).json()["bounds"]
    assert w < MILWAUKEE[0][1] < e and not (w <= MIAMI[1] <= e)


@pytest.mark.parametrize("headers", [MASTER, LITE])
def test_off_the_map_the_route_does_not_exist(client, db_session, seeded, headers):
    assert client.get("/offices/home", headers=headers).status_code == 404


def test_offices_in_the_next_town_stay_in_view_only_far_ones_are_strays():
    madison = [(43.07, -89.40), (43.08, -89.38), (43.06, -89.42), (43.09, -89.35)]
    box = home_box(MILWAUKEE + madison + [MIAMI])
    assert all(_inside(box, p) for p in MILWAUKEE + madison)
    assert not _inside(box, MIAMI)
