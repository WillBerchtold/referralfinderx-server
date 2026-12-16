"""tools/api_fuzz_seed.py, the CI fuzz database builder: it refuses anything but a local
Postgres, and its tokens name the accounts it seeds."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import jwt
import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "api_fuzz_seed.py"


def _tool():
    spec = importlib.util.spec_from_file_location("api_fuzz_seed", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(*args, env):
    base = {"PATH": "/usr/bin:/bin"}
    return subprocess.run([sys.executable, str(TOOL), *args], env={**base, **env}, capture_output=True, text=True,
                          timeout=120)


def test_seed_refuses_anything_but_a_local_postgres():
    for url in ("sqlite:///x.db",
                # A remote, Supabase-shaped host that is not live: never a real project (tests/no_live.py).
                "postgresql://postgres:x@db.master-project.example.org:5432/postgres",
                "postgresql://postgres:x@example.com:5432/rfx"):
        done = _run("seed", env={"DATABASE_URL": url})
        assert done.returncode != 0
        assert "seeded" not in done.stdout


def test_a_token_names_the_seeded_account():
    done = _run("token", "owner@example.org", env={"SUPABASE_JWT_SECRET": "s" * 40})
    assert done.returncode == 0, done.stderr
    claims = jwt.decode(done.stdout.strip(), "s" * 40, algorithms=["HS256"], audience="authenticated")
    assert claims["sub"] == _tool().fixed_sub("owner@example.org")
    assert claims["email"] == "owner@example.org"
    assert claims["aal"] == "aal2"


def test_a_token_carries_the_session_claims_the_api_requires():
    # The API refuses a clinic token without `session_id` or `amr`; a fuzz token without them would reach
    # no clinic route at all.
    done = _run("token", "owner@example.org", env={"SUPABASE_JWT_SECRET": "s" * 40})
    claims = jwt.decode(done.stdout.strip(), "s" * 40, algorithms=["HS256"], audience="authenticated")
    assert claims["session_id"]
    assert {e["method"] for e in claims["amr"]} == {"password", "totp"}
    assert all(isinstance(e["timestamp"], int) for e in claims["amr"])
    # Different accounts are different sessions (one computer per person must not end another's).
    other = jwt.decode(_run("token", "staff@example.org", env={"SUPABASE_JWT_SECRET": "s" * 40}).stdout.strip(),
                       "s" * 40, algorithms=["HS256"], audience="authenticated")
    assert other["session_id"] != claims["session_id"]


def test_no_token_without_the_secret():
    done = _run("token", "owner@example.org", env={})
    assert done.returncode != 0
    assert done.stdout == ""


def test_the_fuzz_seed_builds_the_schema_the_api_boot_check_requires():
    """The fuzz database is built by the revisions a new installation runs, so the API's start-up check passes on it
    (a seed that built the tables some other way stopped the CI fuzz API from starting)."""
    import ast

    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    seed = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "seed")
    calls = {ast.unparse(n.func) for n in ast.walk(seed) if isinstance(n, ast.Call)}
    assert "migrations.upgrade" in calls
    assert not {c for c in calls if "create_all" in c or "subprocess" in c}, calls


@pytest.mark.skipif(not __import__("os").environ.get("RFX_TEST_PG_URL", "").strip(),
                    reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)")
def test_the_fuzz_seed_database_passes_the_boot_check_postgres():
    import os
    import uuid as _uuid

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from app import migrations

    admin_url = make_url(os.environ["RFX_TEST_PG_URL"].strip())
    name = f"rfx_fuzz_seed_{_uuid.uuid4().hex[:10]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        done = _run("seed", env={"DATABASE_URL": url})
        assert done.returncode == 0, done.stderr[-2000:]
        assert "seeded: 2 organizations" in done.stdout
        engine = create_engine(url)
        try:
            migrations.check_at_head(engine)
        finally:
            engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_each_pass_gives_the_owner_a_move_that_succeeds_and_leaves_every_acting_role_as_granted(db_session, seeded):
    """The fuzz seed's queues (queue_rows): Master triage at the coverage phase's first id and one working team, so
    POST /tickets/{ticket_id}/move reaches a 2xx for the owner on any walk; lite stays on no team."""
    from app import teams_access, ticket_flow
    from app.models import Role, SupportTicket, Team

    tool, org, users = _tool(), seeded["org"], seeded["users"]
    for _ in range(2):  # a second reset over the first changes nothing
        tool.queue_rows(db_session, org, users)
    db_session.commit()
    triage = ticket_flow.triage_team(db_session, org.id)
    team = db_session.get(Team, tool.fixed_team_id("a"))
    assert triage.id == tool.TRIAGE_ID and teams_access.can_work_tickets(db_session, team)
    assert {role: teams_access.acting_role(db_session, u) for role, u in users.items()} == \
        {role: Role(role) for role in users}

    moved, target = ticket_flow.move(db_session, users["owner"], tool.REACH_TICKET_ID, tool.TRIAGE_ID)
    assert (moved.team_id, target.id) == (triage.id, triage.id)
    other = SupportTicket(org_id=org.id, user_id=users["owner"].id, category="data_problem", subject="x",
                          status="open")
    db_session.add(other)
    db_session.flush()
    assert ticket_flow.move(db_session, users["owner"], other.id, team.id)[1].id == team.id
    db_session.commit()

    # A pass archives the team and resolves the ticket; the next reset puts both back.
    team.archived_at = team.updated_at
    db_session.get(SupportTicket, tool.REACH_TICKET_ID).status = "resolved"
    db_session.commit()
    tool.queue_rows(db_session, org, users)
    db_session.commit()
    ticket = db_session.get(SupportTicket, tool.REACH_TICKET_ID)
    assert (ticket.status, ticket.team_id, team.archived_at) == ("open", team.id, None)
    assert ticket_flow.move(db_session, users["owner"], ticket.id, triage.id)[1].id == triage.id


def test_each_organization_has_an_area_holding_a_filed_town_and_a_pass_that_deleted_it_gets_it_back(db_session, seeded):
    """The fuzz seed's area (area_rows): organization A's at id 0, the integer the coverage phase sends first, so
    PATCH and DELETE /catalog/areas/{area_id} reach a 2xx for the owner; another organization's too."""
    from app.models import Organization, Region, RegionTown, Town

    tool, org = _tool(), seeded["org"]
    other = Organization(name="Second Tenant", slug="second-tenant")
    db_session.add(other)
    db_session.flush()
    for _ in range(2):  # a second call over the first changes nothing
        tool.area_rows(db_session, org, region_id=0)
        tool.area_rows(db_session, other)
    db_session.commit()
    assert db_session.get(Region, 0).org_id == org.id
    for o in (org, other):
        area = db_session.query(Region).filter(Region.org_id == o.id, Region.name == tool.AREA_NAME).one()
        towns = [t for t in db_session.query(Town).join(RegionTown, RegionTown.town_id == Town.id)
                 .filter(RegionTown.region_id == area.id)]
        assert len(towns) == 1 and towns[0].org_id == o.id and towns[0].geoid

    # DELETE /catalog/areas/0 removes the area; the next reset puts it back at the same id.
    db_session.query(RegionTown).filter(RegionTown.region_id == 0).delete()
    db_session.delete(db_session.get(Region, 0))
    db_session.commit()
    tool.area_rows(db_session, org, region_id=0)
    db_session.commit()
    assert db_session.get(Region, 0).is_active and db_session.query(RegionTown).filter_by(region_id=0).count() == 1


def test_each_pass_gives_one_open_office_a_closing_day_to_cancel_and_a_cancelled_one_comes_back(db_session, seeded):
    from app.models import OfficeScheduledClosure

    closure_rows = _tool().closure_rows

    org, users = seeded["org"], seeded["users"]
    closure_rows(db_session, org, users)
    closure_rows(db_session, org, users)  # a second pass adds no second row
    rows = db_session.query(OfficeScheduledClosure).filter_by(org_id=org.id).all()
    assert len(rows) == 1 and rows[0].office_id == min(o.id for o in seeded["offices"].values())
    db_session.delete(rows[0])
    db_session.flush()
    closure_rows(db_session, org, users)
    assert db_session.query(OfficeScheduledClosure).filter_by(org_id=org.id).count() == 1
