"""Deleting a user: what the database sweeps, what it preserves, and that the
API keeps working over what is left.

Production Postgres enforces every foreign key onto users.id, so a bare delete
of an account that owned notes, filters, tickets or usage events would raise
ForeignKeyViolation and answer 500 -- and SQLite with FK enforcement off would
never show it. The shared engine applies `PRAGMA foreign_keys=ON`, so these
tests run on the shared fixtures and only the seed below is their own. With
enforcement on, SQLite honors the ON DELETE actions the models declare, so
what happens here is what happens in production.

The semantics under test (the ON DELETE actions on the models):
private rows (personal notes, saved filters, notifications) cascade away with
the account; org records (tickets, ticket messages, change requests, usage
events) survive with the reference nulled, and ticket threads keep the
author's name, frozen at deletion time.
"""
import pytest

from app.models import (
    ChangeRequest,
    Notification,
    Office,
    OfficeClosure,
    Organization,
    PersonalNote,
    Role,
    SavedFilter,
    Snapshot,
    SupportTicket,
    TicketMessage,
    UsageEvent,
    User,
)

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")
STEWARD = auth_headers("steward@example.org")


@pytest.fixture()
def seeded(db_session):
    """Overrides the directory seed in conftest.py: an org where the doomed
    account has left every kind of footprint -- private rows that should vanish
    with it, and org records that must not."""
    org = Organization(name="Example Demo Org 2", slug="abc")
    db_session.add(org)
    db_session.flush()

    owner = User(org_id=org.id, username="owner", email="owner@example.org",
                 auth_email="owner@example.org", role=Role.owner, display_name="Olive Owner")
    steward = User(org_id=org.id, username="steward", email="steward@example.org",
                   auth_email="steward@example.org", role=Role.steward)
    victim = User(org_id=org.id, username="vic", email="vic@example.org",
                  auth_email="vic@example.org", role=Role.staff, display_name="Vic Tim")
    office = Office(org_id=org.id, provider_name="Dunholt Cardiology", specialty="Cardiology")
    db_session.add_all([owner, steward, victim, office])
    db_session.flush()

    # The victim also verified the office -- the attribution FKs (verified_by,
    # snapshot created_by, closure recorded_by) blocked the delete exactly like
    # the owned rows did.
    office.verified_by_id = victim.id
    db_session.add_all([
        # Private: unreachable without their owner, expected to cascade away.
        PersonalNote(user_id=victim.id, office_id=office.id, text="ask for Sandra at the desk"),
        SavedFilter(user_id=victim.id, name="peds cardio", filters={"specialty": "Cardiology"}),
        Notification(user_id=victim.id, type="change_request_approved", payload={}),
        # Org records: expected to survive the account.
        UsageEvent(org_id=org.id, user_id=victim.id, event_type="search", details={}),
        ChangeRequest(org_id=org.id, submitted_by=victim.id, change_type="update",
                      office_id=office.id, payload={"phone": "262-555-0100"}),
        Snapshot(org_id=org.id, action="test", created_by=victim.id, payload={}),
        OfficeClosure(office_id=office.id, reason="retired", recorded_by_id=victim.id),
    ])

    ticket = SupportTicket(org_id=org.id, user_id=victim.id,
                           category="data_problem", subject="Fax number bounces")
    db_session.add(ticket)
    db_session.flush()
    db_session.add_all([
        TicketMessage(ticket_id=ticket.id, author_id=victim.id, body="The fax rings a fro-yo shop."),
        TicketMessage(ticket_id=ticket.id, author_id=owner.id, body="Checking with the practice."),
    ])
    db_session.commit()

    return {"org": org, "owner": owner, "steward": steward, "victim": victim,
            "office": office, "ticket": ticket}


def delete_victim(client, seeded):
    r = client.delete(f"/users/{seeded['victim'].id}", headers=OWNER)
    assert r.status_code == 204, r.text


def test_delete_survives_a_full_footprint(client, db_session, seeded):
    """The headline regression: with FKs enforced, deleting an account that
    owns rows in every referencing table is a 204, not a 500."""
    delete_victim(client, seeded)
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "vic").first() is None


def test_private_rows_go_with_the_account(client, db_session, seeded):
    victim_id = seeded["victim"].id
    delete_victim(client, seeded)
    db_session.expire_all()

    assert db_session.query(PersonalNote).count() == 0
    assert db_session.query(SavedFilter).count() == 0
    assert db_session.query(Notification).filter(Notification.user_id == victim_id).count() == 0


def test_org_records_survive_with_the_reference_nulled(client, db_session, seeded):
    owner_id = seeded["owner"].id
    delete_victim(client, seeded)
    db_session.expire_all()

    # The search they ran is still in the activity log, actor anonymized.
    search = db_session.query(UsageEvent).filter(UsageEvent.event_type == "search").one()
    assert search.user_id is None

    # The audit trail still says who deleted whom, by name.
    deleted = db_session.query(UsageEvent).filter(UsageEvent.event_type == "user.deleted").one()
    assert deleted.user_id == owner_id
    assert deleted.details["username"] == "vic"

    cr = db_session.query(ChangeRequest).one()
    assert cr.submitted_by is None

    # Attribution survives as a row, anonymized -- same rule as the log.
    assert db_session.query(Office).one().verified_by_id is None
    assert db_session.query(Snapshot).one().created_by is None
    assert db_session.query(OfficeClosure).one().recorded_by_id is None

    ticket = db_session.query(SupportTicket).one()
    assert ticket.user_id is None
    assert ticket.submitted_by_name == "Vic Tim"

    victim_msg, owner_msg = db_session.query(TicketMessage).order_by(TicketMessage.id).all()
    assert victim_msg.author_id is None
    assert victim_msg.author_name == "Vic Tim"
    assert owner_msg.author_id == owner_id
    assert owner_msg.author_name is None  # live accounts stay live-resolved


def test_orphaned_ticket_still_renders_and_takes_replies(client, db_session, seeded):
    """The thread keeps who-said-what, and replying to it neither crashes nor
    writes a notification into an inbox that no longer exists."""
    ticket_id = seeded["ticket"].id
    delete_victim(client, seeded)

    queue = client.get("/tickets", params={"view": "all"}, headers=OWNER)
    assert queue.status_code == 200
    assert queue.json()[0]["submitted_by"] == "Vic Tim"
    assert queue.json()[0]["user_id"] is None

    detail = client.get(f"/tickets/{ticket_id}", headers=OWNER)
    assert detail.status_code == 200
    first, second = detail.json()["messages"]
    assert first["author_name"] == "Vic Tim"
    assert first["from_submitter"] is True
    assert second["author_name"] == "Olive Owner"
    assert second["from_submitter"] is False

    reply = client.post(f"/tickets/{ticket_id}/messages",
                        json={"body": "Practice confirmed; number corrected."}, headers=OWNER)
    assert reply.status_code == 201, reply.text
    db_session.expire_all()
    assert db_session.query(Notification).count() == 0

    # A Master resolves with a reply.
    resolve = client.post(f"/tickets/{ticket_id}/resolve", json={"reply": "Resolved."}, headers=OWNER)
    assert resolve.status_code == 200, resolve.text


def test_orphaned_change_request_can_still_be_decided(client, db_session, seeded):
    cr_id = db_session.query(ChangeRequest).one().id
    delete_victim(client, seeded)

    r = client.post(f"/change-requests/{cr_id}/reject", headers=STEWARD)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "Rejected"
    assert r.json()["submitted_by"] == ""  # no account left to name

    db_session.expire_all()
    assert db_session.query(Notification).count() == 0  # nobody left to notify
