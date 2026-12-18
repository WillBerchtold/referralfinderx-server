"""Scheduled closures on a real Postgres: two sessions running the hourly pass at once close each office once.

SQLite has one writer and ignores `FOR UPDATE SKIP LOCKED`, so tests/test_scheduled_closure.py proves the pass's
idempotence (a second run finds no row) but not the two-process case. Here, on Postgres: a session holding an
office's row makes the other skip it (SKIP LOCKED, never a wait and never a second closure), and two threads running
`apply_due` over the same due rows close every office exactly once, with one audit row each.

Runs only when RFX_TEST_PG_URL is set and classifies as a local Postgres (db_url_guard); refuses the master and
production. Builds a throwaway database from the models and drops it in a `finally`. Synthetic data only.

    RFX_TEST_PG_URL=postgresql://postgres@127.0.0.1:54317/postgres \\
        python -m pytest -q tests/test_scheduled_closure_pg.py
"""
from __future__ import annotations

import os
import secrets
import threading
from datetime import date, datetime, timezone

import pytest

from ._schema_template import create_schema

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")

pytestmark = pytest.mark.skipif(
    not RFX_TEST_PG_URL, reason="set RFX_TEST_PG_URL to a local Postgres server to run the two-session pass checks")

DAY = date(2026, 11, 15)
AT = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def pg():
    import db_url_guard
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    import app.models  # noqa: F401
    from app.db import Base

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused("RFX_TEST_PG_URL names the master or production; refused.")
    assert role == db_url_guard.LOCAL_POSTGRES
    name = f"rfx_sc_t{secrets.token_hex(4)}"
    admin = create_engine(RFX_TEST_PG_URL, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(make_url(RFX_TEST_PG_URL).set(database=name).render_as_string(hide_password=False))
        create_schema(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _seed(engine, offices: int, *, with_engine_user: bool) -> tuple[str, list[int]]:
    from sqlalchemy.orm import Session

    from app import engine_user
    from app.models import ChangeRequest, Office, OfficeScheduledClosure, Organization, Role, User

    with Session(engine) as s:
        org = Organization(name="Synthetic Community Health", slug=f"synthetic-{secrets.token_hex(3)}")
        s.add(org)
        s.flush()
        steward = User(org_id=org.id, username=f"steward-{secrets.token_hex(3)}", role=Role.steward)
        s.add(steward)
        s.flush()
        ids = []
        for i in range(offices):
            office = Office(org_id=org.id, provider_name=f"Synthetic Clinic {i}", specialty="Cardiology")
            s.add(office)
            s.flush()
            cr = ChangeRequest(org_id=org.id, submitted_by=steward.id, change_type="close_office",
                               office_id=office.id, status="Approved", processed_by=steward.id, processed_at=AT,
                               payload={"reason": "Practice moving", "closed_on": DAY.isoformat()})
            s.add(cr)
            s.flush()
            s.add(OfficeScheduledClosure(office_id=office.id, org_id=org.id, effective_on=DAY,
                                         change_request_id=cr.id, approved_by_id=steward.id, approved_at=AT))
            ids.append(office.id)
        if with_engine_user:
            engine_user.get_or_create(s, org.id)
        s.commit()
        return org.id, ids


def _state(engine, org_id):
    from sqlalchemy import text

    with engine.connect() as conn:
        closed = conn.execute(text("SELECT count(*) FROM offices WHERE org_id = :o AND is_closed"),
                              {"o": org_id}).scalar()
        closures = conn.execute(text("SELECT count(*) FROM office_closures c JOIN offices o ON o.id = c.office_id"
                                     " WHERE o.org_id = :o"), {"o": org_id}).scalar()
        rows = conn.execute(text("SELECT count(*) FROM office_scheduled_closures WHERE org_id = :o"),
                            {"o": org_id}).scalar()
        applied = conn.execute(text("SELECT count(*) FROM usage_events WHERE org_id = :o AND event_type ="
                                    " 'scheduled_closure.applied'"), {"o": org_id}).scalar()
        engines = conn.execute(text("SELECT count(*) FROM users WHERE org_id = :o AND username LIKE"
                                    " 'data-hygiene-engine-%'"), {"o": org_id}).scalar()
    return {"closed": closed, "closures": closures, "rows": rows, "applied": applied, "engine_users": engines}


def test_a_held_row_is_skipped_by_the_other_session_not_waited_on(pg):
    from sqlalchemy.orm import Session

    from app import scheduled_closures as sc

    org_id, (office_id,) = _seed(pg, 1, with_engine_user=True)
    holder, other = Session(pg), Session(pg)
    try:
        # The first session takes the office's row and closes it, but has not committed yet.
        assert sc._apply_one(holder, office_id, DAY, AT) == "closed"
        # The second runs a whole pass meanwhile: SKIP LOCKED, so it skips the office at once.
        counts = sc.apply_due(other, DAY, now=AT)
        assert counts == {"due": 1, "closed": 0, "dropped": 0, "skipped": 1, "failed": 0}
        holder.commit()
        # Once the first has committed, a pass finds nothing due.
        assert sc.apply_due(other, DAY, now=AT)["due"] == 0
    finally:
        holder.close()
        other.close()
    assert _state(pg, org_id) == {"closed": 1, "closures": 1, "rows": 0, "applied": 1, "engine_users": 1}


def test_two_passes_at_once_close_every_office_exactly_once(pg):
    from sqlalchemy.orm import Session

    from app import scheduled_closures as sc

    org_id, ids = _seed(pg, 12, with_engine_user=False)
    results, errors = [], []
    start = threading.Barrier(2)

    def run():
        db = Session(pg)
        try:
            start.wait()
            results.append(sc.apply_due(db, DAY, now=AT))
        except Exception as exc:  # pragma: no cover -- reported below
            errors.append(exc)
        finally:
            db.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    assert sum(r["closed"] for r in results) == len(ids)
    assert all(r["failed"] == 0 for r in results), results
    assert _state(pg, org_id) == {"closed": len(ids), "closures": len(ids), "rows": 0, "applied": len(ids),
                                  "engine_users": 1}


def test_the_history_end_lookup_filters_by_request_id_on_postgres(pg):
    """The page's end rows are read by `details ->> 'request_id'` on Postgres (the JSON column), only for its ids."""
    from sqlalchemy.orm import Session

    from app import scheduled_closures as sc
    from app.models import ChangeRequest, UsageEvent
    from app.routers.history import _schedule_ends

    org_id, (office_id,) = _seed(pg, 1, with_engine_user=True)
    with Session(pg) as s:
        cr = s.query(ChangeRequest).filter_by(org_id=org_id).one()
        cr.processed_at = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)  # approved before its day
        s.add_all([
            UsageEvent(org_id=org_id, event_type=sc.CANCELLED_EVENT,
                       details={"office_id": office_id, "request_id": cr.id, "closing_on": DAY.isoformat()}),
            UsageEvent(org_id=org_id, event_type=sc.APPLIED_EVENT,
                       details={"office_id": office_id, "request_id": "another-request", "closed_on": "2026-01-01"}),
        ])
        s.commit()
        assert _schedule_ends(s, org_id, [cr]) == {cr.id: "cancelled"}
