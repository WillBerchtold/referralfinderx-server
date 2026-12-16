"""The specialty links switch (`organizations.specialty_links`) changes only through the admin command.

No route writes it and no request body names it. `python -m app.admin org specialty-links` is a dry run by default,
records an `organization.specialty_links_switched` row in the clinic's Logs, and refuses a clinic it does not know.
The switch is what `/me` reports as `release1` and what the save paths read (`app/specialty_links.py`).
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import specialty_links
from app.admin import cli, org_specialty_links
from app.main import app
from app.models import Organization, Role, UsageEvent, User

from .conftest import auth_headers
from .test_tenant_isolation import tenant_pair  # noqa: F401  (the walk's own fixture, reused)

APP = Path(__file__).resolve().parent.parent / "app"


def _release1(client, email="owner@example.org"):
    resp = client.get("/me", headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    return resp.json().get("release1")


def test_no_route_writes_the_switch_and_no_request_names_it():
    writes = re.compile(r"\.specialty_links\s*=(?!=)|setattr\([^)]*[\"']specialty_links[\"']")
    writers = sorted(str(p.relative_to(APP)) for p in APP.rglob("*.py") if writes.search(p.read_text(encoding="utf-8")))
    assert writers == ["admin/org_specialty_links.py"], writers
    schemas = app.openapi()["components"]["schemas"]
    naming = sorted(name for name, schema in schemas.items()
                    if "specialty_links" in (schema.get("properties") or {}))
    assert naming == [], naming


def _master_logs(client, email="owner@example.org") -> list[dict]:
    resp = client.get("/logs", params={"event_type": org_specialty_links.EVENT}, headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"]


def test_the_switch_command_is_a_dry_run_by_default_and_records_what_it_changes(client, db_session, seeded):
    slug, org_id = seeded["org"].slug, seeded["org"].id
    dry = org_specialty_links.switch(db_session, slug, True, apply=False)
    assert (dry.was, dry.now, dry.applied) == (False, True, False) and "would be turned on" in dry.sentence()
    db_session.expire_all()
    assert db_session.get(Organization, org_id).specialty_links is False and _master_logs(client) == []
    assert not _release1(client) and specialty_links.save_paths_write_links(db_session, org_id) is False

    done = org_specialty_links.switch(db_session, slug, True, apply=True)
    assert done.applied and "now on" in done.sentence()
    assert _release1(client) is True and specialty_links.save_paths_write_links(db_session, org_id) is True
    rows = _master_logs(client)
    assert len(rows) == 1 and rows[0]["details"] == {"specialty_links": True, "was": False, "source": "admin_command"}
    system = db_session.get(User, rows[0]["user_id"])
    assert system.org_id == org_id and system.role != Role.owner

    again = org_specialty_links.switch(db_session, slug, True, apply=True)
    assert not again.applied and "already on" in again.sentence() and len(_master_logs(client)) == 1

    org_specialty_links.switch(db_session, slug, False, apply=True)
    assert not _release1(client)
    assert [r["details"]["specialty_links"] for r in _master_logs(client)] == [False, True]


def test_the_switch_never_reaches_another_clinic(client, db_session, tenant_pair):  # noqa: F811
    org_specialty_links.switch(db_session, tenant_pair["a"]["org"].slug, True, apply=True)
    assert not _release1(client, "owner@second-tenant.example.org")
    assert db_session.query(UsageEvent).filter_by(org_id=tenant_pair["b"]["org"].id,
                                                  event_type=org_specialty_links.EVENT).count() == 0


def _admin(url: str, *argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_org_specialty_links_command(tmp_path):
    url = f"sqlite:///{tmp_path / 'links.db'}"
    assert _admin(url, "db", "upgrade")[0] == 0
    engine = create_engine(url)
    try:
        with Session(engine) as db:
            db.add_all([Organization(name="Example Links Clinic", slug="links-clinic"),
                        Organization(name="Example Core", slug="example-core", kind="core")])
            db.commit()
        code, out, _ = _admin(url, "org", "specialty-links", "--org", "links-clinic", "on")
        assert code == 0 and "would be turned on" in out and "Dry run" in out
        code, out, _ = _admin(url, "org", "specialty-links", "--org", "links-clinic", "on", "--apply")
        assert code == 0 and "now on" in out and "Logs" in out
        with Session(engine) as db:
            assert db.query(Organization).filter_by(slug="links-clinic").one().specialty_links is True
            events = db.query(UsageEvent).filter_by(event_type=org_specialty_links.EVENT).all()
            assert len(events) == 1 and json.loads(json.dumps(events[0].details))["specialty_links"] is True
        for slug in ("no-such-clinic", "example-core"):
            code, _out, err = _admin(url, "org", "specialty-links", "--org", slug, "on", "--apply")
            assert code == cli.REFUSED and "There is no clinic" in err
    finally:
        engine.dispose()
