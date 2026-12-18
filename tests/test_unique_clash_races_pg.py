"""Unique-value races across the routes, on a real Postgres.

Two kinds of proof:

* Routes: two requests at once, the overlap forced -- every session the routes get sleeps
  0.4 s before it flushes one of the raced rows, so both requests are past their checks
  before either commits. Each answers what it answers one request at a time, never 500.
* Writers that insert in a savepoint (`unique_clash.insert_or_refind`): connection A
  writes the row and holds it uncommitted; B runs the writer (its check cannot see A's
  row), waits on A's key; A commits; B's insert meets the key, its savepoint is undone
  and it answers with A's row -- and B's own transaction carries on.

Skipped unless RFX_TEST_PG_DSN names a scratch Postgres database (tests only; each test
builds its own schema there and drops it afterwards). No network otherwise.
"""
import os
import threading
import time
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from ._schema_template import create_schema

pytestmark = pytest.mark.pg

DSN = os.environ.get("RFX_TEST_PG_DSN", "").strip()
SKIP = pytest.mark.skipif(not DSN, reason="RFX_TEST_PG_DSN is not set: these races need a real Postgres")


@pytest.fixture()
def pg():
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker

    from app.db import Base, get_db
    from app.main import app

    schema = f"fa3s_{uuid.uuid4().hex[:10]}"
    admin = create_engine(DSN)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(DSN, connect_args={"options": f"-c search_path={schema}"}, pool_size=8)
    slow = {"models": ()}
    try:
        create_schema(engine)
        make = sessionmaker(bind=engine)

        def slow_flush(session, _ctx, _instances):
            if slow["models"] and any(isinstance(o, slow["models"])
                                      for o in list(session.new) + list(session.dirty)):
                time.sleep(0.4)

        def override():
            session = make()
            event.listen(session, "before_flush", slow_flush)
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override
        yield SimpleNamespace(client=TestClient(app), make=make, engine=engine, slow=slow)
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _at_once(*calls):
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, call):
        barrier.wait(timeout=10)
        out[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return out


def _codes(*responses):
    return sorted(r.status_code for r in responses)


def _h(user):
    return {"X-Dev-User-Email": user.email}


def _clinic(pg):
    """tests/_teams_helpers.py's clinic (teams, people, routes), built on the Postgres schema."""
    from ._teams_helpers import clinic

    with pg.make() as db:
        c = clinic(db)
        out = {k: SimpleNamespace(id=v.id, email=getattr(v, "email", None)) for k, v in c.items()}
    return out


def _behind_a_held_row(pg, hold, run):
    """`hold(db_a)` adds A's clashing row (flushed, uncommitted); `run(db_b)` runs B's
    writer in a thread; once B waits on A's key, A commits. Returns B's answer and B's
    session state after (B commits)."""
    from sqlalchemy import text

    a = pg.make()
    b = pg.make()
    result = {}
    try:
        hold(a)
        a.flush()
        b_pid = b.execute(text("SELECT pg_backend_pid()")).scalar()

        def run_b():
            try:
                result["value"] = run(b)
                b.commit()
                result["ok"] = True
            except Exception as exc:  # noqa: BLE001 -- reported by the assertion below
                result["error"] = exc
                b.rollback()
        thread = threading.Thread(target=run_b)
        thread.start()
        with pg.engine.connect() as watch:
            for _ in range(100):
                if watch.execute(text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid "
                                      "AND wait_event_type = 'Lock'"), {"pid": b_pid}).scalar():
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("B never waited on A's row")
        a.commit()
        thread.join(timeout=30)
        assert result.get("ok"), result.get("error")
        return result["value"]
    finally:
        a.close()
        b.close()


# -- the mapping on real Postgres errors ------------------------------------------------------

@SKIP
def test_postgres_names_map_and_nothing_else_does(pg):
    from sqlalchemy.exc import IntegrityError

    from app.models import Organization, Role, User
    from app.unique_clash import is_unique_violation

    with pg.make() as db:
        org = Organization(name="Map Fictional", slug="map-fictional")
        db.add(org)
        db.flush()
        db.add(User(org_id=org.id, username="same", email="a@map.example.org", role=Role.staff))
        db.commit()
        db.add(User(org_id=org.id, username="same", email="b@map.example.org", role=Role.staff))
        with pytest.raises(IntegrityError) as dup:
            db.flush()
        db.rollback()
        assert is_unique_violation(dup.value, ("uq_users_username", "users_username_key"))
        assert not is_unique_violation(dup.value, "users_email_key")
        db.add(User(org_id="no-such-org", username="other", email="c@map.example.org", role=Role.staff))
        with pytest.raises(IntegrityError) as fk:
            db.flush()
        db.rollback()
        assert not is_unique_violation(fk.value, ("uq_users_username", "users_username_key"))


# -- writers that insert in a savepoint -----------------------------------------------------

@SKIP
def test_a_specialty_created_at_once_is_found_not_500(pg):
    from app import normalize_office
    from app.models import Organization, Specialty

    with pg.make() as db:
        org = Organization(name="Spec Fictional", slug="spec-fictional")
        db.add(org)
        db.commit()
        org_id = org.id

    def hold(a):
        a.add(Specialty(org_id=org_id, name="Cardiology", vocab_key="specialty:cardiology"))

    def run(b):
        row = normalize_office._key_or_create_specialty(b, org_id, "specialty:cardiology", "Cardiology")
        b.query(Specialty).count()          # B's transaction is still usable
        return row.id

    found = _behind_a_held_row(pg, hold, run)
    with pg.make() as db:
        rows = db.query(Specialty).filter(Specialty.org_id == org_id).all()
        assert [r.id for r in rows] == [found]


@SKIP
def test_a_tag_resolved_with_create_at_once_is_found_not_500(pg):
    from app import clinic_tags, vocabulary
    from app.models import Organization, Tag

    hit = next(h for h in vocabulary.lookup_token("Echocardiography")
               if not h.reserved and h.kind in vocabulary.TOKEN_KINDS)
    with pg.make() as db:
        org = Organization(name="Tag Fictional", slug="tag-fictional")
        db.add(org)
        db.commit()
        org_id = org.id

    def hold(a):
        a.add(Tag(org_id=org_id, name=hit.canonical, tag_type=hit.kind, vocab_key=hit.key,
                  abbreviation=hit.abbreviation or ""))

    found = _behind_a_held_row(pg, hold, lambda b: clinic_tags.resolve_token(b, org_id, "Echocardiography",
                                                                              create=True).id)
    with pg.make() as db:
        assert [t.id for t in db.query(Tag).filter(Tag.org_id == org_id).all()] == [found]


@SKIP
def test_a_town_mapping_is_never_written_now(pg):
    """ensure_location_mapping writes nothing, so there is no race left to
    settle; the town race moved to geo_write.find_or_make_town (tests/test_geo_write_pg.py)."""
    from app.models import LocationMapping, Organization
    from app.new_values import ensure_location_mapping

    with pg.make() as db:
        org = Organization(name="Town Fictional", slug="town-fictional")
        db.add(org)
        db.commit()
        assert ensure_location_mapping(db, org.id, {"location": "Quayside", "region": "Harbour County"}) is None
        db.commit()
        assert db.query(LocationMapping).filter(LocationMapping.org_id == org.id).count() == 0


# -- routes, two at once --------------------------------------------------------------------

@SKIP
def test_two_ticket_route_saves_for_a_new_category_at_once_both_save(pg):
    from app.models import TicketRoute

    c = _clinic(pg)
    with pg.make() as db:
        db.query(TicketRoute).filter(TicketRoute.org_id == c["org"].id, TicketRoute.category == "question").delete()
        db.commit()
    pg.slow["models"] = (TicketRoute,)
    a, b = _at_once(
        lambda: pg.client.put("/ticket-routes", json={"question": c["prior_auth"].id}, headers=_h(c["maureen"])),
        lambda: pg.client.put("/ticket-routes", json={"question": c["referrals"].id}, headers=_h(c["maureen"])),
    )
    assert _codes(a, b) == [200, 200], (a.text, b.text)


@SKIP
def test_two_adds_of_one_member_at_once_both_answer_the_member(pg):
    from app.models import TeamMember

    c = _clinic(pg)
    pg.slow["models"] = (TeamMember,)
    path = f"/teams/{c['prior_auth'].id}/members/{c['dev'].id}"
    a, b = _at_once(lambda: pg.client.put(path, json={}, headers=_h(c["maureen"])),
                    lambda: pg.client.put(path, json={}, headers=_h(c["maureen"])))
    assert _codes(a, b) == [200, 200], (a.text, b.text)
    with pg.make() as db:
        assert db.query(TeamMember).filter(TeamMember.team_id == c["prior_auth"].id,
                                           TeamMember.user_id == c["dev"].id).count() == 1


@SKIP
def test_two_team_sets_of_one_person_at_once_both_save(pg):
    from app.models import TeamMember

    c = _clinic(pg)
    pg.slow["models"] = (TeamMember,)
    body = {"team_ids": [c["referrals"].id, c["prior_auth"].id]}
    a, b = _at_once(lambda: pg.client.patch(f"/users/{c['dev'].id}", json=body, headers=_h(c["maureen"])),
                    lambda: pg.client.patch(f"/users/{c['dev'].id}", json=body, headers=_h(c["maureen"])))
    assert _codes(a, b) == [200, 200], (a.text, b.text)


@SKIP
def test_two_renames_to_one_username_with_a_role_at_once_are_200_and_409(pg):
    from app.models import User

    c = _clinic(pg)
    pg.slow["models"] = (User,)
    a, b = _at_once(
        lambda: pg.client.patch(f"/users/{c['dev'].id}", json={"username": "same-name", "role": "steward"},
                                headers=_h(c["maureen"])),
        lambda: pg.client.patch(f"/users/{c['luis'].id}", json={"username": "same-name", "role": "steward"},
                                headers=_h(c["maureen"])),
    )
    assert _codes(a, b) == [200, 409], (a.text, b.text)
    loser = a if a.status_code == 409 else b
    assert loser.json()["detail"] == "A user with username 'same-name' already exists"


def _office_org(pg):
    from app.models import ChangeRequest, InsurancePlan, Office, Organization, Role, User

    with pg.make() as db:
        org = Organization(name="Approve Fictional", slug="approve-fictional")
        db.add(org)
        db.flush()
        steward = User(org_id=org.id, username="ap-steward", email="steward@approve.example.org",
                       auth_email="steward@approve.example.org", role=Role.steward)
        staff = User(org_id=org.id, username="ap-staff", email="staff@approve.example.org",
                     auth_email="staff@approve.example.org", role=Role.staff)
        office = Office(org_id=org.id, provider_name="Quay Cardiology", specialty="Cardiology",
                        location="Quayside", region="Harbour County")
        db.add_all([steward, staff, office, InsurancePlan(org_id=org.id, name="Acme Fictional"),
                    InsurancePlan(org_id=org.id, name="Bay Fictional")])
        db.flush()
        cr = ChangeRequest(org_id=org.id, submitted_by=staff.id, change_type="update", office_id=office.id,
                           payload={"phone": "262-555-0177"}, changes_summary="phone", status="Pending")
        db.add(cr)
        db.commit()
        return SimpleNamespace(org_id=org.id, office_id=office.id, cr_id=cr.id,
                               steward=SimpleNamespace(email=steward.email), staff=SimpleNamespace(email=staff.email))


@SKIP
def test_two_approvals_of_one_request_at_once_are_both_200_and_apply_once(pg):
    from app.models import ChangeRequest, Office

    o = _office_org(pg)
    pg.slow["models"] = (ChangeRequest, Office)
    path = f"/change-requests/{o.cr_id}/approve"
    a, b = _at_once(lambda: pg.client.post(path, json={}, headers=_h(o.steward)),
                    lambda: pg.client.post(path, json={}, headers=_h(o.steward)))
    assert _codes(a, b) == [200, 200], (a.text, b.text)
    with pg.make() as db:
        assert db.get(ChangeRequest, o.cr_id).status == "Approved"


@SKIP
def test_two_direct_edits_of_one_offices_plans_at_once_both_save(pg):
    from app.models import Office, OfficeInsuranceStatus

    o = _office_org(pg)
    pg.slow["models"] = (Office, OfficeInsuranceStatus)
    path = f"/offices/{o.office_id}"
    a, b = _at_once(
        lambda: pg.client.patch(path, json={"insurance": {"Acme Fictional": "accepted"}}, headers=_h(o.steward)),
        lambda: pg.client.patch(path, json={"insurance": {"Acme Fictional": "declined"}}, headers=_h(o.steward)),
    )
    assert _codes(a, b) == [200, 200], (a.text, b.text)




# -- restore and the redeem's grant ---------------------------------------

@SKIP
def test_two_restores_of_one_snapshot_at_once_never_500(pg):
    from app.models import InsuranceNode, InsurancePlan, Organization, Role, User
    from app.snapshots import create_snapshot

    with pg.make() as db:
        org = Organization(name="Restore Fictional", slug="restore-fictional")
        db.add(org)
        # A restore re-creates only plans on the standard
        # list (else PRE_LIST_UNDO, 409 for both), so the fictional plans are lines of a fictional insurer.
        db.add(InsuranceNode(id="rs-fictional", level="insurer", name="Restore Fictional Insurer",
                             insurer="Restore Fictional Insurer", kind="carrier", states=["WI"]))
        db.flush()
        db.add_all([InsuranceNode(id=f"rs-fictional-{i}", parent_id="rs-fictional", level="line",
                                  name=f"Plan Fictional {i}", insurer="Restore Fictional Insurer", line="Commercial",
                                  kind="carrier", states=["WI"]) for i in range(3)])
        db.flush()
        owner = User(org_id=org.id, username="rs-owner", email="owner@restore.example.org",
                     auth_email="owner@restore.example.org", role=Role.owner)
        plans = [InsurancePlan(org_id=org.id, name=f"Plan Fictional {i}", insurance_node_id=f"rs-fictional-{i}")
                 for i in range(3)]
        db.add_all([owner, *plans])
        db.flush()
        snap = create_snapshot(db, org.id, "manual", "before", owner.id)
        db.commit()
        snap_id, org_id = snap.id, org.id
        db.query(InsurancePlan).filter(InsurancePlan.org_id == org_id).delete()   # the restore recreates them
        db.commit()
    pg.slow["models"] = (InsurancePlan,)
    who = SimpleNamespace(email="owner@restore.example.org")
    path = f"/snapshots/{snap_id}/restore"
    a, b = _at_once(lambda: pg.client.post(path, headers=_h(who)), lambda: pg.client.post(path, headers=_h(who)))
    codes = _codes(a, b)
    assert 500 not in codes and 200 in codes and set(codes) <= {200, 409}, (a.text, b.text)
    for r in (a, b):
        if r.status_code == 409:
            assert r.json()["detail"] == "Another change landed during the restore. Try again."
    with pg.make() as db:
        assert db.query(InsurancePlan).filter(InsurancePlan.org_id == org_id).count() == 3
