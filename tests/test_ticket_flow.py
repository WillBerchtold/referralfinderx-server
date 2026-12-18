"""The ticket flow: the transition table, routing, about-links, races and Overdue.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app import ticket_flow
from app.models import (
    ChangeRequest,
    Notification,
    Office,
    SupportTicket,
    Team,
    TicketEvent,
    TicketMessage,
    UsageEvent,
    VendorRequest,
)

from ._teams_helpers import add_member, clinic, headers, make_org, make_team, make_user, set_route, triage


def _file(db, who, category="data_problem", **kw):
    t = ticket_flow.file_ticket(db, org_id=who.org_id, raiser=who, category=category,
                                subject=kw.pop("subject", "Wrong fax"), body=kw.pop("body", "The fax bounces."), **kw)
    db.commit()
    return t


def _events(db, t):
    return [e.type for e in db.query(TicketEvent).filter(TicketEvent.ticket_id == t.id).order_by(TicketEvent.id)]


def _notes(db, user, type_=None):
    q = db.query(Notification).filter(Notification.user_id == user.id)
    if type_:
        q = q.filter(Notification.type == type_)
    return q.all()


def _code(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except HTTPException as exc:
        return exc.status_code, exc.detail
    return 200, None


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


# --- filing and routing --------------------------------------------------------


def test_filing_routes_numbers_and_notifies(db_session, c):
    t = _file(db_session, c["rosa"])
    assert (t.team_id, t.status, t.number, t.assignee_id) == (c["referrals"].id, "open", 1, None)
    assert _events(db_session, t) == ["created"]
    # Referrals has a lead: only the lead is told.
    assert len(_notes(db_session, c["priya"], "ticket_new")) == 1
    assert _notes(db_session, c["dev"], "ticket_new") == []
    payload = _notes(db_session, c["priya"], "ticket_new")[0].payload
    assert payload == {"ticket_id": t.id, "number": 1, "category": "data_problem",
                       "team_id": c["referrals"].id, "actor_id": c["rosa"].id}
    assert _file(db_session, c["rosa"]).number == 2


def test_a_locked_category_goes_to_master_triage(db_session, c):
    t = _file(db_session, c["dev"], category="bug", team_id=c["referrals"].id)
    assert t.team_id == c["triage"].id
    assert {n.user_id for n in db_session.query(Notification).filter(Notification.type == "ticket_new")} == {
        c["maureen"].id, c["mia"].id}


def test_a_chosen_team_that_can_work_wins(db_session, c):
    t = _file(db_session, c["rosa"], team_id=c["prior_auth"].id)
    assert t.team_id == c["prior_auth"].id


def test_a_chosen_team_nobody_can_work_falls_to_the_route(db_session, c):
    t = _file(db_session, c["rosa"], team_id=c["front"].id)
    assert t.team_id == c["referrals"].id


def test_a_route_to_a_lite_team_lands_in_triage_with_no_worker(db_session, c):
    set_route(db_session, c["org"], "question", c["front"])
    db_session.commit()
    t = _file(db_session, c["rosa"], category="question")
    assert t.team_id == c["triage"].id
    ev = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id, TicketEvent.type == "routed").one()
    assert (ev.to_value, ev.actor_kind) == ("no_worker", "system")


def test_another_clinics_team_id_is_the_identical_400(db_session, c):
    other = clinic(db_session)
    for tid in (other["referrals"].id, "nope"):
        with pytest.raises(HTTPException) as exc:
            _file(db_session, c["rosa"], team_id=tid)
        assert (exc.value.status_code, exc.value.detail) == (400, "That team was not found")
        db_session.rollback()


def test_the_raiser_limit_counts_every_unresolved_state(db_session, c):
    for _ in range(ticket_flow.MAX_OPEN_TICKETS_PER_USER):
        _file(db_session, c["rosa"])
    code, _ = _code(_file, db_session, c["rosa"])
    assert code == 429


def test_context_route_is_allow_listed(db_session, c):
    assert _file(db_session, c["rosa"], context_route="/offices/:id").context_route == "/offices/:id"
    assert _file(db_session, c["rosa"], context_route="/offices/42").context_route == ""
    assert _file(db_session, c["rosa"], context_route="/?q=Smith").context_route == ""


# --- the transition table ------------------------------------------------------


def test_take_and_the_take_race(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)
    code, detail = _code(ticket_flow.take, db_session, c["priya"], t.id)
    assert (code, detail) == (409, "Dev took it")
    db_session.rollback()
    assert _code(ticket_flow.take, db_session, c["rosa"], t.id)[0] == 403


def test_replying_takes_an_unheld_ticket(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["dev"], t.id, body="Checking now.")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)
    assert "taken" in _events(db_session, t)
    assert len(_notes(db_session, c["rosa"], "ticket_reply")) == 1


def test_a_workers_reply_on_someone_elses_ticket_keeps_the_holder_and_tells_them(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["priya"], t.id)
    db_session.commit()
    ticket_flow.add_message(db_session, c["dev"], t.id, body="I know this practice.")
    db_session.commit()
    assert t.assignee_id == c["priya"].id
    assert len(_notes(db_session, c["priya"], "ticket_reply")) == 1


def test_a_note_on_an_unheld_ticket_changes_nothing(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["dev"], t.id, body="Probably the old fax.", kind="note")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("open", None)
    assert _notes(db_session, c["rosa"]) == []
    assert _code(ticket_flow.add_message, db_session, c["rosa"], t.id, body="n", kind="note")[0] == 403


def test_the_raisers_reply_on_open_and_in_progress_changes_nothing_and_tells_the_holder(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="Any news?")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("open", None)
    assert len(_notes(db_session, c["priya"], "ticket_reply")) == 1  # the lead, nobody holds it
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="Still bouncing.")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)
    assert len(_notes(db_session, c["dev"], "ticket_reply")) == 1


def test_ask_the_raiser_then_the_raiser_replies(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["dev"], t.id, body="Which fax number?", ask_raiser=True)
    db_session.commit()
    assert (t.status, t.assignee_id) == ("waiting", c["dev"].id)
    status_notes = _notes(db_session, c["rosa"], "ticket_status_changed")
    assert status_notes[-1].payload["current"] == "waiting"
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="The one on the card.")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)


def test_ask_the_raiser_on_someone_elses_needs_advanced(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["priya"], t.id)
    db_session.commit()
    assert _code(ticket_flow.add_message, db_session, c["dev"], t.id, body="?", ask_raiser=True)[0] == 403
    db_session.rollback()
    t2 = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t2.id)
    db_session.commit()
    assert _code(ticket_flow.add_message, db_session, c["priya"], t2.id, body="?", ask_raiser=True)[0] == 200


def test_ask_the_raiser_on_a_system_ticket_is_409(db_session, c):
    t = ticket_flow.file_ticket(db_session, org_id=c["org"].id, raiser=None, system_name="Prior-auth source watch",
                                category="prior_auth", subject="Prior-auth source changed: source #1",
                                body="Source: #1")
    db_session.commit()
    code, detail = _code(ticket_flow.add_message, db_session, c["luis"], t.id, body="?", ask_raiser=True)
    assert (code, detail) == (409, "The app raised this ticket. There is no one to ask.")


def test_a_basic_resolve_of_someone_elses_held_ticket_is_403(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["priya"], t.id)
    db_session.commit()
    code, detail = _code(ticket_flow.resolve, db_session, c["dev"], t.id, "Fixed")
    assert code == 403
    assert detail == "Priya is working on this. Reply, or ask Priya or an Advanced teammate to resolve it."
    db_session.rollback()
    assert _code(ticket_flow.resolve, db_session, c["priya"], t.id, "Fixed")[0] == 200
    db_session.commit()
    assert (t.status, t.resolved_at is not None) == ("resolved", True)


def test_resolve_needs_a_reply(db_session, c):
    t = _file(db_session, c["rosa"])
    assert _code(ticket_flow.resolve, db_session, c["dev"], t.id, "   ")[0] == 400


def test_a_reply_reopens_a_resolved_ticket(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.resolve(db_session, c["dev"], t.id, "Done.")
    db_session.commit()
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="Not fixed.")
    db_session.commit()
    assert t.status == "open"  # no eligible holder was kept: back to New
    ticket_flow.resolve(db_session, c["dev"], t.id, "Done again.")
    db_session.commit()
    ticket_flow.add_message(db_session, c["dev"], t.id, body="Reopening to check.")
    db_session.commit()
    assert (t.status, t.assignee_id) == ("in_progress", c["dev"].id)
    assert _events(db_session, t).count("reopened") == 2


def test_withdraw_is_the_raisers_alone(db_session, c):
    t = _file(db_session, c["rosa"])
    assert _code(ticket_flow.withdraw, db_session, c["dev"], t.id)[0] == 403
    db_session.rollback()
    ticket_flow.withdraw(db_session, c["rosa"], t.id)
    db_session.commit()
    assert t.status == "resolved" and "withdrawn" in _events(db_session, t)


def test_release_and_assign(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    assert _code(ticket_flow.assign, db_session, c["dev"], t.id, c["ana"].id)[0] == 403
    db_session.rollback()
    assert _code(ticket_flow.assign, db_session, c["priya"], t.id, c["rosa"].id)[0] == 400
    db_session.rollback()
    ticket_flow.assign(db_session, c["priya"], t.id, c["ana"].id)
    db_session.commit()
    assert t.assignee_id == c["ana"].id
    assert len(_notes(db_session, c["ana"], "ticket_assigned")) == 1
    assert _code(ticket_flow.release, db_session, c["dev"], t.id)[0] == 403
    db_session.rollback()
    ticket_flow.release(db_session, c["ana"], t.id)
    db_session.commit()
    assert (t.status, t.assignee_id) == ("open", None)


def test_move_needs_advanced_and_a_queue_that_can_work(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    code, detail = _code(ticket_flow.move, db_session, c["dev"], t.id, c["prior_auth"].id)
    assert code == 403 and detail == "Needs Advanced on Referrals. You're Basic there."
    db_session.rollback()
    code, detail = _code(ticket_flow.move, db_session, c["priya"], t.id, c["front"].id)
    assert (code, detail) == (409, "No one on Site B front desk can answer tickets yet")
    db_session.rollback()
    ticket_flow.move(db_session, c["priya"], t.id, c["prior_auth"].id, "Internal: belongs there")
    db_session.commit()
    assert (t.team_id, t.status, t.assignee_id) == (c["prior_auth"].id, "open", None)
    assert db_session.query(TicketMessage).filter(TicketMessage.ticket_id == t.id,
                                                  TicketMessage.kind == "note").count() == 1
    assert not ticket_flow.can_read(db_session, c["dev"], t)
    assert ticket_flow.can_read(db_session, c["rosa"], t)
    assert len(_notes(db_session, c["luis"], "ticket_moved_in")) == 1


def test_ana_moves_a_referrals_ticket_but_not_a_site_a_one(db_session, c):
    """Judged by the level on the owning team."""
    t1 = _file(db_session, c["rosa"])
    set_route(db_session, c["org"], "question", c["site_a"])
    db_session.commit()
    t2 = _file(db_session, c["rosa"], category="question")
    assert t2.team_id == c["site_a"].id
    assert _code(ticket_flow.move, db_session, c["ana"], t1.id, c["prior_auth"].id)[0] == 200
    db_session.commit()
    assert _code(ticket_flow.move, db_session, c["ana"], t2.id, c["prior_auth"].id)[0] == 403


def test_send_to_triage(db_session, c):
    t = _file(db_session, c["rosa"])
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    assert _code(ticket_flow.send_to_triage, db_session, c["rosa"], t.id, "needs_master_decision")[0] == 403
    db_session.rollback()
    ticket_flow.send_to_triage(db_session, c["dev"], t.id, "belongs_to_other_team",
                               suggested_team_id=c["prior_auth"].id, note="Belongs to Prior auth")
    db_session.commit()
    assert (t.team_id, t.status, t.assignee_id) == (c["triage"].id, "open", None)
    assert t.escalated_by_id == c["dev"].id and t.escalated_at is not None
    ev = db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t.id,
                                              TicketEvent.type == "sent_to_triage").one()
    assert (ev.to_value, ev.to_team_id, ev.from_team_id) == ("belongs_to_other_team", c["prior_auth"].id,
                                                              c["referrals"].id)
    for m in ("maureen", "mia"):
        assert len(_notes(db_session, c[m], "ticket_escalated")) == 1
    esc = db_session.query(UsageEvent).filter(UsageEvent.event_type == "ticket.escalated").one().details
    assert esc == {"ticket_id": t.id, "reason": "belongs_to_other_team", "suggested_team_id": c["prior_auth"].id}
    assert _code(ticket_flow.send_to_triage, db_session, c["maureen"], t.id, "needs_master_decision")[0] == 409


def test_change_category_is_masters_and_keeps_the_queue(db_session, c):
    t = _file(db_session, c["rosa"])
    assert _code(ticket_flow.change_category, db_session, c["priya"], t.id, "bug")[0] == 403
    db_session.rollback()
    ticket_flow.change_category(db_session, c["maureen"], t.id, "bug")
    db_session.commit()
    assert (t.category, t.team_id) == ("bug", c["referrals"].id)


def test_stale_popups_go_when_a_ticket_leaves_new(db_session, c):
    t = _file(db_session, c["rosa"])
    new = _notes(db_session, c["priya"], "ticket_new")[0]
    assert new.dismissed_at is None
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    db_session.refresh(new)
    assert new.dismissed_at is not None


def test_the_message_ceiling(db_session, c, monkeypatch):
    monkeypatch.setattr(ticket_flow, "MAX_MESSAGES_PER_TICKET", 2)
    t = _file(db_session, c["rosa"])
    ticket_flow.add_message(db_session, c["rosa"], t.id, body="two")
    db_session.commit()
    assert _code(ticket_flow.add_message, db_session, c["rosa"], t.id, body="three")[0] == 409


# --- races and numbers ---------------------------------------------------------


def test_a_number_clash_retries_once_in_a_savepoint(db_session, c, monkeypatch):
    first = _file(db_session, c["rosa"])
    real = ticket_flow._next_number
    calls = []

    def clashing(db, org_id):
        calls.append(1)
        return first.number if len(calls) == 1 else real(db, org_id)

    monkeypatch.setattr(ticket_flow, "_next_number", clashing)
    second = _file(db_session, c["dev"], category="question")
    assert second.number == first.number + 1
    assert len(calls) == 2


def test_two_clinics_number_independently(db_session, c):
    other = clinic(db_session)
    assert _file(db_session, c["rosa"]).number == 1
    assert _file(db_session, other["rosa"]).number == 1


def test_two_first_filings_make_one_triage_row(db_session):
    org = make_org(db_session)
    someone = make_user(db_session, org, "staff")
    db_session.commit()
    ticket_flow.ensure_clinic_structure(db_session, org.id)
    ticket_flow.ensure_clinic_structure(db_session, org.id)
    _file(db_session, someone)
    assert db_session.query(Team).filter(Team.org_id == org.id, Team.kind == "master_triage").count() == 1
    with pytest.raises(IntegrityError):
        make_team(db_session, org, "Second triage", kind="master_triage")
    db_session.rollback()


def test_a_double_send_to_referralfinderx_returns_the_open_request(db_session, c):
    t = _file(db_session, c["rosa"])
    assert _code(ticket_flow.send_to_vendor, db_session, c["priya"], t.id)[0] == 403
    db_session.rollback()
    first, created = ticket_flow.send_to_vendor(db_session, c["maureen"], t.id)
    db_session.commit()
    again, created_again = ticket_flow.send_to_vendor(db_session, c["maureen"], t.id)
    assert (created, created_again, again.id) == (True, False, first.id)
    assert first.owner_note == "" and first.ticket_number == t.number
    assert {k for k in ("subject", "body") if hasattr(first, k)} == set()
    ticket_flow.withdraw_vendor(db_session, c["maureen"], t.id)
    db_session.commit()
    assert (first.status, first.closed_at is not None) == ("withdrawn", True)
    ticket_flow.resolve(db_session, c["priya"], t.id, "Done")
    db_session.commit()


def test_the_request_row_follows_the_ticket_state(db_session, c):
    t = _file(db_session, c["rosa"])
    req, _ = ticket_flow.send_to_vendor(db_session, c["maureen"], t.id)
    db_session.commit()
    ticket_flow.resolve(db_session, c["priya"], t.id, "Done")
    db_session.commit()
    assert req.ticket_state == "resolved"
    ticket_flow.change_category(db_session, c["maureen"], t.id, "bug")
    db_session.commit()
    assert req.category == "bug"


# --- about-links ---------------------------------------------------------


def test_about_links_follow_the_objects_own_read_rule(db_session, c):
    office = Office(org_id=c["org"].id, provider_name="Brindlecove Cardiology", specialty="Cardiology", location="Mistlecove St")
    db_session.add(office)
    db_session.flush()
    cr_dev = ChangeRequest(org_id=c["org"].id, submitted_by=c["dev"].id, change_type="update", office_id=office.id,
                           payload={"phone": "262-555-0100"}, changes_summary="phone", status="Pending")
    db_session.add(cr_dev)
    db_session.commit()

    t = _file(db_session, c["rosa"], about=("office", str(office.id), None))
    assert ticket_flow.about_view(db_session, c["rosa"], t)["label"] == "Brindlecove Cardiology (Mistlecove St)"
    missing = _code(_file, db_session, c["rosa"], about=("office", "999999", None))
    db_session.rollback()
    for who, about in ((c["rosa"], ("change_request", cr_dev.id, None)),   # Lite
                       (c["luis"], ("change_request", cr_dev.id, None))):  # another's, below Advanced
        assert _code(_file, db_session, who, about=about) == missing == (400, "That item was not found")
        db_session.rollback()
    own = _file(db_session, c["dev"], about=("change_request", cr_dev.id, None))
    hidden = ticket_flow.about_view(db_session, c["luis"], own)
    assert hidden == {"kind": "change_request", "id": None,
                      "label": "A linked update request (you can't open it)", "can_open": False}


# --- Overdue -------------------------------------------------------------------

ET = timezone(timedelta(hours=-4))


def _at(y, m, d, h):
    return datetime(y, m, d, h, tzinfo=ET)


def test_working_hours_skip_nights_and_weekends():
    # Friday 16:00 to Monday 09:00 Eastern: one hour Friday, one hour Monday.
    assert ticket_flow.working_hours_between(_at(2026, 9, 25, 16), _at(2026, 9, 28, 9)) == pytest.approx(2.0)
    assert ticket_flow.working_hours_between(_at(2026, 9, 26, 10), _at(2026, 9, 27, 15)) == 0.0
    assert ticket_flow.working_days_between(_at(2026, 9, 21, 8), _at(2026, 9, 23, 17)) == pytest.approx(3.0)


def _ev(type_, when, actor_kind="person"):
    return TicketEvent(type=type_, created_at=when, actor_kind=actor_kind)


def _t(status, created, **kw):
    return SupportTicket(status=status, created_at=created, **kw)


def test_every_overdue_rule_on_a_frozen_clock():
    mon = _at(2026, 9, 21, 9)
    team = Team(kind="team")
    tri = Team(kind="master_triage")
    now_short = _at(2026, 9, 22, 17)   # 1.9 working days after mon 09:00
    now_long = _at(2026, 9, 24, 12)    # well past 2
    new = _t("open", mon)
    assert ticket_flow.overdue_reason(new, [_ev("created", mon)], [], team, now_short) is None
    assert ticket_flow.overdue_reason(new, [_ev("created", mon)], [], team, now_long) == "new_in_team"
    assert ticket_flow.overdue_reason(new, [_ev("created", mon)], [], tri, now_long) == "new_in_triage"
    held = _t("in_progress", mon, user_id="raiser")
    assert ticket_flow.overdue_reason(held, [_ev("taken", mon)], [], team, _at(2026, 9, 24, 17)) is None
    assert ticket_flow.overdue_reason(held, [_ev("taken", mon)], [], team, _at(2026, 9, 28, 12)) == "no_progress"
    waiting = _t("waiting", mon)
    # Mon 09:00 to the next Mon 09:00 is exactly 5 working days: not yet over.
    assert ticket_flow.overdue_reason(waiting, [_ev("asked_raiser", mon)], [], team, _at(2026, 9, 28, 9)) is None
    assert ticket_flow.overdue_reason(waiting, [_ev("asked_raiser", mon)], [], team,
                                      _at(2026, 9, 29, 12)) == "no_reply"
    moved = [_ev("created", mon), _ev("moved", mon), _ev("moved", mon), _ev("moved", mon)]
    assert ticket_flow.overdue_reason(new, moved, [], team, now_short) == "moved_often"
    assert ticket_flow.overdue_reason(_t("resolved", mon), [], [], team, now_long) is None


def test_a_migrated_tickets_clock_starts_at_its_migrated_event():
    long_ago = _at(2026, 8, 3, 9)
    upgrade = _at(2026, 9, 21, 9)
    t = _t("open", long_ago)
    events = [_ev("migrated", upgrade, "system")]
    team = Team(kind="team")
    assert ticket_flow.overdue_reason(t, events, [], team, _at(2026, 9, 22, 12)) is None
    assert ticket_flow.overdue_reason(t, events, [], team, _at(2026, 9, 24, 12)) == "new_in_team"
    escalated = _t("open", long_ago, escalated_at=long_ago)
    assert ticket_flow.overdue_reason(escalated, events, [], team, _at(2026, 9, 21, 10)) == "escalated_before_upgrade"


def test_overdue_is_computed_with_no_writes(client, db_session, c):
    _file(db_session, c["rosa"])
    before = (db_session.query(TicketEvent).count(), db_session.query(Notification).count(),
              db_session.query(UsageEvent).count())
    for path in ("/tickets?view=overdue", "/tickets/summary", "/tickets?view=all"):
        assert client.get(path, headers=headers(c["maureen"])).status_code == 200
    after = (db_session.query(TicketEvent).count(), db_session.query(Notification).count(),
             db_session.query(UsageEvent).count())
    assert before == after
