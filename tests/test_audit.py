"""
The audit trail for privileged actions.

The activity log records what people read. This trail records what anyone does to
the system: account creation, role changes, password resets, approvals and
snapshot restores (OWASP Top 10 A09, security logging and monitoring failures).

The property these tests exist to protect is not "events get written". It is
that a client cannot write them: the whole value of an audit trail is that the
records it holds were not put there by the person they describe.
"""
import pytest

from app import audit
from app.models import UsageEvent

from .conftest import auth_headers

OWNER = "owner@example.org"
STEWARD = "steward@example.org"
STAFF = "staff@example.org"


def events(db_session, event_type=None):
    q = db_session.query(UsageEvent)
    if event_type:
        q = q.filter(UsageEvent.event_type == event_type)
    return q.all()


# --- the forgery boundary ----------------------------------------------------

def test_recording_an_unknown_event_type_raises(db_session, seeded):
    """A typo would write an event nobody ever queries for -- the action would
    look audited and would not be."""
    with pytest.raises(ValueError):
        audit.record(db_session, seeded["users"]["owner"], "user.definitely_not_a_thing")


# --- user administration -----------------------------------------------------

def test_creating_a_user_is_recorded(client, seeded, db_session):
    client.post("/users", json={"username": "newperson", "role": "staff"},
                headers=auth_headers(OWNER))

    recorded = events(db_session, "user.created")
    assert len(recorded) == 1
    assert recorded[0].details["username"] == "newperson"
    assert recorded[0].user_id == seeded["users"]["owner"].id


def test_a_role_change_records_both_levels(client, seeded, db_session):
    """"Someone is now an owner" is half the story, and the half that matters
    for a privilege review is whether that was a promotion."""
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"role": "steward"}, headers=auth_headers(OWNER))

    recorded = events(db_session, "user.role_changed")
    assert len(recorded) == 1
    assert recorded[0].details["previous"] == "staff"
    assert recorded[0].details["current"] == "steward"


def test_setting_the_same_role_records_nothing(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"role": "staff"}, headers=auth_headers(OWNER))
    assert events(db_session, "user.role_changed") == []


def test_a_rename_records_both_names(client, seeded, db_session):
    """Every other record of an account -- here and in the activity log -- names
    it by the username it had at the time. This event is the only thing that
    joins the two halves of a renamed account's history back together."""
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))

    recorded = events(db_session, "user.renamed")
    assert len(recorded) == 1
    assert recorded[0].details["previous_username"] == "staff"
    assert recorded[0].details["username"] == "j.smith"
    assert recorded[0].details["subject_id"] == staff.id
    assert recorded[0].user_id == seeded["users"]["owner"].id


def test_setting_the_same_username_records_nothing(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"username": "staff"}, headers=auth_headers(OWNER))
    assert events(db_session, "user.renamed") == []


def test_a_display_name_change_on_its_own_is_not_recorded(client, seeded, db_session):
    """Unchanged precedent -- an ordinary profile edit, which anyone can already
    make of themselves through /me."""
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"display_name": "Jane Smith"}, headers=auth_headers(OWNER))
    assert events(db_session, "user.renamed") == []


def test_a_rename_that_also_changes_the_display_name_records_both(client, seeded, db_session):
    """A rename recording only half of what moved would be worse than recording
    neither, so when the two move together they ride the one event."""
    staff = seeded["users"]["staff"]
    staff.display_name = "J. Staff"
    db_session.commit()

    client.patch(f"/users/{staff.id}", json={"username": "j.smith", "display_name": "Jane Smith"},
                 headers=auth_headers(OWNER))

    recorded = events(db_session, "user.renamed")
    assert len(recorded) == 1
    assert recorded[0].details["previous_display_name"] == "J. Staff"
    assert recorded[0].details["display_name"] == "Jane Smith"


def test_a_refused_rename_records_nothing(client, seeded, db_session):
    """A name already taken -- the account keeps the one it had, and nothing
    claims otherwise."""
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "steward"}, headers=auth_headers(OWNER))

    assert resp.status_code == 409
    assert events(db_session, "user.renamed") == []


def test_disabling_and_re_enabling_are_both_recorded(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"disabled": True}, headers=auth_headers(OWNER))
    client.patch(f"/users/{staff.id}", json={"disabled": False}, headers=auth_headers(OWNER))

    assert len(events(db_session, "user.disabled")) == 1
    assert len(events(db_session, "user.enabled")) == 1


def test_revoking_sessions_is_recorded(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers(OWNER))

    recorded = events(db_session, "user.sessions_revoked")
    assert len(recorded) == 1
    assert recorded[0].details["username"] == "staff"


def test_deleting_a_user_is_recorded_with_the_name_it_had(client, seeded, db_session):
    """Recorded before the row goes, since after it the username goes with it."""
    staff = seeded["users"]["staff"]
    client.delete(f"/users/{staff.id}", headers=auth_headers(OWNER))

    recorded = events(db_session, "user.deleted")
    assert len(recorded) == 1
    assert recorded[0].details["username"] == "staff"


def test_a_password_reset_is_recorded_without_the_password(client, seeded, db_session):
    """These rows are exported to CSV. The credential must never be in one."""
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()

    resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))
    issued = resp.json()["temporary_password"]

    recorded = events(db_session, "user.password_reset")
    assert len(recorded) == 1
    assert recorded[0].details["username"] == "staff"
    assert issued not in str(recorded[0].details)


def test_a_failed_reset_records_nothing(client, seeded, db_session):
    """An account with no linked Supabase identity is refused -- and must not
    leave a record claiming a reset happened."""
    staff = seeded["users"]["staff"]
    assert staff.auth_subject is None

    resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers(OWNER))

    assert resp.status_code == 400
    assert events(db_session, "user.password_reset") == []


# --- the review queue and snapshots -----------------------------------------

def _submit(client, seeded):
    body = {
        "change_type": "update",
        "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"phone": "262-555-0123"},
        "changes_summary": "Correct the phone number",
    }
    return client.post("/change-requests", json=body, headers=auth_headers(STAFF)).json()


def test_approving_a_change_is_recorded(client, seeded, db_session):
    cr = _submit(client, seeded)
    client.post(f"/change-requests/{cr['id']}/approve", json={}, headers=auth_headers(STEWARD))

    recorded = events(db_session, "change_request.approved")
    assert len(recorded) == 1
    assert recorded[0].details["request_id"] == cr["id"]
    # Who approved it and who proposed it are different questions.
    assert recorded[0].user_id == seeded["users"]["steward"].id
    assert recorded[0].details["submitted_by"] == seeded["users"]["staff"].id


def test_rejecting_a_change_is_recorded(client, seeded, db_session):
    cr = _submit(client, seeded)
    client.post(f"/change-requests/{cr['id']}/reject", headers=auth_headers(STEWARD))

    recorded = events(db_session, "change_request.rejected")
    assert len(recorded) == 1
    assert recorded[0].details["request_id"] == cr["id"]


def test_approving_a_closure_is_recorded(client, seeded, db_session):
    body = {"change_type": "close_office", "office_id": seeded["offices"]["cardio_pdvc"].id,
            "payload": {"reason": "Practice retired"}, "changes_summary": "Close office"}
    cr = client.post("/change-requests", json=body, headers=auth_headers(STAFF)).json()
    client.post(f"/change-requests/{cr['id']}/approve", json={}, headers=auth_headers(STEWARD))

    assert len(events(db_session, "change_request.approved")) == 1


def test_restoring_a_snapshot_is_recorded(client, seeded, db_session):
    """The most powerful action in the system."""
    client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
                 headers=auth_headers(STEWARD))
    snapshots = client.get("/snapshots", headers=auth_headers(STEWARD)).json()
    assert snapshots, "expected a snapshot from the rename"

    resp = client.post(f"/snapshots/{snapshots[0]['id']}/restore", headers=auth_headers(OWNER))
    assert resp.status_code == 200

    recorded = events(db_session, "snapshot.restored")
    assert len(recorded) == 1
    assert recorded[0].details["snapshot_id"] == snapshots[0]["id"]
    assert recorded[0].details["safety_snapshot_id"]


# --- atomicity ---------------------------------------------------------------

def test_a_refused_action_leaves_no_audit_record(client, seeded, db_session):
    """The record commits with the action, not separately. An action that was
    refused must not appear to have happened."""
    owner = seeded["users"]["owner"]
    resp = client.patch(f"/users/{owner.id}", json={"disabled": True}, headers=auth_headers(OWNER))

    assert resp.status_code == 400
    assert events(db_session, "user.disabled") == []


def test_admin_events_reach_the_owner_facing_log(client, seeded):
    """The Logs tab shows these with no change of its own, because they are
    ordinary rows in the same table."""
    staff = seeded["users"]["staff"]
    client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers(OWNER))

    types = client.get("/logs/event-types", headers=auth_headers(OWNER)).json()
    assert "user.sessions_revoked" in types

    rows = client.get("/logs", headers=auth_headers(OWNER)).json()["rows"]
    assert any(r["event_type"] == "user.sessions_revoked" for r in rows)
