"""What ReferralFinderX does by itself reads "ReferralFinderX (automatic)" in every answer.

The organization's system account is found by its reserved username, so an account an earlier version made, whose
row still holds an earlier name, reads the same; so does a name an earlier version stored on a ticket. Stored rows
are never rewritten. Every value here is invented.
"""
from datetime import date, datetime, timezone

import pytest

from app import engine_user
from app.engine_user import ENGINE_USERNAME_PREFIX, get_or_create, is_engine_username
from app.models import ChangeRequest, OfficeClosure, SupportTicket, TicketMessage, User
from app.schemas import UserCreate
from app.sources.seed import SEED_CHANGE_TYPE, SEED_SUMMARY
from app.system_name import EARLIER_SYSTEM_NAMES, SYSTEM_NAME, shown_name

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")
#: Words a person never reads in an answer.
OLD_WORDS = ("hygiene", "engine")


def _says_no_old_word(response):
    assert response.status_code == 200, response.text[:300]
    text = response.text.lower()
    assert not [w for w in OLD_WORDS if w in text], text[:600]
    return response.json()


@pytest.fixture(params=[SYSTEM_NAME, *EARLIER_SYSTEM_NAMES])
def system(request, db_session, seeded):
    """The organization's system account, as this version makes it and as each earlier one did."""
    account = db_session.get(User, get_or_create(db_session, seeded["org"].id))
    assert account.display_name == SYSTEM_NAME
    account.display_name = request.param
    db_session.commit()
    return account


def test_the_name_is_plain():
    assert SYSTEM_NAME == "ReferralFinderX (automatic)"


@pytest.mark.parametrize("stored, shown", [
    ("Data hygiene engine", SYSTEM_NAME),
    ("ReferralFinderX data hygiene engine", SYSTEM_NAME),
    ("Jordan P. and Data hygiene engine", f"Jordan P. and {SYSTEM_NAME}"),
    (SYSTEM_NAME, SYSTEM_NAME),
    ("Data hygiene engineer", "Data hygiene engineer"),
    ("Jordan P.", "Jordan P."),
    ("", ""),
    (None, ""),
])
def test_a_stored_name_reads_under_the_one_name(stored, shown):
    assert shown_name(stored) == shown


def test_only_the_reserved_username_makes_an_account_the_system():
    assert engine_user.account_name(f"{ENGINE_USERNAME_PREFIX}abc", "Anything") == SYSTEM_NAME
    assert engine_user.account_name("dana", "Dana Whitmore") == "Dana Whitmore"
    assert engine_user.account_name("dana", None) == "dana"
    assert not is_engine_username("dana")


def test_a_suggested_change_reads_the_name_in_the_queue_and_once_decided(client, db_session, seeded, system):
    office = seeded["offices"]["cardio_pdvc"]
    row = ChangeRequest(org_id=office.org_id, submitted_by=system.id, change_type="update", office_id=office.id,
                        payload={"phone": "(262) 555-0177"}, changes_summary="Suggested by the directory source",
                        status="Pending")
    db_session.add(row)
    db_session.commit()
    queued = next(r for r in _says_no_old_word(client.get("/change-requests", headers=STEWARD)) if r["id"] == row.id)
    assert queued["submitted_by"] == SYSTEM_NAME
    approved = _says_no_old_word(client.post(f"/change-requests/{row.id}/approve", headers=STEWARD, json={}))
    assert approved["submitted_by"] == SYSTEM_NAME and approved["processed_by"] == "steward"
    for path in ("/history", f"/offices/{office.id}/history"):
        event = next(e for e in _says_no_old_word(client.get(path, headers=STEWARD))["events"] if e["id"] == row.id)
        assert event["submitted_by"] == SYSTEM_NAME, path


def test_an_office_the_source_added_closed_reads_the_name(client, db_session, seeded, system):
    office = seeded["offices"]["cardio_pdvc"]
    now = datetime.now(timezone.utc)
    row = ChangeRequest(org_id=office.org_id, submitted_by=None, change_type=SEED_CHANGE_TYPE, office_id=office.id,
                        payload={"provider_name": office.provider_name}, changes_summary=SEED_SUMMARY,
                        status="Applied", processed_at=now)
    office.is_closed = True
    db_session.add_all([row, OfficeClosure(office_id=office.id, reason="Provider retired", closed_on=date(2026, 7, 1),
                                           recorded_by_id=system.id)])
    db_session.commit()
    trail = _says_no_old_word(client.get(f"/offices/{office.id}/history", headers=STEWARD))
    assert trail["closure"]["recorded_by"] == SYSTEM_NAME
    event = next(e for e in trail["events"] if e["id"] == row.id)
    assert (event["submitted_by"], event["decided_by"], event["summary"]) == (SYSTEM_NAME, SYSTEM_NAME, SEED_SUMMARY)
    record = _says_no_old_word(client.get(f"/offices/{office.id}", headers=STAFF))
    assert record["closure"]["recorded_by"] == SYSTEM_NAME


def test_a_stamp_from_an_earlier_database_reads_the_name(client, db_session, seeded, system):
    office = seeded["offices"]["cardio_pdvc"]
    office.verified_by_id, office.verified_at = system.id, datetime.now(timezone.utc)
    db_session.commit()
    assert _says_no_old_word(client.get(f"/offices/{office.id}", headers=STAFF))["verified_by"] == SYSTEM_NAME
    trail = _says_no_old_word(client.get(f"/offices/{office.id}/history", headers=STEWARD))
    assert trail["verification"]["verified_by"] == SYSTEM_NAME


def test_names_stored_on_an_older_ticket_read_the_name_and_stay_stored(client, db_session, seeded):
    ticket = SupportTicket(org_id=seeded["org"].id, user_id=None, submitted_by_name="Data hygiene engine",
                           category="other", subject="A question about an office")
    db_session.add(ticket)
    db_session.flush()
    db_session.add_all([
        TicketMessage(ticket_id=ticket.id, author_name="Data hygiene engine", body="First message"),
        TicketMessage(ticket_id=ticket.id, author_name="Jordan P. and Data hygiene engine", body="Second message"),
    ])
    db_session.commit()
    detail = _says_no_old_word(client.get(f"/tickets/{ticket.id}", headers=OWNER))
    assert detail["submitted_by"] == SYSTEM_NAME and detail["raised_by_app"] is True
    assert [m["author_name"] for m in detail["messages"]] == [SYSTEM_NAME, f"Jordan P. and {SYSTEM_NAME}"]
    db_session.expire_all()
    assert db_session.get(SupportTicket, ticket.id).submitted_by_name == "Data hygiene engine"


def test_the_reserved_username_is_refused_without_naming_the_prefix():
    with pytest.raises(ValueError) as refused:
        UserCreate(username=f"{ENGINE_USERNAME_PREFIX}abc", role="staff")
    message = refused.value.errors()[0]["msg"]
    assert "That username is reserved. Choose another" in message
    assert not [w for w in OLD_WORDS if w in message.lower()]
