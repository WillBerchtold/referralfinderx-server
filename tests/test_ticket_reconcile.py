"""Never lost: no ticket is stranded.

A seeded property test -- random steps (file, take, assign, reply, note, ask,
move, send up, resolve, reopen, withdraw; remove a member; lower a granted
role; demote a Master; disable, enable or delete a user; change a ceiling;
archive a team with and without a destination; change a route; a direct ORM
change standing in for a script) with N1 to N4 checked after every step --
plus the named cases: each reconcile trigger on a team's last worker, the
plain-Session script step, a holder deleted by a script, a reply on a
resolved ticket of an archived team, the lock order on the Postgres dialect,
and both interleavings of a move and a drop, and a take and a demotion, as ordered steps.

A full run is 500 runs of 40 steps. The suite runs
`RFX_TICKET_PROPERTY_RUNS` (default 40) to stay inside a short time budget;
set it to 500 for the full run.
"""
import os
import random
from datetime import datetime, timezone

import pytest
import ticket_integrity
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app import teams_access, ticket_flow
from app.models import Role, SupportTicket, Team, TeamMember, TicketEvent, TicketRoute, User

from ._teams_helpers import add_member, clinic, make_team, make_user, set_route

PROPERTY_RUNS = int(os.environ.get("RFX_TICKET_PROPERTY_RUNS", "40"))
PROPERTY_START = int(os.environ.get("RFX_TICKET_PROPERTY_START", "0"))
PROPERTY_STEPS = 40


def _problems(db, org):
    return ticket_integrity.check(db, org.id)["problems"]


def _file(db, who, category="data_problem", **kw):
    t = ticket_flow.file_ticket(db, org_id=who.org_id, raiser=who, category=category, subject="Wrong fax",
                                body="The fax bounces.", **kw)
    db.commit()
    return t


def _delete_user(db, target, actor):
    """`delete_user`'s own order (routers/users.py)."""
    org_id, target_id = target.org_id, target.id
    team_ids = ticket_flow.before_person_delete(db, target, actor=actor)
    db.delete(target)
    db.flush()
    ticket_flow.after_person_delete(db, org_id, target_id, team_ids, actor=actor)
    db.commit()


# --- the named cases -------------------------------------------------------------


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


def _prior_auth_ticket_held_by_luis(db, c):
    t = _file(db, c["dev"], category="prior_auth")
    ticket_flow.take(db, c["luis"], t.id)
    db.commit()
    assert t.team_id == c["prior_auth"].id
    return t


def _assert_moved_to_triage(db, c, t, reason):
    db.expire_all()
    t = db.get(SupportTicket, t.id)
    assert (t.team_id, t.status, t.assignee_id) == (c["triage"].id, "open", None)
    ev = db.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "moved").one()
    assert ev.to_value == reason
    assert db.get(TicketRoute, (c["org"].id, "prior_auth")).team_id == c["triage"].id
    assert _problems(db, c["org"]) == []


def test_member_removal_of_the_last_worker(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_team_change(db_session, c["prior_auth"], {"kind": "remove_member", "user_id": c["luis"].id,
                                                               "actor": c["maureen"]})
    db_session.commit()
    rel = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "released").one()
    assert (rel.to_value, rel.subject_user_id) == ("removed", c["luis"].id)
    _assert_moved_to_triage(db_session, c, t, "no_worker")


def test_disabling_the_last_worker(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_person_change(db_session, c["luis"], disabled=True, actor=c["maureen"])
    db_session.commit()
    _assert_moved_to_triage(db_session, c, t, "no_worker")


def test_deleting_the_last_worker(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    _delete_user(db_session, c["luis"], c["maureen"])
    _assert_moved_to_triage(db_session, c, t, "no_worker")
    rel = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "released").one()
    assert (rel.subject_user_id, rel.subject_user_name) == (None, "Luis")


def test_a_lower_granted_role_on_the_last_worker(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_person_change(db_session, c["luis"], role=Role.lite, actor=c["maureen"])
    db_session.commit()
    _assert_moved_to_triage(db_session, c, t, "no_worker")


def test_a_master_demotion_releases_what_they_held_clinic_wide(db_session, c):
    t = _file(db_session, c["dev"], category="bug")
    ticket_flow.take(db_session, c["mia"], t.id)
    db_session.commit()
    ticket_flow.apply_person_change(db_session, c["mia"], role=Role.staff, team_ids=[c["prior_auth"].id],
                                    actor=c["maureen"])
    db_session.commit()
    assert (t.status, t.assignee_id) == ("open", None)
    assert _problems(db_session, c["org"]) == []


def test_a_ceiling_change_to_lite(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_team_change(db_session, c["prior_auth"], {"kind": "ceiling", "ceiling": "lite",
                                                               "actor": c["maureen"]})
    db_session.commit()
    _assert_moved_to_triage(db_session, c, t, "no_worker")


def test_archiving_with_a_destination(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_team_change(db_session, c["prior_auth"], {"kind": "archive", "actor": c["maureen"],
                                                               "destination_team_id": c["referrals"].id})
    db_session.commit()
    db_session.expire_all()
    t = db_session.get(SupportTicket, t.id)
    assert (t.team_id, t.status) == (c["referrals"].id, "open")
    ev = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "moved").one()
    assert ev.to_value == "archived"
    assert _problems(db_session, c["org"]) == []


def test_a_routes_own_reason_stands_and_the_listener_adds_nothing(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    ticket_flow.apply_person_change(db_session, c["luis"], disabled=True, actor=c["maureen"])
    db_session.commit()
    events = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id).all()
    released = [e for e in events if e.type == "released"]
    assert len(released) == 1 and released[0].to_value == "disabled" and released[0].actor_kind == "person"
    assert [e for e in events if e.to_value == "system"] == []


def test_the_script_step_through_a_plain_session(db_session, c):
    """A plain `Session` (not SessionLocal) disables a team's last worker and
    commits: its open tickets move to Master triage with reason `system`, and
    a second commit writes nothing."""
    t = _file(db_session, c["dev"], category="prior_auth")
    script = Session(bind=db_session.get_bind())
    try:
        luis = script.get(User, c["luis"].id)
        luis.disabled_at = datetime.now(timezone.utc)
        script.commit()
        moved = script.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "moved").one()
        assert (moved.actor_kind, moved.to_value) == ("system", "no_worker")
        count = script.query(TicketEvent).count()
        script.commit()
        assert script.query(TicketEvent).count() == count
    finally:
        script.close()
    db_session.expire_all()
    assert db_session.get(SupportTicket, t.id).team_id == c["triage"].id
    assert _problems(db_session, c["org"]) == []


def test_a_holder_deleted_by_a_script_leaves_no_holderless_held_ticket(db_session, c):
    t = _prior_auth_ticket_held_by_luis(db_session, c)
    extra = make_user(db_session, c["org"], "staff")
    add_member(db_session, c["prior_auth"], extra)
    db_session.commit()
    script = Session(bind=db_session.get_bind())
    try:
        from sqlalchemy import update
        # The database's ON DELETE SET NULL (assignee_id), stood in for on SQLite.
        script.execute(update(SupportTicket.__table__).where(SupportTicket.__table__.c.id == t.id)
                       .values(assignee_id=None))
        for m in script.query(TeamMember).filter(TeamMember.user_id == c["luis"].id).all():
            script.delete(m)
        script.delete(script.get(User, c["luis"].id))
        script.commit()
    finally:
        script.close()
    db_session.expire_all()
    t = db_session.get(SupportTicket, t.id)
    assert (t.status, t.assignee_id) == ("open", None)
    assert _problems(db_session, c["org"]) == []


def test_a_reply_on_a_resolved_ticket_of_an_archived_team_lands_where_it_can_be_worked(db_session, c):
    t = _file(db_session, c["dev"], category="prior_auth")
    ticket_flow.resolve(db_session, c["luis"], t.id, "Done")
    db_session.commit()
    add_member(db_session, c["referrals"], c["luis"])
    db_session.commit()
    ticket_flow.apply_team_change(db_session, c["prior_auth"], {"kind": "archive", "actor": c["maureen"],
                                                               "destination_team_id": c["referrals"].id})
    db_session.commit()
    assert db_session.get(SupportTicket, t.id).team_id == c["prior_auth"].id  # resolved tickets stay
    ticket_flow.add_message(db_session, c["dev"], t.id, body="It came back.")
    db_session.commit()
    t = db_session.get(SupportTicket, t.id)
    assert t.team_id == c["referrals"].id and t.status == "open"
    assert _problems(db_session, c["org"]) == []


def test_a_waiting_tickets_raiser_disabled_moves_it_on(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["dev"], t.id, body="Which number?", ask_raiser=True)
    db_session.commit()
    ticket_flow.apply_person_change(db_session, c["rosa"], disabled=True, actor=c["maureen"])
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)
    assert db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id,
                                                TicketEvent.type == "raiser_gone").count() == 1


# --- locks (Postgres dialect) and their order -----------------------------------------


def test_each_lock_is_for_no_key_update_in_id_order():
    for model in (User, Team, SupportTicket):
        sql = str(ticket_flow.lock_stmt(model, ["b", "a"]).compile(dialect=postgresql.dialect()))
        assert "FOR NO KEY UPDATE" in sql, sql
        assert f"ORDER BY {model.__tablename__}.id" in sql, sql


def _trace_of(db, fn, *a, **kw):
    ticket_flow.reset_lock_trace(db)
    result = fn(*a, **kw)
    trace = list(db.info.get("ticket_lock_trace", []))
    violations = list(db.info.get("ticket_lock_violations", []))
    db.commit()
    return result, trace, violations


def _kinds(trace):
    order = [k for k, _ids in trace]
    return order


def test_users_before_teams_before_tickets_with_triage_whenever_a_write_may_route(db_session, c):
    t, trace, bad = _trace_of(db_session, ticket_flow.file_ticket, db_session, org_id=c["org"].id, raiser=c["rosa"],
                              category="data_problem", subject="s", body="b")
    assert bad == [] and _kinds(trace) == ["users", "teams"]
    assert c["triage"].id in dict(trace)["teams"]
    for fn, args in ((ticket_flow.take, (c["dev"], t.id)),
                     (ticket_flow.move, (c["priya"], t.id, c["prior_auth"].id)),
                     (ticket_flow.send_to_triage, (c["luis"], t.id, "needs_master_decision"))):
        _r, trace, bad = _trace_of(db_session, fn, db_session, *args)
        assert bad == [], (fn.__name__, bad)
        assert _kinds(trace) == ["users", "teams", "tickets"], (fn.__name__, trace)
        for _kind, ids in trace:
            assert list(ids) == sorted(ids)
        if fn is not ticket_flow.take:
            assert c["triage"].id in dict(trace)["teams"], fn.__name__
    _r, trace, bad = _trace_of(db_session, ticket_flow.apply_person_change, db_session, c["dev"],
                               disabled=True, actor=c["maureen"])
    assert bad == [] and _kinds(trace)[:2] == ["users", "teams"]
    assert c["triage"].id in dict(trace)["teams"]


# --- the two interleavings, as ordered steps ----------------------------------------------


def test_a_move_into_site_a_against_site_as_drop_to_lite(db_session, c):
    # Order 1: the move lands first; the drop's reconcile then moves it on.
    t = _file(db_session, c["rosa"])
    ticket_flow.move(db_session, c["priya"], t.id, c["site_a"].id)
    db_session.commit()
    ticket_flow.apply_team_change(db_session, c["site_a"], {"kind": "ceiling", "ceiling": "lite",
                                                           "actor": c["maureen"],
                                                           "destination_team_id": c["prior_auth"].id})
    db_session.commit()
    assert db_session.get(SupportTicket, t.id).team_id == c["prior_auth"].id
    assert _problems(db_session, c["org"]) == []


def test_a_move_that_waits_on_the_drop_answers_409(db_session, c, monkeypatch):
    # Order 2: the move read the target first, then waited on its lock while
    # the drop committed; under the lock it decides again and refuses.
    t = _file(db_session, c["rosa"])
    real = ticket_flow.lock_teams
    fired = []

    def drop_first(db, ids):
        if not fired:
            fired.append(1)
            ticket_flow.reset_lock_trace(db)
            ticket_flow.apply_team_change(db, c["site_a"], {"kind": "ceiling", "ceiling": "lite",
                                                           "actor": c["maureen"],
                                                           "destination_team_id": c["prior_auth"].id})
            db.commit()
        return real(db, ids)

    monkeypatch.setattr(ticket_flow, "lock_teams", drop_first)
    with pytest.raises(HTTPException) as exc:
        ticket_flow.move(db_session, c["priya"], t.id, c["site_a"].id)
    assert (exc.value.status_code, exc.value.detail) == (409, "No one on Site A front desk can answer tickets yet")
    db_session.rollback()
    assert _problems(db_session, c["org"]) == []


def test_a_masters_take_against_their_demotion(db_session, c, monkeypatch):
    # Order 1: the take commits first; the demotion's reconcile releases it.
    t = _file(db_session, c["dev"], category="bug")
    ticket_flow.take(db_session, c["mia"], t.id)
    db_session.commit()
    ticket_flow.apply_person_change(db_session, c["mia"], role=Role.staff, team_ids=[c["referrals"].id],
                                    actor=c["maureen"])
    db_session.commit()
    assert db_session.get(SupportTicket, t.id).assignee_id is None
    # Order 2: the take waits on the Master's users row while the demotion
    # commits, and is refused with 403 under the lock.
    t2 = _file(db_session, c["dev"], category="bug")
    real = ticket_flow.lock_users
    fired = []

    def demote_first(db, ids):
        if not fired and c["maureen"].id in ids:
            fired.append(1)
            ticket_flow.apply_person_change(db, c["maureen"], role=Role.staff, team_ids=[c["referrals"].id],
                                            actor=c["mia"])
            db.commit()
        return real(db, ids)

    monkeypatch.setattr(ticket_flow, "lock_users", demote_first)
    with pytest.raises(HTTPException) as exc:
        ticket_flow.take(db_session, c["maureen"], t2.id)
    assert exc.value.status_code == 403
    db_session.rollback()
    assert _problems(db_session, c["org"]) == []


# --- the property test ----------------------------------------------------------------------


def _step(db, rng, c, people, teams):
    org = c["org"]
    alive = [p for p in people if db.get(User, p.id) is not None]
    if not alive:
        return
    who = rng.choice(alive)
    tickets = db.query(SupportTicket).filter(SupportTicket.org_id == org.id).all()
    t = rng.choice(tickets) if tickets else None
    live_teams = [x for x in teams if x.archived_at is None]
    target = rng.choice(live_teams + [c["triage"]])
    op = rng.choice([
        "file", "file", "take", "assign", "reply", "note", "ask", "move", "send_up", "resolve", "reply",
        "withdraw", "remove_member", "add_member", "lower_role", "demote", "disable", "enable", "delete",
        "ceiling", "archive", "archive_to", "route", "script_disable", "script_ceiling",
    ])
    master = next((p for p in alive if teams_access.is_master(p) and p.disabled_at is None), None)
    try:
        if op == "file":
            if who.disabled_at is None:
                ticket_flow.file_ticket(db, org_id=org.id, raiser=who,
                                        category=rng.choice(["data_problem", "question", "prior_auth", "bug"]),
                                        subject="s", body="b",
                                        team_id=rng.choice([None, target.id]))
        elif t is None:
            return
        elif op == "take":
            ticket_flow.take(db, who, t.id)
        elif op == "assign":
            ticket_flow.assign(db, who, t.id, rng.choice(alive).id)
        elif op == "reply":
            ticket_flow.add_message(db, who, t.id, body="r")
        elif op == "note":
            ticket_flow.add_message(db, who, t.id, body="n", kind="note")
        elif op == "ask":
            ticket_flow.add_message(db, who, t.id, body="a", ask_raiser=True)
        elif op == "move":
            ticket_flow.move(db, who, t.id, target.id)
        elif op == "send_up":
            ticket_flow.send_to_triage(db, who, t.id, "needs_master_decision")
        elif op == "resolve":
            ticket_flow.resolve(db, who, t.id, "done")
        elif op == "withdraw":
            ticket_flow.withdraw(db, who, t.id)
        elif op == "remove_member":
            team = rng.choice(teams)
            members = db.query(TeamMember).filter(TeamMember.team_id == team.id).all()
            if members and master:
                ticket_flow.apply_team_change(db, team, {"kind": "remove_member",
                                                         "user_id": rng.choice(members).user_id, "actor": master})
        elif op == "add_member":
            team = rng.choice(live_teams) if live_teams else None
            if team is not None and master and db.get(TeamMember, (team.id, who.id)) is None:
                ticket_flow.apply_team_change(db, team, {"kind": "add_member", "user_id": who.id, "actor": master})
        elif op == "lower_role" and master and who.id != master.id:
            ticket_flow.apply_person_change(db, who, role=rng.choice([Role.lite, Role.staff]), actor=master)
        elif op == "demote" and master:
            others = [p for p in alive if teams_access.is_master(p) and p.id != master.id]
            if others and live_teams:
                ticket_flow.apply_person_change(db, others[0], role=Role.staff,
                                                team_ids=[rng.choice(live_teams).id], actor=master)
        elif op == "disable" and master and who.id != master.id:
            ticket_flow.apply_person_change(db, who, disabled=True, actor=master)
        elif op == "enable":
            ticket_flow.apply_person_change(db, who, disabled=False, actor=master)
        elif op == "delete" and master and who.id != master.id:
            _delete_user(db, who, master)
        elif op == "ceiling" and master:
            team = rng.choice(live_teams) if live_teams else None
            if team is not None:
                dest = rng.choice([None, target.id])
                ticket_flow.apply_team_change(db, team, {"kind": "ceiling", "actor": master,
                                                         "ceiling": rng.choice(["lite", "staff", "steward"]),
                                                         "destination_team_id": dest})
        elif op in ("archive", "archive_to") and master and live_teams:
            team = rng.choice(live_teams)
            dest = target.id if op == "archive_to" and target.id != team.id else None
            ticket_flow.apply_team_change(db, team, {"kind": "archive", "actor": master, "destination_team_id": dest})
        elif op == "route":
            if target.kind == "master_triage" or teams_access.can_work_tickets(db, target):
                set_route(db, org, rng.choice(["data_problem", "question", "prior_auth"]), target)
        elif op == "script_disable":
            if not teams_access.is_master(who) or len([p for p in alive if teams_access.is_master(p)]) > 1:
                who.disabled_at = datetime.now(timezone.utc)
        elif op == "script_ceiling" and live_teams:
            rng.choice(live_teams).ceiling = rng.choice(["lite", "staff", "steward"])
        db.commit()
        return True
    except HTTPException:
        db.rollback()
        return False


def _run(db, seed):
    rng = random.Random(seed)
    c = clinic(db, f"Synthetic Clinic P{seed}")
    people = [c[k] for k in ("maureen", "mia", "priya", "dev", "luis", "rosa", "ben", "ana")]
    teams = [c[k] for k in ("referrals", "prior_auth", "front", "site_a")]
    done = 0
    for step in range(PROPERTY_STEPS):
        done += bool(_step(db, rng, c, people, teams))
        problems = _problems(db, c["org"])
        assert problems == [], (seed, step, problems)
    return done


def test_never_lost_property(db_session):
    done = sum(_run(db_session, seed) for seed in range(PROPERTY_START, PROPERTY_START + PROPERTY_RUNS))
    # The walk has to do real work to prove anything: most steps land.
    assert done > PROPERTY_RUNS * PROPERTY_STEPS * 0.3, done
