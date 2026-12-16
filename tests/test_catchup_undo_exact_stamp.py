"""The held-clinic catch-up's undo puts every touched row back byte for byte,
updated_at included, even when the catch-up lands in the same second as the
row's own stamp and the undo runs in a later second.

Without this, a comparison of offices.updated_at could differ by one second (19:34:41 vs 19:34:42): when the ledger's
before and after stamps are equal, the undo's `setattr(row, "updated_at",
before)` sets an equal value, the ORM drops it from the UPDATE, and the
column's `onupdate=func.now()` then stamps the undo's own second.

The clock here is pinned so the second boundary is crossed on every run,
not by chance. Fictional fixture data only.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import ColumnDefault

import backfill_specialty_links as B
from app.models import DirectoryGroup, Office, Organization, Practice, Provider, Specialty

T0 = datetime(2026, 10, 12, 9, 0, 0)


@pytest.fixture()
def clock(monkeypatch):
    """Every stamped table's `onupdate` reads this clock instead of the
    database's now(), so a test decides which second each write lands in."""
    now = {"t": T0}
    for model in (Office, Practice, Provider):
        col = model.__table__.c.updated_at
        assert col.onupdate is not None, f"{model.__tablename__}.updated_at has no onupdate"
        tick = ColumnDefault(lambda: now["t"], for_update=True)
        tick.column = col
        monkeypatch.setattr(col, "onupdate", tick)
    return now


def _snapshot(db):
    db.expire_all()
    out = {}
    for model in (Office, Practice, Provider):
        cols = [c.key for c in model.__table__.columns]
        out[model.__tablename__] = sorted(
            repr([getattr(r, c) for c in cols]) for r in db.query(model).all())
    return out


def test_undo_restores_a_stamp_the_catch_up_wrote_in_the_same_second(db_session, tmp_path, clock):
    db = db_session
    org = Organization(name="Fixture Same Second Clinic", slug="fixture-same-second-clinic", specialty_links=False)
    db.add(org)
    db.flush()
    db.add(Specialty(org_id=org.id, name="Cardiology"))
    combined = Specialty(org_id=org.id, name="Hematology and Oncology")
    db.add(combined)
    db.flush()
    office = Office(org_id=org.id, provider_name="Fixture Same Second Office",
                    specialty="Cardiology", location="Fixture Town")
    group = DirectoryGroup(org_id=org.id, name="Fixture Same Second Group")
    db.add_all([office, group])
    db.flush()
    practice = Practice(org_id=org.id, group_id=group.id, name="Fixture Same Second Practice",
                        specialty_id=combined.id)
    person = Provider(org_id=org.id, full_name="Fixture Same Second Person",
                      specialty_id=combined.id)
    db.add_all([practice, person])
    db.flush()
    for row in (office, practice, person):
        row.updated_at = T0
    db.commit()
    original = _snapshot(db)

    # The catch-up runs in the rows' own second: ledger before == after.
    ledger_file = tmp_path / "ledger.json"
    B.backfill_db(db, org_id=org.id, include_held=True, execute=True,
                  ledger_path=str(ledger_file), out=lambda ln: None)
    ledger = json.loads(ledger_file.read_text())
    stamped = [c for c in ledger["changes"] if "updated_at" in c["before"]]
    assert {c["table"] for c in stamped} == {"offices", "practices", "providers"}
    assert all(c["before"]["updated_at"] == c["after"]["updated_at"] == T0.isoformat()
               for c in stamped)
    assert _snapshot(db) != original  # the links and main columns moved

    # The undo runs one second later.
    clock["t"] = T0 + timedelta(seconds=1)
    B.undo_db(db, ledger, execute=True, out=lambda ln: None)
    assert _snapshot(db) == original
