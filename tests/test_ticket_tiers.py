"""The permission matrix, column by column.

Columns: R the raiser on their own ticket (Rosa, Lite); L someone below
Master outside the owning team who is not the raiser (Luis, Basic on Prior
auth); B Basic in the owning team (Dev); A Advanced in the owning team
(Priya); M a Master (Maureen). "404" means cannot see it; "403" can see it,
cannot do this.

Every cell starts from a fresh ticket Rosa filed into Referrals.
"""
import pytest

from app import ticket_flow

from ._teams_helpers import clinic, headers

COLUMNS = ("rosa", "luis", "dev", "priya", "maureen")
OK = "ok"

ACTIONS = {
    #                     R      L    B     A     M
    "read":              (OK,   404, OK,   OK,   OK),
    "reply":             (OK,   404, OK,   OK,   OK),
    "note":              (403,  404, OK,   OK,   OK),
    "take":              (403,  404, OK,   OK,   OK),
    "ask_raiser":        (403,  404, OK,   OK,   OK),
    "resolve":           (OK,   404, OK,   OK,   OK),
    "assign":            (403,  404, 403,  OK,   OK),
    "move":              (403,  404, 403,  OK,   OK),
    "send_to_triage":    (403,  404, OK,   OK,   403),
    "change_category":   (403,  404, 403,  403,  OK),
    "team_queue":        (404,  404, OK,   OK,   OK),
}


def _file(client, c):
    resp = client.post("/tickets", json={"category": "data_problem", "subject": "Wrong fax", "body": "b"},
                       headers=headers(c["rosa"]))
    assert resp.status_code == 201
    return resp.json()["id"]


def _act(client, c, who, action, tid):
    h = headers(c[who])
    calls = {
        "read": lambda: client.get(f"/tickets/{tid}", headers=h),
        "reply": lambda: client.post(f"/tickets/{tid}/messages", json={"body": "r"}, headers=h),
        "note": lambda: client.post(f"/tickets/{tid}/messages", json={"body": "n", "kind": "note"}, headers=h),
        "take": lambda: client.post(f"/tickets/{tid}/take", headers=h),
        "ask_raiser": lambda: client.post(f"/tickets/{tid}/messages", json={"body": "?", "ask_raiser": True},
                                          headers=h),
        "resolve": lambda: client.post(f"/tickets/{tid}/resolve", json={"reply": "done"}, headers=h),
        "assign": lambda: client.post(f"/tickets/{tid}/assign", json={"user_id": c["ana"].id}, headers=h),
        "move": lambda: client.post(f"/tickets/{tid}/move", json={"team_id": c["prior_auth"].id}, headers=h),
        "send_to_triage": lambda: client.post(f"/tickets/{tid}/send-to-triage",
                                              json={"reason": "needs_master_decision"}, headers=h),
        "change_category": lambda: client.post(f"/tickets/{tid}/category", json={"category": "bug"}, headers=h),
        "team_queue": lambda: client.get("/tickets", params={"view": "team", "team_id": c["referrals"].id},
                                         headers=h),
        "release": lambda: client.post(f"/tickets/{tid}/release", headers=h),
    }
    resp = calls[action]()
    return OK if resp.status_code in (200, 201, 204) else resp.status_code


@pytest.mark.parametrize("action", sorted(ACTIONS))
def test_the_matrix(client, db_session, action):
    c = clinic(db_session)
    for who, want in zip(COLUMNS, ACTIONS[action]):
        tid = _file(client, c)
        got = _act(client, c, who, action, tid)
        assert got == want, (action, who, got)


def test_notes_are_read_only_by_workers_and_masters(client, db_session):
    c = clinic(db_session)
    tid = _file(client, c)
    client.post(f"/tickets/{tid}/messages", json={"body": "Internal only", "kind": "note"}, headers=headers(c["dev"]))
    for who, sees in (("rosa", False), ("dev", True), ("priya", True), ("maureen", True)):
        body = client.get(f"/tickets/{tid}", headers=headers(c[who])).text
        assert ("Internal only" in body) is sees, who


def test_on_someone_elses_held_ticket_basic_is_refused_and_advanced_is_not(client, db_session):
    c = clinic(db_session)
    for action in ("ask_raiser", "resolve", "release"):
        tid = _file(client, c)
        assert client.post(f"/tickets/{tid}/take", headers=headers(c["ana"])).status_code == 200
        assert _act(client, c, "dev", action, tid) == 403, action
        assert _act(client, c, "priya", action, tid) == OK, action


def test_hand_back_your_own(client, db_session):
    c = clinic(db_session)
    tid = _file(client, c)
    client.post(f"/tickets/{tid}/take", headers=headers(c["dev"]))
    assert _act(client, c, "rosa", "release", tid) == 403
    assert _act(client, c, "dev", "release", tid) == OK
