"""`POST /requests/addition`.

A steward or Master asks for an insurer, a specialty or a town to be added to the standard lists. One transaction
makes a support ticket (category `addition`, Master triage), its first message (the text, through phi_guard as every
ticket text is), a `vendor_requests` row carrying `addition_kind`, and the content-free `ticket_received` alert.

Every name and value here is synthetic; no health center is named."""
from __future__ import annotations

import pytest

from app import alerts
from app.models import SupportTicket, TicketMessage, VendorRequest

from ._teams_helpers import clinic, headers


TEXT = "SYNTHETIC Qqadditiontext Northwind Health"
ROUTE = "/requests/addition"


@pytest.fixture(autouse=True)
def _real_savepoints(sqlite_real_savepoints):
    """The ticket insert runs inside a savepoint: SQLite must begin before it."""


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


def _post(client, who, body):
    return client.post(ROUTE, json=body, headers=headers(who))


@pytest.mark.parametrize("who", ["priya", "maureen"])
@pytest.mark.parametrize("kind", ["insurer", "specialty", "town"])
def test_steward_and_owner_get_201(client, db_session, c, who, kind):
    resp = _post(client, c[who], {"kind": kind, "text": TEXT})
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    req = db_session.query(VendorRequest).one()
    assert req.addition_kind == kind
    assert req.org_id == c["org"].id and req.category == "addition" and req.status == "sent"
    ticket = db_session.get(SupportTicket, req.ticket_id)
    assert ticket.category == "addition" and ticket.team_id == c["triage"].id
    msgs = db_session.query(TicketMessage).filter(TicketMessage.ticket_id == ticket.id).all()
    assert [m.body for m in msgs] == [TEXT]


@pytest.mark.parametrize("who", ["dev", "luis", "rosa"])
def test_staff_and_lite_get_403_and_nothing_is_written(client, db_session, c, who):
    resp = _post(client, c[who], {"kind": "town", "text": TEXT})
    assert resp.status_code == 403
    assert db_session.query(VendorRequest).count() == 0
    assert db_session.query(SupportTicket).count() == 0


def test_signed_out_is_refused(client, db_session, c):
    assert client.post(ROUTE, json={"kind": "town", "text": TEXT}).status_code in (401, 403)
    assert db_session.query(VendorRequest).count() == 0


@pytest.mark.parametrize("kind", ["office", "", "Insurer", "plan", None])
def test_a_kind_outside_the_three_is_400(client, db_session, c, kind):
    resp = _post(client, c["priya"], {"kind": kind, "text": TEXT})
    assert resp.status_code == 400, resp.text
    assert db_session.query(VendorRequest).count() == 0 and db_session.query(SupportTicket).count() == 0


def test_a_missing_kind_is_400(client, db_session, c):
    assert _post(client, c["priya"], {"text": TEXT}).status_code == 400


@pytest.mark.parametrize("text", ["", "   ", "x" * 121])
def test_text_bounds_refuse_empty_and_over_120(client, db_session, c, text):
    resp = _post(client, c["priya"], {"kind": "insurer", "text": text})
    assert resp.status_code in (400, 422), resp.text
    assert db_session.query(VendorRequest).count() == 0 and db_session.query(SupportTicket).count() == 0


@pytest.mark.parametrize("text", ["a", "x" * 120])
def test_text_bounds_accept_1_and_120(client, db_session, c, text):
    assert _post(client, c["priya"], {"kind": "specialty", "text": text}).status_code == 201


def test_text_runs_phi_guard(client, db_session, c):
    resp = _post(client, c["priya"], {"kind": "insurer", "text": "SYNTHETIC SSN 000-00-0000"})
    assert resp.status_code == 422, resp.text
    assert "000-00-0000" not in resp.text
    assert db_session.query(VendorRequest).count() == 0 and db_session.query(SupportTicket).count() == 0
    assert db_session.query(TicketMessage).count() == 0


def test_lines_are_optional_and_checked(client, db_session, c):
    ok = _post(client, c["priya"], {"kind": "insurer", "text": TEXT, "lines": ["Commercial", "Medicaid"]})
    assert ok.status_code == 201, ok.text
    db_session.expire_all()
    ticket = db_session.get(SupportTicket, db_session.query(VendorRequest).one().ticket_id)
    body = db_session.query(TicketMessage).filter(TicketMessage.ticket_id == ticket.id).one().body
    assert body.startswith(TEXT) and "Commercial" in body and "Medicaid" in body
    for bad in ({"lines": "Commercial"}, {"lines": ["Bogus"]}, {"lines": ["Commercial"] * 9},
                {"lines": ["SYNTHETIC SSN 000-00-0000"]}):
        assert _post(client, c["priya"], {"kind": "insurer", "text": TEXT, **bad}).status_code in (400, 422), bad


def test_extra_keys_are_refused(client, db_session, c):
    resp = _post(client, c["priya"], {"kind": "town", "text": TEXT, "org_id": "x"})
    assert resp.status_code in (400, 422)
    assert db_session.query(VendorRequest).count() == 0


def test_the_alert_is_content_free_and_written_after_the_commit(client, db_session, c, caplog):
    with caplog.at_level("WARNING", logger="app.alerts"):
        assert _post(client, c["priya"], {"kind": "town", "text": TEXT}).status_code == 201
    lines = [r.getMessage() for r in caplog.records if r.name == "app.alerts" and "ticket_received" in r.getMessage()]
    assert len(lines) == 1 and TEXT not in lines[0]


def test_the_raiser_sees_their_ticket_but_another_clinic_does_not(client, db_session, c):
    other = clinic(db_session)
    assert _post(client, c["priya"], {"kind": "town", "text": TEXT}).status_code == 201
    tid = db_session.query(VendorRequest).one().ticket_id
    assert client.get(f"/tickets/{tid}", headers=headers(c["priya"])).status_code == 200
    assert client.get(f"/tickets/{tid}", headers=headers(other["maureen"])).status_code == 404


def test_the_category_is_master_only_by_default():
    from app.models import MASTER_ONLY_CATEGORIES, SHARED_CATEGORIES
    assert "addition" in MASTER_ONLY_CATEGORIES and "addition" not in SHARED_CATEGORIES

