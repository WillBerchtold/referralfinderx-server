"""Integrity errors on restore and on creating a user, at the SQLite level.

(a) POST /snapshots/{id}/restore: a catalog key the restore recreates, met because another
    restore or a catalog add landed at once, is a 409 the owner can retry, never a 500.
(b) POST /users: only the account's own unique keys are a 409; any other integrity error
    (a foreign key in the team writes, a NOT NULL) is a fault and raises.
The Postgres races are in tests/test_unique_clash_races_pg.py.
"""
import sqlite3

from sqlalchemy.exc import IntegrityError

from app import audit
from app.models import User
from app.routers import snapshots as snapshots_router

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")


def _integrity(message: str) -> IntegrityError:
    return IntegrityError("INSERT ...", {}, sqlite3.IntegrityError(message))


def _snapshot(db_session, seeded):
    from app.snapshots import create_snapshot

    snap = create_snapshot(db_session, seeded["org"].id, "manual", "before", seeded["users"]["owner"].id)
    db_session.commit()
    return snap


# -- (a) restore ---------------------------------------------------------------------------

def test_a_restore_meeting_a_catalog_key_is_409_and_keeps_nothing(client, db_session, seeded, monkeypatch):
    from app.models import Snapshot

    snap = _snapshot(db_session, seeded)
    before = db_session.query(Snapshot).count()

    def clash(*_a, **_k):
        raise _integrity("UNIQUE constraint failed: insurance_plans.org_id, insurance_plans.name")
    monkeypatch.setattr(snapshots_router, "restore_snapshot", clash)
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Another change landed during the restore. Try again."
    db_session.expire_all()
    assert db_session.query(Snapshot).count() == before        # the safety snapshot went with it


def test_a_restore_meeting_a_recreated_id_is_409(client, db_session, seeded, monkeypatch):
    snap = _snapshot(db_session, seeded)
    monkeypatch.setattr(snapshots_router, "restore_snapshot",
                        lambda *a, **k: (_ for _ in ()).throw(_integrity("UNIQUE constraint failed: insurance_plans.id")))
    assert client.post(f"/snapshots/{snap.id}/restore", headers=OWNER).status_code == 409


def test_any_other_integrity_error_in_a_restore_is_still_500(client, db_session, seeded, monkeypatch):
    snap = _snapshot(db_session, seeded)
    monkeypatch.setattr(snapshots_router, "restore_snapshot",
                        lambda *a, **k: (_ for _ in ()).throw(_integrity("FOREIGN KEY constraint failed")))
    assert client.post(f"/snapshots/{snap.id}/restore", headers=OWNER).status_code == 500


def test_restore_keys_cover_the_catalog_tables_it_rewrites():
    keys = set(snapshots_router.RESTORE_KEYS)
    assert {"uq_insurance_plan_org_name", "insurance_plans_pkey", "uq_custom_column_org_name",
            "uq_location_org_town", "uq_specialties_org_vocab_key", "uq_tags_org_type_name",
            "office_insurance_status_pkey", "uq_office_specialties_one_main"} <= keys
    assert not any(k.startswith(("users", "uq_users", "saved_filters")) for k in keys)


# -- (b) POST /users -------------------------------------------------------------------------

def test_a_foreign_key_failure_creating_a_user_is_not_blamed_on_a_name(client, db_session, seeded, monkeypatch):
    real = audit.record

    def fk_on_create(db, actor, event, **details):
        if event == "user.created":
            raise _integrity("FOREIGN KEY constraint failed")
        return real(db, actor, event, **details)
    monkeypatch.setattr(audit, "record", fk_on_create)
    resp = client.post("/users", json={"username": "karen3", "email": "karen3@example.org", "role": "staff"},
                       headers=OWNER)
    assert resp.status_code == 500, resp.text
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "karen3").first() is None


def test_a_username_race_creating_a_user_is_still_the_409(client, db_session, seeded, monkeypatch):
    real = audit.record

    def clash_on_create(db, actor, event, **details):
        if event == "user.created":
            raise _integrity("UNIQUE constraint failed: users.username")
        return real(db, actor, event, **details)
    monkeypatch.setattr(audit, "record", clash_on_create)
    resp = client.post("/users", json={"username": "karen4", "email": "karen4@example.org", "role": "staff"},
                       headers=OWNER)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "A user with username 'karen4' already exists"
