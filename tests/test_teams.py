"""The teams routes: lowering a ceiling, membership rules, tenancy on the team
tables, no self-heal of All staff, and the support identity is never shown or
counted, plus the route shapes and bounds.
"""
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from app import alerts, teams_access, ticket_flow
from app.models import (
    Notification,
    Role,
    SupportTicket,
    Team,
    TeamMember,
    TicketRoute,
    UsageEvent,
    User,
)

from ._teams_helpers import add_member, clinic, headers, make_org, make_team, make_user, triage


def _audit(db, kind):
    return db.query(UsageEvent).filter(UsageEvent.event_type == kind).all()


def _notes(db, user, type_):
    return db.query(Notification).filter(Notification.user_id == user.id, Notification.type == type_).all()


def _file(client, who, category="data_problem", **extra):
    resp = client.post("/tickets", json={"category": category, "subject": "Wrong fax", "body": "The fax bounces.",
                                         **extra}, headers=headers(who))
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- reads -------------------------------------------------------------------------


def test_list_teams_shape_for_everyone_and_for_masters(client, db_session):
    c = clinic(db_session)
    rosa = client.get("/teams", headers=headers(c["rosa"])).json()
    assert {tuple(sorted(k for k, v in t.items() if v is not None)) for t in rosa} == {
        ("id", "kind", "name", "takes_tickets")}
    by_name = {t["name"]: t for t in rosa}
    assert by_name["Referrals"]["takes_tickets"] is True
    assert by_name["Site B front desk"]["takes_tickets"] is False
    assert by_name["Master triage"]["takes_tickets"] is True
    m = {t["name"]: t for t in client.get("/teams", headers=headers(c["maureen"])).json()}
    ref = m["Referrals"]
    assert ref["ceiling"] == "steward"
    assert {x["name"] for x in ref["members"]} == {"Priya", "Dev", "Ana"}
    assert all(set(x) == {"user_id", "name", "granted_role", "team_role", "is_lead", "can_work", "disabled"}
               for x in ref["members"]), "a member list carries names only, never a mark"
    assert ref["receives"] == ["data_problem", "question"]
    assert ref["acting_counts"] == {"Advanced": 2, "Basic": 1}
    # The addition category goes to Master triage by default.
    assert m["Master triage"]["receives"] == ["access", "addition", "bug", "feature_request"]


def test_members_route_member_or_master_else_404(client, db_session):
    c = clinic(db_session)
    ok = client.get(f"/teams/{c['referrals'].id}/members", headers=headers(c["dev"]))
    assert ok.status_code == 200
    assert {m["name"] for m in ok.json()} == {"Priya", "Dev", "Ana"}
    assert client.get(f"/teams/{c['referrals'].id}/members", headers=headers(c["luis"])).status_code == 404
    assert client.get(f"/teams/{c['referrals'].id}/members", headers=headers(c["maureen"])).status_code == 200
    tri = client.get(f"/teams/{c['triage'].id}/members", headers=headers(c["maureen"])).json()
    assert {m["name"] for m in tri} == {"Maureen", "Mia"}


def test_ticket_routes_show_where_each_kind_goes(client, db_session):
    c = clinic(db_session)
    routes = {r["category"]: r for r in client.get("/ticket-routes", headers=headers(c["rosa"])).json()}
    assert routes["data_problem"]["team_name"] == "Referrals"
    assert routes["prior_auth"]["team_name"] == "Prior auth"
    assert routes["bug"]["locked"] is True and routes["bug"]["to_masters"] is True


# --- creating, renaming ------------------------------------------------------------


def test_only_a_master_writes_teams(client, db_session):
    c = clinic(db_session)
    for who in ("rosa", "dev", "priya"):
        assert client.post("/teams", json={"name": "New", "ceiling": "staff"},
                           headers=headers(c[who])).status_code == 403
        assert client.patch(f"/teams/{c['referrals'].id}", json={"name": "X"},
                            headers=headers(c[who])).status_code == 403
        assert client.put(f"/teams/{c['referrals'].id}/members/{c['luis'].id}", json={},
                          headers=headers(c[who])).status_code == 403
        assert client.put("/ticket-routes", json={"question": c["prior_auth"].id},
                          headers=headers(c[who])).status_code == 403


def test_create_and_rename_audit_ids_only(client, db_session):
    c = clinic(db_session)
    resp = client.post("/teams", json={"name": "  Billing  ", "description": "Money questions", "ceiling": "staff",
                                       "org_id": "someone-else", "kind": "master_triage"},
                       headers=headers(c["maureen"]))
    assert resp.status_code == 201, resp.text
    team = db_session.get(Team, resp.json()["id"])
    assert (team.name, team.kind, team.org_id) == ("Billing", "team", c["org"].id)
    created = _audit(db_session, "team.created")[-1]
    assert created.details == {"team_id": team.id, "ceiling": "staff"}
    # A repeat name (case aside) answers the stored team, nothing stored or
    # audited, so a repeated POST answers the same (tests/test_ticket_filters_and_add_result.py).
    again = client.post("/teams", json={"name": "billing", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    assert again.json() == resp.json()
    assert len(_audit(db_session, "team.created")) == 1
    assert client.patch(f"/teams/{team.id}", json={"name": "Billing desk"},
                        headers=headers(c["maureen"])).status_code == 200
    updated = _audit(db_session, "team.updated")[-1]
    assert updated.details == {"team_id": team.id, "fields": ["name"]}
    assert "Billing" not in str(updated.details)


def test_fixed_names_stay(client, db_session):
    c = clinic(db_session)
    assert client.patch(f"/teams/{c['triage'].id}", json={"name": "Bosses"},
                        headers=headers(c["maureen"])).status_code == 409


def test_bounds_name_themselves(client, db_session):
    c = clinic(db_session)
    from app.routers import teams as teams_router
    for i in range(teams_router.MAX_ACTIVE_TEAMS - 4):
        make_team(db_session, c["org"], f"Filler {i}", "staff")
    db_session.commit()
    resp = client.post("/teams", json={"name": "One too many", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert resp.status_code == 409 and "50" in resp.json()["detail"]


# --- lowering a ceiling ----------------------------------------------------------------


def _preview(client, c, team, ceiling):
    resp = client.get(f"/teams/{team.id}/ceiling-preview", params={"ceiling": ceiling}, headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_preview_names_people_leads_held_tickets_and_routes(client, db_session):
    c = clinic(db_session)
    t = _file(client, c["rosa"])
    assert client.post(f"/tickets/{t['id']}/take", headers=headers(c["dev"])).status_code == 200
    p = _preview(client, c, c["referrals"], "lite")
    names = {x["name"]: x for x in p["people"]}
    assert set(names) == {"Priya", "Dev", "Ana"}
    assert names["Priya"]["acting_after"] == "Lite"
    assert names["Ana"]["acting_after"] == "Basic"  # Site A still allows Basic
    assert any("approve updates" in l for l in names["Priya"]["loses"])
    assert [x["name"] for x in p["leads_lost"]] == ["Priya"]
    assert p["needs_destination"] is True
    assert p["open_tickets"] == 1
    assert [h["holder_name"] for h in p["held_tickets"]] == ["Dev"]
    assert p["routes"] == ["data_problem", "question"]
    assert p["preview_token"]


def test_stale_token_is_409_and_lite_without_destination_is_422(client, db_session):
    c = clinic(db_session)
    token = _preview(client, c, c["referrals"], "staff")["preview_token"]
    # A membership change bumps updated_at (the flush listener) and the effect.
    newcomer = make_user(db_session, c["org"], "steward")
    add_member(db_session, c["referrals"], newcomer)
    db_session.commit()
    stale = client.patch(f"/teams/{c['referrals'].id}", json={"ceiling": "staff", "preview_token": token},
                         headers=headers(c["maureen"]))
    assert stale.status_code == 409
    assert stale.json()["detail"] == "The effect changed. Review it again."
    lite_token = _preview(client, c, c["referrals"], "lite")["preview_token"]
    no_dest = client.patch(f"/teams/{c['referrals'].id}", json={"ceiling": "lite", "preview_token": lite_token},
                           headers=headers(c["maureen"]))
    assert no_dest.status_code == 422


def test_the_save_moves_everything_and_tells_everyone(client, db_session):
    c = clinic(db_session)
    t = _file(client, c["rosa"])
    assert client.post(f"/tickets/{t['id']}/take", headers=headers(c["dev"])).status_code == 200
    token = _preview(client, c, c["referrals"], "lite")["preview_token"]
    resp = client.patch(f"/teams/{c['referrals'].id}",
                        json={"ceiling": "lite", "preview_token": token, "destination_team_id": c["prior_auth"].id},
                        headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    ticket = db_session.get(SupportTicket, t["id"])
    assert (ticket.team_id, ticket.status, ticket.assignee_id) == (c["prior_auth"].id, "open", None)
    assert db_session.get(TicketRoute, (c["org"].id, "data_problem")).team_id == c["prior_auth"].id
    assert db_session.get(TeamMember, (c["referrals"].id, c["priya"].id)).is_lead is False
    for who in ("priya", "dev", "ana"):
        assert len(_notes(db_session, c[who], "team_access_changed")) == 1, who
    changed = _audit(db_session, "team.ceiling_changed")[-1].details
    assert changed["from"] == "steward" and changed["to"] == "lite" and changed["affected_count"] == 3
    lowered = {e.details["subject_id"] for e in _audit(db_session, "user.acting_role_lowered")}
    assert {c["priya"].id, c["dev"].id, c["ana"].id} <= lowered
    # The next request is capped, with no sign-out.
    refused = client.get("/users", headers=headers(c["priya"]))
    assert refused.status_code == 403
    assert "You act as Lite" in refused.json()["detail"]


def test_raising_alerts_the_other_masters_and_lowering_does_not(client, db_session):
    c = clinic(db_session)
    before = len(_notes(db_session, c["mia"], alerts.ALERT_TYPE))
    token = _preview(client, c, c["site_a"], "staff")["preview_token"]  # unchanged ceiling: no-op
    token = _preview(client, c, c["site_a"], "steward")["preview_token"]
    assert client.patch(f"/teams/{c['site_a'].id}", json={"ceiling": "steward", "preview_token": token},
                        headers=headers(c["maureen"])).status_code == 200
    raised = _audit(db_session, "user.acting_role_raised")
    assert c["ben"].id in {e.details["subject_id"] for e in raised}
    assert all(e.details["cause"] == "ceiling" for e in raised)
    after_raise = len(_notes(db_session, c["mia"], alerts.ALERT_TYPE))
    assert after_raise > before, "a raise alerts the other Masters"
    assert teams_access.acting_role(db_session, c["ben"]) == Role.steward
    token = _preview(client, c, c["site_a"], "staff")["preview_token"]
    assert client.patch(f"/teams/{c['site_a'].id}", json={"ceiling": "staff", "preview_token": token},
                        headers=headers(c["maureen"])).status_code == 200
    assert len(_notes(db_session, c["mia"], alerts.ALERT_TYPE)) == after_raise, "a lowering alerts nobody"
    assert teams_access.acting_role(db_session, c["ben"]) == Role.staff


# --- membership rules -------------------------------------------------------------------


def test_removing_someones_last_team_is_409_with_the_name(client, db_session):
    c = clinic(db_session)
    resp = client.delete(f"/teams/{c['prior_auth'].id}/members/{c['luis'].id}", headers=headers(c["maureen"]))
    assert resp.status_code == 409 and "Luis" in resp.json()["detail"]
    ok = client.delete(f"/teams/{c['site_a'].id}/members/{c['ana'].id}", headers=headers(c["maureen"]))
    assert ok.status_code == 204
    assert _audit(db_session, "team.member_removed")[-1].details == {"team_id": c["site_a"].id,
                                                                      "subject_id": c["ana"].id}


def test_archiving_someones_last_team_is_409(client, db_session):
    c = clinic(db_session)
    resp = client.post(f"/teams/{c['prior_auth'].id}/archive", json={"destination_team_id": c["triage"].id},
                       headers=headers(c["maureen"]))
    assert resp.status_code == 409 and "Luis" in resp.json()["detail"]


def test_archive_needs_a_destination_when_it_has_tickets_or_routes(client, db_session):
    c = clinic(db_session)
    add_member(db_session, c["referrals"], c["luis"])
    db_session.commit()
    assert client.post(f"/teams/{c['prior_auth'].id}/archive", json={},
                       headers=headers(c["maureen"])).status_code == 422
    t = _file(client, c["dev"], category="prior_auth")
    resp = client.post(f"/teams/{c['prior_auth'].id}/archive", json={"destination_team_id": c["referrals"].id},
                       headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(SupportTicket, t["id"]).team_id == c["referrals"].id
    assert db_session.get(TicketRoute, (c["org"].id, "prior_auth")).team_id == c["referrals"].id
    ev = _audit(db_session, "team.archived")[-1].details
    assert ev == {"team_id": c["prior_auth"].id, "destination_team_id": c["referrals"].id, "moved_count": 1}


def test_create_user_and_master_demotion_need_team_ids(client, db_session):
    c = clinic(db_session)
    resp = client.post("/users", json={"username": "newbie", "role": "staff"}, headers=headers(c["maureen"]))
    assert resp.status_code == 422
    ok = client.post("/users", json={"username": "newbie", "role": "staff", "team_ids": [c["prior_auth"].id]},
                     headers=headers(c["maureen"]))
    assert ok.status_code == 201, ok.text
    newbie = db_session.query(User).filter(User.username == "newbie").one()
    assert teams_access.acting_role(db_session, newbie) == Role.staff
    demote = client.patch(f"/users/{c['mia'].id}", json={"role": "staff"}, headers=headers(c["maureen"]))
    assert demote.status_code == 422
    demote = client.patch(f"/users/{c['mia'].id}", json={"role": "staff", "team_ids": [c["referrals"].id]},
                          headers=headers(c["maureen"]))
    assert demote.status_code == 200, demote.text
    assert teams_access.acting_role(db_session, c["mia"]) == Role.staff
    empty = client.patch(f"/users/{c['dev'].id}", json={"team_ids": []}, headers=headers(c["maureen"]))
    assert empty.status_code == 409


def test_other_clinics_team_ids_are_the_identical_400(client, db_session):
    c = clinic(db_session)
    other = make_org(db_session)
    foreign = make_team(db_session, other, "Elsewhere", "staff")
    db_session.commit()
    for tid in (foreign.id, "no-such-team"):
        resp = client.post("/users", json={"username": f"x{tid[:4]}", "role": "staff", "team_ids": [tid]},
                           headers=headers(c["maureen"]))
        assert (resp.status_code, resp.json()["detail"]) == (400, "That team was not found")
    assert client.put(f"/teams/{foreign.id}/members/{c['dev'].id}", json={},
                      headers=headers(c["maureen"])).status_code == 404
    assert client.put("/ticket-routes", json={"question": foreign.id},
                      headers=headers(c["maureen"])).json()["detail"] == "That team was not found"


def test_no_member_row_on_the_triage_row(client, db_session):
    c = clinic(db_session)
    resp = client.put(f"/teams/{c['triage'].id}/members/{c['dev'].id}", json={}, headers=headers(c["maureen"]))
    assert resp.status_code == 409
    with pytest.raises(IntegrityError):
        db_session.execute(insert(TeamMember.__table__).values(
            org_id=c["org"].id, team_id=c["triage"].id, user_id=c["dev"].id, team_kind="master_triage",
            is_lead=False))
        db_session.flush()
    db_session.rollback()
    with pytest.raises(IntegrityError):
        db_session.execute(insert(TeamMember.__table__).values(
            org_id=c["org"].id, team_id=c["triage"].id, user_id=c["dev"].id, team_kind="team", is_lead=False))
        db_session.flush()
    db_session.rollback()


def test_the_triage_row_is_never_archived(client, db_session):
    c = clinic(db_session)
    assert client.post(f"/teams/{c['triage'].id}/archive", json={},
                       headers=headers(c["maureen"])).status_code == 409
    c["triage"].archived_at = datetime.now(timezone.utc)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_placing_someone_takes_them_off_all_staff(client, db_session):
    c = clinic(db_session)
    all_staff = make_team(db_session, c["org"], "All staff", "steward", kind="all_staff")
    newcomer = make_user(db_session, c["org"], "steward")
    add_member(db_session, all_staff, newcomer)
    db_session.commit()
    assert teams_access.acting_role(db_session, newcomer) == Role.steward
    resp = client.put(f"/teams/{c['prior_auth'].id}/members/{newcomer.id}", json={"is_lead": True},
                      headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_lead"] is True
    db_session.expire_all()
    assert db_session.get(TeamMember, (all_staff.id, newcomer.id)) is None
    assert teams_access.acting_role(db_session, newcomer) == Role.staff
    lowered = [e.details for e in _audit(db_session, "user.acting_role_lowered")]
    assert {"subject_id": newcomer.id, "username": newcomer.username, "previous": "steward",
            "current": "staff", "cause": "membership"} in lowered
    assert client.put(f"/teams/{all_staff.id}/members/{c['dev'].id}", json={},
                      headers=headers(c["maureen"])).status_code == 409


def test_adding_to_an_advanced_team_grants_and_alerts(client, db_session):
    c = clinic(db_session)
    before = len(_notes(db_session, c["mia"], alerts.ALERT_TYPE))
    resp = client.put(f"/teams/{c['referrals'].id}/members/{c['ben'].id}", json={}, headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    assert teams_access.acting_role(db_session, c["ben"]) == Role.steward
    assert len(_notes(db_session, c["mia"], alerts.ALERT_TYPE)) == before + 1
    raised = _audit(db_session, "user.acting_role_raised")[-1].details
    assert raised["cause"] == "membership"
    assert len(_notes(db_session, c["ben"], "team_access_changed")) == 1


def test_a_lead_needs_basic_there(client, db_session):
    c = clinic(db_session)
    resp = client.put(f"/teams/{c['front'].id}/members/{c['rosa'].id}", json={"is_lead": True},
                      headers=headers(c["maureen"]))
    assert resp.status_code == 409
    ok = client.put(f"/teams/{c['referrals'].id}/members/{c['dev'].id}", json={"is_lead": True},
                    headers=headers(c["maureen"]))
    assert ok.status_code == 200
    assert _audit(db_session, "team.lead_changed")[-1].details == {
        "team_id": c["referrals"].id, "subject_id": c["dev"].id, "is_lead": True}


def test_put_ticket_routes(client, db_session):
    c = clinic(db_session)
    resp = client.put("/ticket-routes", json={"question": c["prior_auth"].id}, headers=headers(c["maureen"]))
    assert resp.status_code == 200, resp.text
    assert db_session.get(TicketRoute, (c["org"].id, "question")).team_id == c["prior_auth"].id
    ev = _audit(db_session, "ticket_route.changed")[-1].details
    assert ev == {"category": "question", "from_team_id": c["referrals"].id, "to_team_id": c["prior_auth"].id,
                  "reason": "set"}
    assert client.put("/ticket-routes", json={"bug": c["prior_auth"].id},
                      headers=headers(c["maureen"])).status_code == 422
    lite = client.put("/ticket-routes", json={"question": c["front"].id}, headers=headers(c["maureen"]))
    assert lite.status_code == 409 and "Site B front desk" in lite.json()["detail"]


@pytest.mark.parametrize("bad", ["", "   "])
def test_put_ticket_routes_refuses_an_empty_team_id(client, db_session, bad):
    """An empty team id is a plain 422 (never a 500 from None.id) that does not
    echo the input, and nothing is written."""
    c = clinic(db_session)
    before = db_session.get(TicketRoute, (c["org"].id, "data_problem")).team_id
    n_audit = len(_audit(db_session, "ticket_route.changed"))
    for body in ({"data_problem": bad}, {"question": c["prior_auth"].id, "data_problem": bad}):
        resp = client.put("/ticket-routes", json=body, headers=headers(c["maureen"]))
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == "A team id is expected."
    db_session.expire_all()
    assert db_session.get(TicketRoute, (c["org"].id, "data_problem")).team_id == before
    assert db_session.get(TicketRoute, (c["org"].id, "question")).team_id == c["referrals"].id
    assert len(_audit(db_session, "ticket_route.changed")) == n_audit


# --- the team tables refuse a cross-clinic pair at the database --------------------------


def test_cross_clinic_pairs_fail_at_the_database(db_session):
    a = clinic(db_session)
    b = clinic(db_session)
    with pytest.raises(IntegrityError):
        db_session.execute(insert(TeamMember.__table__).values(
            org_id=a["org"].id, team_id=b["referrals"].id, user_id=a["dev"].id, team_kind="team", is_lead=False))
        db_session.flush()
    db_session.rollback()
    with pytest.raises(IntegrityError):
        db_session.execute(insert(TicketRoute.__table__).values(
            org_id=a["org"].id, category="question", team_id=b["referrals"].id))
        db_session.flush()
    db_session.rollback()
    # A ticket event or a vendor request pairing clinic A with clinic B's ticket.
    from app.models import TicketEvent, VendorRequest
    t_b = ticket_flow.file_ticket(db_session, org_id=b["org"].id, raiser=b["rosa"], category="data_problem",
                                  subject="s", body="b")
    db_session.commit()
    with pytest.raises(IntegrityError):
        db_session.execute(insert(TicketEvent.__table__).values(
            org_id=a["org"].id, ticket_id=t_b.id, type="moved", actor_kind="system"))
        db_session.flush()
    db_session.rollback()
    with pytest.raises(IntegrityError):
        db_session.execute(insert(VendorRequest.__table__).values(
            id="vr-x", org_id=a["org"].id, ticket_id=t_b.id, ticket_number=1, category="bug",
            ticket_state="open", status="sent"))
        db_session.flush()
    db_session.rollback()


# --- no self-heal of All staff ------------------------------------------------------------


def test_all_staff_is_never_recreated_or_refilled(client, db_session):
    c = clinic(db_session)
    all_staff = make_team(db_session, c["org"], "All staff", "steward", kind="all_staff")
    db_session.commit()
    assert client.post(f"/teams/{all_staff.id}/archive", json={}, headers=headers(c["maureen"])).status_code == 200
    teams_before = db_session.query(Team).count()
    members_before = db_session.query(TeamMember).count()
    _file(client, c["rosa"])
    assert db_session.query(Team).count() == teams_before
    assert db_session.query(TeamMember).count() == members_before
    with pytest.raises(IntegrityError):
        make_team(db_session, c["org"], "All staff again", "steward", kind="all_staff")
    db_session.rollback()


# --- the support identity is never shown or counted ---------------------------------------


def test_team_path_ids_of_another_clinic_are_404(client, db_session):
    """PUT and DELETE /teams/{team_id}/members/{user_id} carry two object ids;
    another clinic's team id or user id is the same 404 either way."""
    a = clinic(db_session)
    b = clinic(db_session)
    for team_id, user_id in ((b["referrals"].id, a["dev"].id), (a["referrals"].id, b["dev"].id),
                             (b["referrals"].id, b["dev"].id)):
        assert client.put(f"/teams/{team_id}/members/{user_id}", json={},
                          headers=headers(a["maureen"])).status_code == 404
        assert client.delete(f"/teams/{team_id}/members/{user_id}",
                             headers=headers(a["maureen"])).status_code == 404
