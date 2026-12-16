"""Notifications for tickets and teams."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app import phi_sweep, ticket_flow
from app.models import Notification, SupportTicket, TicketMessage, User
from app.notifications import TICKET_PAYLOAD_KEYS, create_notification

from ._teams_helpers import add_member, clinic, headers, make_team, make_user

FORBIDDEN = {"subject", "body", "note", "team_name", "actor_name", "name", "badge", "mark"}


def _file(db, who, category="data_problem", **kw):
    t = ticket_flow.file_ticket(db, org_id=who.org_id, raiser=who, category=category, subject="Wrong fax",
                                body="The fax bounces.", **kw)
    db.commit()
    return t


def _rows(db, user, type_=None):
    q = db.query(Notification).filter(Notification.user_id == user.id)
    if type_:
        q = q.filter(Notification.type == type_)
    return q.order_by(Notification.id).all()


def _exercise(db, c, client=None):
    """Every ticket and team type, written once. (The training nudge route is gone.)"""
    t = _file(db, c["rosa"])                                          # ticket_new
    ticket_flow.add_message(db, c["dev"], t.id, body="On it")          # ticket_reply (takes)
    db.commit()
    ticket_flow.assign(db, c["priya"], t.id, c["ana"].id)              # ticket_assigned
    db.commit()
    ticket_flow.add_message(db, c["ana"], t.id, body="Which?", ask_raiser=True)  # ticket_status_changed
    db.commit()
    ticket_flow.move(db, c["priya"], t.id, c["prior_auth"].id)         # ticket_moved_in
    db.commit()
    ticket_flow.send_to_triage(db, c["luis"], t.id, "needs_master_decision")  # ticket_escalated
    db.commit()
    return t


def test_every_payload_stays_inside_its_allow_list(db_session, client):
    c = clinic(db_session)
    _exercise(db_session, c, client)
    token = client.get(f"/teams/{c['site_a'].id}/ceiling-preview", params={"ceiling": "steward"},
                       headers=headers(c["maureen"])).json()["preview_token"]
    assert client.patch(f"/teams/{c['site_a'].id}", json={"ceiling": "steward", "preview_token": token},
                        headers=headers(c["maureen"])).status_code == 200   # team_access_changed
    rows = db_session.query(Notification).filter(Notification.type.in_(list(TICKET_PAYLOAD_KEYS))).all()
    # `training_nudge` stays on the allow-list (app/notifications.py) but nothing writes it.
    assert {r.type for r in rows} == set(TICKET_PAYLOAD_KEYS) - {"training_nudge"}
    for r in rows:
        assert set(r.payload) <= TICKET_PAYLOAD_KEYS[r.type], (r.type, r.payload)
        assert not (set(r.payload) & FORBIDDEN), (r.type, r.payload)
        assert "Wrong fax" not in str(r.payload) and "Referrals" not in str(r.payload)


def test_create_notification_refuses_a_key_off_the_list(db_session, seeded):
    with pytest.raises(ValueError):
        create_notification(db_session, seeded["users"]["staff"].id, "ticket_new",
                            {"ticket_id": "x", "subject": "a copy"})


def test_the_bell_resolves_names_when_read(client, db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ticket_flow.move(db_session, c["priya"], t.id, c["prior_auth"].id)
    db_session.commit()
    body = client.get("/notifications", headers=headers(c["luis"])).json()
    moved = next(n for n in body if n["type"] == "ticket_moved_in")
    assert moved["payload"]["team_name"] == "Prior auth"
    assert moved["payload"]["actor_name"] == "Priya"
    stored = _rows(db_session, c["luis"], "ticket_moved_in")[0].payload
    assert "team_name" not in stored and "actor_name" not in stored
    # A cleared team name comes back as ''; so does a deleted actor.
    c["prior_auth"].name = ""
    db_session.commit()
    from tests.test_ticket_reconcile import _delete_user
    _delete_user(db_session, c["priya"], c["maureen"])
    moved = next(n for n in client.get("/notifications", headers=headers(c["luis"])).json()
                 if n["type"] == "ticket_moved_in")
    assert moved["payload"]["team_name"] == "" and moved["payload"]["actor_name"] == ""


def test_the_bell_looks_names_up_once_per_page(client, db_session):
    c = clinic(db_session)
    for _ in range(4):
        _file(db_session, c["rosa"])
    seen = []
    engine = db_session.get_bind()

    def listen(conn, cursor, statement, *args):
        if "FROM teams" in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", listen)
    try:
        assert len(client.get("/notifications", headers=headers(c["priya"])).json()) == 4
    finally:
        event.remove(engine, "before_cursor_execute", listen)
    assert len([s for s in seen if "teams.id IN" in s]) == 1


def test_nobody_is_told_of_their_own_action_or_about_what_they_cannot_open(db_session):
    c = clinic(db_session)
    t = _file(db_session, c["priya"])   # the lead files into her own queue
    assert _rows(db_session, c["priya"], "ticket_new") == []
    ticket_flow.move(db_session, c["priya"], t.id, c["prior_auth"].id)
    db_session.commit()
    # Dev lost sight of it with the move: nothing about it reaches him.
    ticket_flow.add_message(db_session, c["luis"], t.id, body="Hello")
    db_session.commit()
    assert [n for n in _rows(db_session, c["dev"]) if n.payload.get("ticket_id") == t.id] == []


def test_a_disabled_person_or_the_support_identity_gets_nothing(db_session):
    c = clinic(db_session)
    c["priya"].disabled_at = datetime.now(timezone.utc)
    db_session.commit()
    _file(db_session, c["rosa"])
    assert _rows(db_session, c["priya"]) == []
    assert _rows(db_session, c["dev"], "ticket_new") != []  # the lead is gone: workers hear


def test_the_raisers_reply_reaches_the_holder(db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="Any news?")
    db_session.commit()
    assert [n.payload["actor_id"] for n in _rows(db_session, c["dev"], "ticket_reply")] == [c["rosa"].id]


def test_a_take_or_a_move_dismisses_the_stale_new_rows(db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ticket_flow.move(db_session, c["priya"], t.id, c["prior_auth"].id)
    db_session.commit()
    assert all(n.dismissed_at is not None for n in _rows(db_session, c["priya"], "ticket_new"))
    ticket_flow.take(db_session, c["luis"], t.id)
    db_session.commit()
    assert all(n.dismissed_at is not None for n in _rows(db_session, c["luis"], "ticket_moved_in"))


def test_a_leadless_all_staff_is_quiet_and_any_other_leadless_team_is_not(db_session):
    c = clinic(db_session)
    all_staff = make_team(db_session, c["org"], "All staff", "steward", kind="all_staff")
    worker = make_user(db_session, c["org"], "staff")
    add_member(db_session, all_staff, worker)
    db_session.commit()
    _file(db_session, c["rosa"], team_id=all_staff.id)
    assert _rows(db_session, worker, "ticket_new")[0].payload.get("quiet") is True
    _file(db_session, c["rosa"], category="prior_auth")
    assert "quiet" not in _rows(db_session, c["luis"], "ticket_new")[0].payload


def test_folding_keys_are_present(db_session):
    c = clinic(db_session)
    _file(db_session, c["rosa"])
    _file(db_session, c["rosa"])
    rows = _rows(db_session, c["priya"], "ticket_new")
    assert len(rows) == 2 and {r.payload["team_id"] for r in rows} == {c["referrals"].id}


def test_dismiss_many_and_seen_touch_only_the_callers_rows(client, db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["dev"], t.id, body="On it")
    db_session.commit()
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="Thanks")   # a live row for Dev
    db_session.commit()
    rosa_rows = _rows(db_session, c["rosa"])
    dev_rows = _rows(db_session, c["dev"])
    assert dev_rows and all(r.dismissed_at is None for r in dev_rows)
    resp = client.post("/notifications/dismiss-many", json={"ids": [r.id for r in rosa_rows + dev_rows]},
                       headers=headers(c["rosa"]))
    assert resp.status_code == 200
    assert {n["id"] for n in resp.json()} == {r.id for r in rosa_rows}
    db_session.expire_all()
    assert all(r.dismissed_at is not None for r in _rows(db_session, c["rosa"]))
    assert all(r.dismissed_at is None for r in _rows(db_session, c["dev"]))
    assert client.post("/notifications/dismiss-many", json={"ids": list(range(101))},
                       headers=headers(c["rosa"])).status_code == 422
    assert client.post(f"/tickets/{t.id}/seen", headers=headers(c["dev"])).status_code == 204
    db_session.expire_all()
    assert all(r.dismissed_at is not None for r in _rows(db_session, c["dev"]))
    assert client.post(f"/tickets/{t.id}/seen", headers=headers(c["luis"])).status_code == 404


def test_the_bell_pages_with_before_id_inside_30_days(client, db_session):
    c = clinic(db_session)
    old = Notification(user_id=c["rosa"].id, type="ticket_reply", payload={"ticket_id": "x"},
                       created_at=datetime.now(timezone.utc) - timedelta(days=40))
    db_session.add(old)
    for i in range(5):
        db_session.add(Notification(user_id=c["rosa"].id, type="ticket_reply", payload={"ticket_id": f"t{i}"}))
    db_session.commit()
    first = client.get("/notifications", params={"include_dismissed": True, "since_days": 30, "limit": 3},
                       headers=headers(c["rosa"])).json()
    assert len(first) == 3
    second = client.get("/notifications", params={"include_dismissed": True, "since_days": 30, "limit": 3,
                                                  "before_id": first[-1]["id"]}, headers=headers(c["rosa"])).json()
    assert len(second) == 2 and old.id not in {n["id"] for n in first + second}
    assert client.get("/notifications", params={"since_days": 31}, headers=headers(c["rosa"])).status_code == 422


def test_a_ticket_sweep_notice_goes_only_to_someone_who_can_open_it(db_session):
    """phi_removed for a ticket source carries ticket_id and number,
    and reaches the author only while they can still read what was removed."""
    c = clinic(db_session)
    t = _file(db_session, c["dev"], category="question")
    from tests.conftest import _core_insert
    _core_insert(db_session, TicketMessage, ticket_id=t.id, author_id=c["dev"].id,
                 body="SYNTHETIC MRN TEST0000", kind="note")
    db_session.commit()
    ticket_flow.move(db_session, c["priya"], t.id, c["prior_auth"].id)   # Dev can no longer read notes there
    db_session.commit()
    phi_sweep.run(db_session, org_id=c["org"].id)
    dev_notes = [n for n in _rows(db_session, c["dev"], "phi_removed")]
    master_notes = [n for n in _rows(db_session, c["maureen"], "phi_removed")]
    assert dev_notes == []
    assert master_notes and master_notes[0].payload["ticket_id"] == t.id
    assert master_notes[0].payload["number"] == t.number
