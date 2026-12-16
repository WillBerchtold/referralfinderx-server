"""Ceilings cap routes, found by walking `app.routes`, never a hand list.

Every `require_role(Role.steward)` route refuses a person granted Advanced
whose teams go up to Basic, with the "act as" message, and admits them on an
Advanced team; the same for the `require_role(Role.staff)` routes at a Lite
ceiling.

Every probe sends dummy path values and no body. A route's own role check
runs before its path and body are validated (FastAPI solves sub-dependencies
first), so a refused probe never reaches the route, and an admitted one stops
at a 404 or a 422 before it writes anything.
"""
import inspect

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.db import get_db
from app.models import Role
from route_audit import _endpoint_routes

from ._teams_helpers import add_member, headers, make_org, make_team, make_user, triage


def _min_roles(route) -> set:
    found = set()

    def walk(deps):
        for d in deps:
            call = d.call
            if getattr(call, "__qualname__", "") == "require_role.<locals>.dependency":
                found.add(inspect.getclosurevars(call).nonlocals["min_role"])
            walk(d.dependencies)

    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        walk(dependant.dependencies)
    return found


def _routes_needing(role):
    app = main_module.app
    out = []
    for route in _endpoint_routes(app.routes):
        if role in _min_roles(route):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                out.append((method, route.path))
    return sorted(set(out))


def _fill(path: str) -> str:
    import re
    return re.sub(r"\{[a-z_]+\}", "999999", path)


@pytest.fixture()
def client(monkeypatch, db_session, seeded):
    app = main_module.app

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.clear()


@pytest.fixture()
def people(db_session):
    org = make_org(db_session)
    triage(db_session, org)
    basic_team = make_team(db_session, org, "Front desk", "staff")
    advanced_team = make_team(db_session, org, "Referrals", "steward")
    lite_team = make_team(db_session, org, "Lobby", "lite")
    capped = make_user(db_session, org, "steward", display_name="Capped Advanced")
    free = make_user(db_session, org, "steward", display_name="Free Advanced")
    basic_at_lite = make_user(db_session, org, "staff", display_name="Basic at Lite")
    basic = make_user(db_session, org, "staff", display_name="Basic on Basic")
    add_member(db_session, basic_team, capped)
    add_member(db_session, advanced_team, free)
    add_member(db_session, lite_team, basic_at_lite)
    add_member(db_session, basic_team, basic)
    db_session.commit()
    return {"org": org, "capped": capped, "free": free, "basic_at_lite": basic_at_lite, "basic": basic,
            }


def _refused_by_role(resp) -> bool:
    return resp.status_code == 403 and "Needs " in str(resp.json().get("detail", ""))


def test_the_walk_finds_the_guarded_routes(client):
    """The walk finds at least the guarded routes known when this test was written."""
    steward = _routes_needing(Role.steward)
    staff = _routes_needing(Role.staff)
    # Floors, not exact counts: new routes may add more, never fewer.
    # 37 -> 34: the hide-by-delete insurance plan route and the two retired location writes were removed.
    assert len(steward) >= 34, steward
    assert len(staff) >= 11, staff


def test_every_steward_route_refuses_a_capped_advanced_and_admits_an_advanced_team(client, people):
    for method, path in _routes_needing(Role.steward):
        url = _fill(path)
        capped = client.request(method, url, headers=headers(people["capped"]))
        assert _refused_by_role(capped), (method, path, capped.status_code, capped.text[:200])
        detail = capped.json()["detail"]
        assert detail == "Needs Advanced. You act as Basic because your teams go up to Basic. Ask a Master.", detail
        free = client.request(method, url, headers=headers(people["free"]))
        assert not _refused_by_role(free), (method, path, free.status_code, free.text[:200])


def test_every_staff_route_refuses_basic_at_a_lite_ceiling_and_admits_a_basic_team(client, people):
    for method, path in _routes_needing(Role.staff):
        url = _fill(path)
        capped = client.request(method, url, headers=headers(people["basic_at_lite"]))
        assert _refused_by_role(capped), (method, path, capped.status_code, capped.text[:200])
        assert "You act as Lite because your teams go up to Lite" in capped.json()["detail"]
        ok = client.request(method, url, headers=headers(people["basic"]))
        assert not _refused_by_role(ok), (method, path, ok.status_code, ok.text[:200])


def test_raising_the_ceiling_restores_the_route_on_the_next_request(client, people, db_session):
    method, path = "GET", "/snapshots"
    assert (method, path) in _routes_needing(Role.steward)
    assert _refused_by_role(client.get(path, headers=headers(people["capped"])))
    from app.models import Team, TeamMember
    team_id = db_session.query(TeamMember).filter(TeamMember.user_id == people["capped"].id).one().team_id
    db_session.get(Team, team_id).ceiling = "steward"
    db_session.commit()
    assert not _refused_by_role(client.get(path, headers=headers(people["capped"])))
