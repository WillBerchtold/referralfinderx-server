"""Free text on tickets and teams, and the removed-note case. Every value here is synthetic."""
import logging

import pytest
from route_audit import _endpoint_routes
from sqlalchemy import func, select

from app import alerts, phi_sweep, ticket_flow
from app.db import Base
from app.models import (
    Notification,
    SupportTicket,
    Team,
    TicketEvent,
    TicketMessage,
    UsageEvent,
    VendorRequest,
)

from ._teams_helpers import clinic, headers
from .conftest import _core_insert

SYNTHETIC = {
    "ssn": "SYNTHETIC SSN 000-00-0000",
    "dob": "SYNTHETIC DOB 01/01/1900",
    "mrn": "SYNTHETIC MRN TEST0000",
    "member-id": "SYNTHETIC member ID TEST0000",
    "patient-name": "SYNTHETIC patient Zzsynthetic",
}


def _counts(db):
    return {t.name: db.execute(select(func.count()).select_from(t)).scalar() for t in Base.metadata.sorted_tables}


def _file(db, who, category="data_problem", **kw):
    t = ticket_flow.file_ticket(db, org_id=who.org_id, raiser=who, category=category, subject="Wrong fax",
                                body="The fax bounces.", **kw)
    db.commit()
    return t


def test_every_new_text_path_refuses_each_kind(client, db_session, caplog):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    paths = [
        ("post", f"/tickets/{t.id}/messages", lambda v: {"body": v, "kind": "note"}, c["dev"]),
        ("post", f"/tickets/{t.id}/messages", lambda v: {"body": v, "ask_raiser": True}, c["dev"]),
        ("post", f"/tickets/{t.id}/move", lambda v: {"team_id": c["prior_auth"].id, "note": v}, c["priya"]),
        ("post", f"/tickets/{t.id}/send-to-triage",
         lambda v: {"reason": "needs_master_decision", "note": v}, c["dev"]),
        ("post", f"/tickets/{t.id}/resolve", lambda v: {"reply": v}, c["dev"]),
        ("post", "/teams", lambda v: {"name": v[:60], "ceiling": "staff"}, c["maureen"]),
        ("post", "/teams", lambda v: {"name": "Clean", "description": v, "ceiling": "staff"}, c["maureen"]),
        ("patch", f"/teams/{c['referrals'].id}", lambda v: {"name": v[:60]}, c["maureen"]),
        ("patch", f"/teams/{c['referrals'].id}", lambda v: {"description": v}, c["maureen"]),
    ]
    for method, url, body, who in paths:
        for rule, value in SYNTHETIC.items():
            before = _counts(db_session)
            with caplog.at_level(logging.DEBUG):
                resp = getattr(client, method)(url, json=body(value), headers=headers(who))
            assert resp.status_code == 422, (url, rule, resp.text)
            assert resp.json()["detail"][0]["type"] == "phi_refused"
            assert "SYNTHETIC" not in resp.text and "Zzsynthetic" not in resp.text
            db_session.rollback()
            assert _counts(db_session) == before, (url, rule)
            assert "SYNTHETIC" not in caplog.text


def test_q_takes_only_a_ticket_number_and_never_echoes(client, db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ok = client.get("/tickets", params={"view": "raised", "q": f"#{t.number}"}, headers=headers(c["rosa"]))
    assert ok.status_code == 200 and [x["id"] for x in ok.json()] == [t.id]
    for bad in ("Smith", "Smith 42", "#42a", "12345678", "SYNTHETIC MRN TEST0000"):
        resp = client.get("/tickets", params={"q": bad}, headers=headers(c["rosa"]))
        assert resp.status_code == 422, bad
        assert bad not in resp.text


def test_context_route_stores_blank_for_anything_off_the_list(client, db_session):
    c = clinic(db_session)
    resp = client.post("/tickets", json={"category": "question", "body": "b",
                                         "context_route": "/offices/42?name=Smith"}, headers=headers(c["rosa"]))
    assert resp.status_code == 201
    assert db_session.get(SupportTicket, resp.json()["id"]).context_route == ""


def test_no_new_get_route_takes_a_free_string():
    """Every GET route takes an enum, an id with
    a pattern, or an integer -- never a free `str` a person could type words
    into."""
    from app.main import app

    checked = 0
    for route in _endpoint_routes(app.routes):
        if "GET" not in getattr(route, "methods", set()):
            continue
        if not route.path.startswith(("/tickets", "/teams", "/ticket-routes", "/notifications")):
            continue
        for param in route.dependant.query_params:
            checked += 1
            ann = param.field_info.annotation if hasattr(param, "field_info") else param.type_
            text = str(ann)
            if "str" in text and "Literal" not in text:
                meta = [m for m in param.field_info.metadata if getattr(m, "pattern", None)]
                assert meta, (route.path, param.name)
    assert checked >= 8


# --- the sweep ----------------------------------------------------------------------


def test_the_sweep_clears_ticket_text_keeps_the_ticket_and_writes_events(db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    _core_insert(db_session, SupportTicket, **{"id": "t-synth", "org_id": c["org"].id, "user_id": c["rosa"].id,
                                               "category": "question", "subject": SYNTHETIC["mrn"], "status": "open",
                                               "number": 99, "team_id": c["referrals"].id, "context_route": ""})
    _core_insert(db_session, TicketMessage, ticket_id=t.id, author_id=c["dev"].id, body=SYNTHETIC["ssn"],
                 kind="reply")
    _core_insert(db_session, TicketMessage, ticket_id=t.id, author_id=c["dev"].id, body=SYNTHETIC["dob"],
                 kind="note")
    db_session.commit()
    phi_sweep.run(db_session, org_id=c["org"].id)
    db_session.expire_all()
    swept = db_session.get(SupportTicket, "t-synth")
    assert (swept.subject, swept.status, swept.team_id) == ("", "open", c["referrals"].id)
    kept = db_session.get(SupportTicket, t.id)
    assert (kept.status, kept.team_id, kept.assignee_id) == ("in_progress", c["referrals"].id, c["dev"].id)
    removed = db_session.query(TicketEvent).filter(TicketEvent.type == "text_removed").all()
    assert sorted((e.ticket_id, e.to_value) for e in removed) == sorted([("t-synth", "subject"), (t.id, "reply")])
    bodies = [m.body for m in db_session.query(TicketMessage).filter(TicketMessage.ticket_id == t.id)]
    assert SYNTHETIC["ssn"] not in bodies and SYNTHETIC["dob"] not in bodies
    notices = db_session.query(Notification).filter(Notification.type == "phi_removed").all()
    assert notices and all(n.payload.get("ticket_id") and "number" in n.payload for n in notices)


def test_a_removed_note_leaves_the_raisers_view_unchanged(client, db_session):
    c = clinic(db_session)
    t = _file(db_session, c["rosa"])
    before = client.get(f"/tickets/{t.id}", headers=headers(c["rosa"])).json()
    _core_insert(db_session, TicketMessage, ticket_id=t.id, author_id=c["dev"].id, body=SYNTHETIC["mrn"],
                 kind="note")
    db_session.commit()
    phi_sweep.run(db_session, org_id=c["org"].id)
    after = client.get(f"/tickets/{t.id}", headers=headers(c["rosa"])).json()
    for key in ("messages", "events", "message_count", "status"):
        assert before[key] == after[key], key
    worker = client.get(f"/tickets/{t.id}", headers=headers(c["dev"])).json()
    note = next(m for m in worker["messages"] if m["kind"] == "note")
    assert note["removed"] is True and note["body"] == ""


def test_after_a_team_name_clear_no_copy_is_left(client, db_session):
    c = clinic(db_session)
    name = SYNTHETIC["patient-name"]
    _core_insert(db_session, Team, id="team-synth", org_id=c["org"].id, kind="team", name=name[:60],
                 description=SYNTHETIC["mrn"], ceiling="staff")
    db_session.commit()
    team = db_session.get(Team, "team-synth")
    from ._teams_helpers import add_member
    add_member(db_session, team, c["luis"])
    db_session.commit()
    # Events, every ticket and team notification type, and audit rows about it.
    assert client.put(f"/teams/{team.id}/members/{c['dev'].id}", json={}, headers=headers(c["maureen"])).status_code == 200
    t = _file(db_session, c["rosa"], team_id=team.id)
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    assert client.put("/ticket-routes", json={"question": team.id}, headers=headers(c["maureen"])).status_code == 200
    phi_sweep.run(db_session, org_id=c["org"].id)
    db_session.expire_all()
    assert (db_session.get(Team, "team-synth").name, db_session.get(Team, "team-synth").description) == ("", "")
    haystacks = []
    for e in db_session.query(TicketEvent).all():
        haystacks.extend(str(getattr(e, col.name)) for col in TicketEvent.__table__.columns)
    haystacks.extend(str(n.payload) for n in db_session.query(Notification).all())
    haystacks.extend(str(u.details) for u in db_session.query(UsageEvent).all())
    assert not any("Zzsynthetic" in h for h in haystacks)
    shown = client.get(f"/tickets/{t.id}", headers=headers(c["maureen"])).json()
    assert shown["team_name"] == ""
    bell = client.get("/notifications", headers=headers(c["dev"])).json()
    assert all(n["payload"].get("team_name", "") == "" for n in bell if n["payload"].get("team_id") == team.id)


def test_a_ticket_subject_match_is_cleared_and_a_failed_alert_never_undoes_it(db_session, monkeypatch):
    c = clinic(db_session)
    _core_insert(db_session, SupportTicket, **{"id": "t-other", "org_id": c["org"].id, "user_id": c["rosa"].id,
                                               "category": "question", "subject": SYNTHETIC["mrn"], "status": "open",
                                               "number": 50, "team_id": c["referrals"].id, "context_route": ""})
    db_session.commit()

    def boom(*a, **kw):
        raise RuntimeError("alert insert failed")

    # A forced failure of the alert insert itself (inside the writer's own never-raise guard).
    monkeypatch.setattr(alerts, "_write_operator_alert_now", boom)
    phi_sweep.run(db_session, org_id=c["org"].id)
    db_session.expire_all()
    assert db_session.get(SupportTicket, "t-other").subject == ""
