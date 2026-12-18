"""The clinic app's "Include closed" filter (`app/routers/offices.py` `_apply_filters`,
`app/filter_counts.py` `_chip_counts`).

An office marked closed stays closed, and "Include closed" surfaces it, in the office list AND the
chip count, whatever closed it.

- A steward-approved closure (closes today): hidden by default, listed with include_closed=true, counted by the chip.
- A scheduled closure, closed on its day by the hourly pass (signed by the clinic's engine account): the same.
- A source check: the only place in `app/` that sets an office's `is_closed` to true is
  `scheduled_closures.apply_closure`, so any new closure path shows up here first.

Synthetic data only; SQLite (the suite's `db_session`, foreign keys on).
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from app import filter_counts as fc
from app import scheduled_closures as sc
from app.engine_user import engine_user_id
from app.models import ChangeRequest, Office, OfficeClosure, Organization, UsageEvent

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
LITE = auth_headers("lite@example.org")
COUNTS = "/directory/filter-counts"


def _listed(client, headers, **params) -> dict[int, dict]:
    resp = client.get("/offices", params={"limit": 500, **params}, headers=headers)
    assert resp.status_code == 200, resp.text
    return {o["id"]: o for o in resp.json()}


def _chip(client, headers, **params) -> int:
    resp = client.get(COUNTS, params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["include_closed"]


def _close_request(client, office_id, closed_on=None):
    payload = {"reason": "Practice moving out of state"}
    if closed_on is not None:
        payload["closed_on"] = closed_on.isoformat()
    created = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": office_id, "payload": payload,
        "changes_summary": "Close office"}, headers=STAFF)
    assert created.status_code == 201, created.text
    approved = client.post(f"/change-requests/{created.json()['id']}/approve", json={}, headers=STEWARD)
    assert approved.status_code == 200, approved.text


def _assert_surfaced_only_with_include_closed(client, db_session, org_id, office_id):
    for headers in (LITE, STAFF):
        default = _listed(client, headers)
        assert office_id not in default
        wide = _listed(client, headers, include_closed="true")
        assert office_id in wide and wide[office_id]["is_closed"] is True
        # The chip counts exactly the closed offices the toggle adds, under both chip states.
        assert _chip(client, headers) == 1
        assert _chip(client, headers, include_closed="true") == 1
        assert set(wide) - set(default) == {office_id}
    assert fc.filter_counts(db_session, org_id)["include_closed"] == 1


def test_a_steward_approved_closure_is_hidden_by_default_and_surfaced_by_include_closed(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    assert office.id in _listed(client, LITE)
    assert _chip(client, LITE) == 0
    _close_request(client, office.id)
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True
    assert db_session.get(OfficeClosure, office.id) is not None
    _assert_surfaced_only_with_include_closed(client, db_session, seeded["org"].id, office.id)


def test_a_scheduled_closure_closed_by_the_engine_pass_is_surfaced_the_same_way(client, seeded, db_session):
    office = seeded["offices"]["cardio_cranston"]
    day = sc.today_eastern() + timedelta(days=1)
    _close_request(client, office.id, closed_on=day)
    db_session.expire_all()
    # Before the day: still open, listed by default, the chip adds nothing.
    assert db_session.get(Office, office.id).is_closed is False
    assert office.id in _listed(client, LITE)
    assert _chip(client, LITE) == 0
    # The hourly pass on the day closes it, signed by the clinic's engine account.
    db_session.expire_all()
    assert sc.apply_due(db_session, day)["closed"] == 1
    db_session.expire_all()
    assert db_session.get(Office, office.id).is_closed is True
    engine_id = engine_user_id(db_session, seeded["org"].id)
    applied = db_session.query(UsageEvent).filter_by(event_type=sc.APPLIED_EVENT).all()
    assert len(applied) == 1 and applied[0].user_id == engine_id
    _assert_surfaced_only_with_include_closed(client, db_session, seeded["org"].id, office.id)


def test_the_only_closing_write_in_app_is_apply_closure():
    """Every assignment of `is_closed` to true in `app/`: two. `scheduled_closures.apply_closure` (the
    approval's close-today branch and the hourly pass both call it), and the seed, which adds an office the
    source lists as closed already closed, with its closure row. A new closure path (a master or engine
    closure reaching clinics, say) must show up here, and must close through Include closed's own column."""
    root = Path(__file__).resolve().parents[1] / "app"
    code = re.compile(r"is_closed\s*=\s*True\b")                    # Python: attribute or keyword
    sql = re.compile(r"\bSET\s+is_closed\s*=\s*true\b", re.IGNORECASE)  # raw SQL
    hits = []
    for path in sorted(root.rglob("*.py")):
        for _n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if code.search(line) or sql.search(line):
                hits.append(f"{path.relative_to(root)}:{line.strip()}")
    assert hits == ["scheduled_closures.py:office.is_closed = True", "sources/seed.py:office.is_closed = True"], hits
