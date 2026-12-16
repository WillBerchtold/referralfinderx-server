"""The tickets routes: filing, the views, the counts, visibility, the
detail page, and what a client may and may not send. The permission matrix,
column by column, is tests/test_ticket_tiers.py."""
import pytest

from app import ticket_flow
from app.models import SupportTicket, TicketMessage, UsageEvent

from ._teams_helpers import clinic, headers, make_org, make_user
from .conftest import auth_headers

VIEWS = ("for_me", "raised", "team", "triage", "overdue", "all")


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


def _post(client, who, **body):
    payload = {"category": "data_problem", "subject": "Wrong phone or fax: Brindlecove Cardiology",
               "body": "The fax bounces."}
    payload.update(body)
    return client.post("/tickets", json=payload, headers=headers(who))


def _file(client, who, **body):
    resp = _post(client, who, **body)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- filing -----------------------------------------------------------------------------


def test_any_role_files_and_sees_where_it_went(client, c):
    for who in ("rosa", "dev", "priya", "maureen"):
        body = _file(client, c[who])
        assert body["status"] == "open"
        assert body["team_name"] == "Referrals"
        assert body["number"] >= 1
        assert body["submitted_by"] == c[who].display_name
    assert client.post("/tickets", json={"category": "bug", "body": "b"}).status_code == 401


def test_org_status_number_and_holder_are_never_taken_from_the_client(client, db_session, c):
    other = make_org(db_session)
    db_session.commit()
    body = _file(client, c["rosa"], org_id=other.id, status="resolved", number=999, assignee_id=c["dev"].id,
                 escalated_at="2020-01-01T00:00:00Z")
    t = db_session.get(SupportTicket, body["id"])
    assert (t.org_id, t.status, t.assignee_id, t.escalated_at) == (c["org"].id, "open", None, None)
    assert t.number != 999


def test_a_blank_subject_takes_the_category_label(client, c):
    body = _file(client, c["rosa"], subject="  ", category="question")
    assert body["subject"] == "How do I...? (using ReferralFinderX)"


def test_ceilings_and_blanks(client, c):
    assert _post(client, c["rosa"], subject="x" * 201).status_code == 422
    assert _post(client, c["rosa"], body="x" * 4001).status_code == 422
    assert _post(client, c["rosa"], body="   ").status_code == 400
    assert _post(client, c["rosa"], category="gossip").status_code == 422


def test_filing_writes_a_created_event_and_no_audit_row(client, db_session, c):
    body = _file(client, c["rosa"])
    assert [e["type"] for e in body["events"]] == ["created"]
    assert db_session.query(UsageEvent).filter(UsageEvent.event_type.like("ticket.%")).count() == 0


# --- visibility ----------------------------------------------------------------


def test_who_reads_a_ticket(client, c):
    t = _file(client, c["rosa"])
    for who in ("rosa", "dev", "priya", "ana", "maureen"):
        assert client.get(f"/tickets/{t['id']}", headers=headers(c[who])).status_code == 200, who
    for who in ("luis", "ben"):
        resp = client.get(f"/tickets/{t['id']}", headers=headers(c[who]))
        assert (resp.status_code, resp.json()["detail"]) == (404, "Ticket not found"), who


def test_after_a_move_the_old_team_gets_404_and_the_raiser_still_reads_it(client, c):
    t = _file(client, c["rosa"])
    resp = client.post(f"/tickets/{t['id']}/move", json={"team_id": c["prior_auth"].id}, headers=headers(c["priya"]))
    assert resp.status_code == 200
    assert resp.json()["notice"] == "Moved to Prior auth. It leaves your queue."
    assert resp.json()["can_still_read"] is False
    assert client.get(f"/tickets/{t['id']}", headers=headers(c["dev"])).status_code == 404
    assert client.get(f"/tickets/{t['id']}", headers=headers(c["rosa"])).status_code == 200
    assert client.get(f"/tickets/{t['id']}", headers=headers(c["luis"])).status_code == 200


def test_notes_never_reach_a_raiser_only_response_or_a_list(client, c):
    t = _file(client, c["rosa"])
    assert client.post(f"/tickets/{t['id']}/messages", json={"body": "Internal: old fax", "kind": "note"},
                       headers=headers(c["dev"])).status_code == 201
    raiser = client.get(f"/tickets/{t['id']}", headers=headers(c["rosa"]))
    assert "Internal: old fax" not in raiser.text
    assert raiser.json()["message_count"] == 1
    for view in ("raised", "for_me"):
        assert "Internal: old fax" not in client.get("/tickets", params={"view": view}, headers=headers(c["rosa"])).text
    worker = client.get(f"/tickets/{t['id']}", headers=headers(c["dev"])).json()
    assert [m["kind"] for m in worker["messages"]] == ["reply", "note"]


def test_another_clinics_ticket_is_404_on_every_route(client, db_session, c):
    other = clinic(db_session)
    t = _file(client, other["rosa"])
    for method, path, body in (("get", "", None), ("post", "/messages", {"body": "x"}), ("post", "/take", None),
                               ("post", "/resolve", {"reply": "x"}), ("post", "/withdraw", None),
                               ("post", "/seen", None), ("post", "/category", {"category": "bug"}),
                               ("post", "/assign", {"user_id": c["dev"].id}),
                               ("post", "/move", {"team_id": c["prior_auth"].id}),
                               ("post", "/send-to-triage", {"reason": "needs_master_decision"})):
        resp = client.request(method.upper(), f"/tickets/{t['id']}{path}", json=body, headers=headers(c["maureen"]))
        assert resp.status_code == 404, (path, resp.status_code, resp.text)


def test_no_filter_or_repeated_parameter_widens_a_view(client, c):
    _file(client, c["rosa"])
    _file(client, c["dev"], category="bug")
    for params in ({"view": "all"}, {"view": "triage"}, {"view": "overdue"},
                   [("view", "raised"), ("view", "all")], {"view": "team", "team_id": c["referrals"].id}):
        resp = client.get("/tickets", params=params, headers=headers(c["luis"]))
        assert resp.status_code in (200, 403, 404), params
        if resp.status_code == 200:
            assert all(t["user_id"] == c["luis"].id or t["team_id"] == c["prior_auth"].id for t in resp.json())
    repeated = client.get("/tickets", params=[("category", "question"), ("category", "bug")],
                          headers=headers(c["dev"]))
    assert all(t["category"] in ("question", "bug") for t in repeated.json())


@pytest.mark.parametrize("query", [
    # ZAP rule 40018 (SQL Injection): the exact two requests a scan sends. Both
    # are refused by the parameter patterns (team_id ^[A-Za-z0-9-]{1,64}$,
    # q ^#?\d{1,7}$) before the handler runs; ZAP compares two 422 bodies that
    # list different failing fields.
    "view=for_me&team_id=&status=&category=&q=%25&page=1&limit=50",
    "view=for_me&team_id=%25&status=&category=&q=&page=1&limit=50",
    "view=for_me&q=%25",
    "view=for_me&team_id=%25",
    "view=for_me&q=1%27%20OR%20%271%27%3D%271",
    "view=team&team_id=1%27%20OR%20%271%27%3D%271",
])
def test_ticket_list_refuses_sql_shaped_filters_before_any_query(client, db_session, c, query):
    from sqlalchemy import event
    _file(client, c["rosa"])
    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = client.get(f"/tickets?{query}", headers=headers(c["rosa"]))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 422, resp.text
    assert not [s for s in statements if "support_tickets" in s], statements

    # Control: the same listener does see a valid list's query, so the empty
    # list above means "never queried", not "not watching".
    event.listen(engine, "before_cursor_execute", record)
    try:
        ok = client.get("/tickets?view=raised", headers=headers(c["rosa"]))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert ok.status_code == 200 and ok.json()
    assert [s for s in statements if "support_tickets" in s]


# --- views and counts (including For me) ----------------------------------------------


def test_the_views(client, db_session, c):
    a = _file(client, c["rosa"])
    b = _file(client, c["rosa"], category="bug")
    raised = client.get("/tickets", params={"view": "raised"}, headers=headers(c["rosa"])).json()
    assert {t["id"] for t in raised} == {a["id"], b["id"]}
    team = client.get("/tickets", params={"view": "team", "team_id": c["referrals"].id},
                      headers=headers(c["dev"])).json()
    assert [t["id"] for t in team] == [a["id"]]
    triage = client.get("/tickets", params={"view": "triage"}, headers=headers(c["maureen"])).json()
    assert [t["id"] for t in triage] == [b["id"]]
    assert client.get("/tickets", params={"view": "triage"}, headers=headers(c["priya"])).status_code == 403
    assert client.get("/tickets", params={"view": "team", "team_id": c["referrals"].id},
                      headers=headers(c["rosa"])).status_code == 404
    mine = client.get("/tickets", params={"view": "raised"}, headers=headers(c["rosa"])).json()
    assert {t["id"] for t in mine} == {a["id"], b["id"]}


def test_for_me(client, c):
    t = _file(client, c["rosa"])
    lead = client.get("/tickets", params={"view": "for_me"}, headers=headers(c["priya"])).json()
    assert [x["id"] for x in lead] == [t["id"]]  # New in a team she leads
    assert client.get("/tickets", params={"view": "for_me"}, headers=headers(c["dev"])).json() == []
    client.post(f"/tickets/{t['id']}/messages", json={"body": "Which?", "ask_raiser": True}, headers=headers(c["dev"]))
    assert [x["id"] for x in client.get("/tickets", params={"view": "for_me"}, headers=headers(c["rosa"])).json()] \
        == [t["id"]]
    assert [x["id"] for x in client.get("/tickets", params={"view": "for_me"}, headers=headers(c["dev"])).json()] \
        == [t["id"]]
    bug = _file(client, c["rosa"], category="bug")
    assert bug["id"] in [x["id"] for x in client.get("/tickets", params={"view": "for_me"},
                                                     headers=headers(c["maureen"])).json()]


def test_summary_counts_equal_the_list_totals(client, c):
    for _ in range(3):
        _file(client, c["rosa"])
    _file(client, c["rosa"], category="bug")
    _file(client, c["dev"], category="prior_auth")
    for who in ("rosa", "dev", "priya", "luis", "maureen"):
        s = client.get("/tickets/summary", headers=headers(c[who])).json()
        total = client.get("/tickets", params={"view": "for_me"}, headers=headers(c[who]))
        assert s["for_me"] == int(total.headers["X-Total-Count"]), who
        for q in s["queues"]:
            listed = client.get("/tickets", params={"view": "team", "team_id": q["team_id"], "status": "open"},
                                headers=headers(c[who]))
            assert q["new"] == int(listed.headers["X-Total-Count"]), (who, q)
    m = client.get("/tickets/summary", headers=headers(c["maureen"])).json()
    tri = client.get("/tickets", params={"view": "triage", "status": "open"}, headers=headers(c["maureen"]))
    assert m["triage_new"] == int(tri.headers["X-Total-Count"]) == 1
    ov = client.get("/tickets", params={"view": "overdue"}, headers=headers(c["maureen"]))
    assert m["overdue"] == int(ov.headers["X-Total-Count"])
    assert client.get("/tickets/summary", headers=headers(c["rosa"])).json()["triage_new"] is None


def test_paging_and_total(client, c):
    for _ in range(5):
        _file(client, c["rosa"])
    page = client.get("/tickets", params={"view": "raised", "limit": 2, "page": 2}, headers=headers(c["rosa"]))
    assert page.headers["X-Total-Count"] == "5" and len(page.json()) == 2
    assert client.get("/tickets", params={"limit": 101}, headers=headers(c["rosa"])).status_code == 422


def test_the_number_box(client, c):
    t = _file(client, c["rosa"])
    for q in (str(t["number"]), f"#{t['number']}"):
        assert [x["id"] for x in client.get("/tickets", params={"view": "raised", "q": q},
                                            headers=headers(c["rosa"])).json()] == [t["id"]]


# --- the detail page -------------------------------------------------------------------------


def test_detail_carries_names_badges_events_and_actions(client, c):
    t = _file(client, c["rosa"])
    client.post(f"/tickets/{t['id']}/take", headers=headers(c["dev"]))
    d = client.get(f"/tickets/{t['id']}", headers=headers(c["dev"])).json()
    assert d["holder_name"] == "Dev"
    assert [e["type"] for e in d["events"]] == ["created", "taken"]
    assert d["events"][1]["actor_name"] == "Dev"
    assert "resolve" in d["actions"] and "move" not in d["actions"] and "send_to_triage" in d["actions"]
    raiser = client.get(f"/tickets/{t['id']}", headers=headers(c["rosa"])).json()
    assert set(raiser["actions"]) == {"reply", "withdraw", "resolve"}
    # The contributor badges are gone: no name carries a mark any more.
    assert not any(k.endswith(("_badge", "_crown")) for k in d)


def test_a_deleted_raisers_name_is_frozen(client, db_session, c):
    t = _file(client, c["rosa"])
    assert client.delete(f"/users/{c['rosa'].id}", headers=headers(c["maureen"])).status_code == 204
    d = client.get(f"/tickets/{t['id']}", headers=headers(c["maureen"])).json()
    assert d["submitted_by"] == "Rosa"
    assert d["messages"][0]["author_name"] == "Rosa"
    assert d["events"][0]["actor_name"] == "Rosa" and d["events"][0]["actor_id"] is None
    reply = client.post(f"/tickets/{t['id']}/messages", json={"body": "Done"}, headers=headers(c["dev"]))
    assert reply.status_code == 201
    ask = client.post(f"/tickets/{t['id']}/messages", json={"body": "?", "ask_raiser": True},
                      headers=headers(c["dev"]))
    assert ask.status_code == 409


def test_the_removed_routes_are_gone(client, c):
    t = _file(client, c["rosa"])
    assert client.patch(f"/tickets/{t['id']}", json={"status": "resolved"},
                        headers=headers(c["maureen"])).status_code == 405
    assert client.post(f"/tickets/{t['id']}/escalate", headers=headers(c["dev"])).status_code in (404, 405)


def test_the_seeded_unteamed_clinic_still_works(client, seeded):
    """The shared fixture's clinic has no teams: routed tickets go to Master
    triage, and people act at their granted role (teams_access docstring)."""
    resp = client.post("/tickets", json={"category": "question", "subject": "s", "body": "b"},
                       headers=auth_headers("staff@example.org"))
    assert resp.status_code == 201
    assert resp.json()["team_name"] == "Master triage"
    assert client.get(f"/tickets/{resp.json()['id']}", headers=auth_headers("owner@example.org")).status_code == 200
    assert client.get(f"/tickets/{resp.json()['id']}", headers=auth_headers("steward@example.org")).status_code == 404


# --- answers derived when read ---


def test_deleting_everyone_who_touched_a_ticket_or_a_team_succeeds(client, db_session, c):
    from app.models import Team, TeamMember, TicketEvent, TicketRoute

    # Ana escalates, Priya holds and moves, Dev raises a waiting ticket, and
    # Mia created a team, added a member and set a route.
    t1 = _file(client, c["rosa"])
    client.post(f"/tickets/{t1['id']}/take", headers=headers(c["ana"]))
    client.post(f"/tickets/{t1['id']}/send-to-triage", json={"reason": "needs_master_decision"},
                headers=headers(c["ana"]))
    t2 = _file(client, c["rosa"])
    client.post(f"/tickets/{t2['id']}/take", headers=headers(c["priya"]))
    t3 = _file(client, c["dev"])
    client.post(f"/tickets/{t3['id']}/messages", json={"body": "Which?", "ask_raiser": True},
                headers=headers(c["priya"]))
    made = client.post("/teams", json={"name": "Billing", "ceiling": "staff"}, headers=headers(c["mia"])).json()
    client.put(f"/teams/{made['id']}/members/{c['luis'].id}", json={}, headers=headers(c["mia"]))
    client.put("/ticket-routes", json={"question": made["id"]}, headers=headers(c["mia"]))
    for who in ("ana", "dev", "priya", "mia"):
        resp = client.delete(f"/users/{c[who].id}", headers=headers(c["maureen"]))
        assert resp.status_code == 204, (who, resp.text)
    db_session.expire_all()
    d1 = client.get(f"/tickets/{t1['id']}", headers=headers(c["maureen"])).json()
    assert d1["escalated_by"] == "" and d1["escalated_at"] is not None
    sent = next(e for e in d1["events"] if e["type"] == "sent_to_triage")
    assert sent["actor_name"] == "Ana" and sent["actor_id"] is None
    t2_row = db_session.get(SupportTicket, t2["id"])
    assert (t2_row.status, t2_row.assignee_id) == ("open", None)
    t3_row = db_session.get(SupportTicket, t3["id"])
    assert t3_row.status in ("open", "in_progress")
    assert db_session.query(TicketEvent).filter(TicketEvent.ticket_id == t3["id"],
                                                TicketEvent.type == "raiser_gone").count() == 1
    assert db_session.get(Team, made["id"]).created_by_id is None
    assert db_session.get(TeamMember, (made["id"], c["luis"].id)).added_by_id is None
    assert db_session.get(TicketRoute, (c["org"].id, "question")).updated_by_id is None
    import ticket_integrity
    assert ticket_integrity.check(db_session, c["org"].id)["problems"] == []
