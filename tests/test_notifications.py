"""Completion notifications.

A change request is submitted by one person and decided by another. Before this,
the submitter could only learn the outcome by re-opening the queue and re-reading
their own rows, so a rejection with a reason attached reached nobody.

Two properties carry the weight here, and most of these tests exist for them:

1. **The notification is written in the same transaction as the decision.** A
   decision that lands without its notification leaves the submitter believing
   their request is still pending -- worse than no notifications at all, because
   they will stop checking. So a refused approval must leave no notification
   row, and a successful one must leave exactly one.
2. **A notification belongs to one account.** It is a personal inbox, not a
   second audit trail. Reads are filtered to the caller inside the query, and a
   foreign id is a 404 rather than a 403 -- a 403 would confirm the row exists.
"""
import pytest

from app.models import ChangeRequest, Notification, Office, OfficeInsuranceStatus
from app.notifications import (
    MAX_NOTIFICATION_PAYLOAD_CHARS,
    NOTIFY_TYPES,
    create_notification,
)

from .conftest import auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"
OWNER = "owner@example.org"
LITE = "lite@example.org"


def notifications_for(db_session, user):
    return (
        db_session.query(Notification)
        .filter(Notification.user_id == user.id)
        .order_by(Notification.id)
        .all()
    )


def submit_update(client, office_id, phone="262-555-0162", who=STAFF):
    return client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": phone}},
        headers=auth_headers(who),
    ).json()


# --- the helper's contract ---------------------------------------------------
# Frozen: other code calls create_notification directly.

def test_allow_list_is_exactly_the_agreed_types():
    """The client renders these and only these. A type added here without the
    matching client work reaches the user as a toast with nothing in it."""
    assert NOTIFY_TYPES == {
        "change_request_approved",
        "change_request_rejected",
        "ticket_reply",
        "ticket_status_changed",
        # Written by app/alerts.py, to Master accounts. See tests/test_alerts.py.
        "security_alert",
        # Written by the daily patient-information sweep. See app/phi_sweep.py.
        "phi_removed",
        # A batch nudge: a count and a worklist link.
        "nudges_waiting",
        # Tickets on clinic teams.
        "ticket_new",
        "ticket_moved_in",
        "ticket_escalated",
        "ticket_assigned",
        "team_access_changed",
        # Contributor badges: the tier-up pop-up.
        "contributor_tier_reached",
        # A Master's training nudge (ids only). See app/training.py.
        "training_nudge",
        # The data hygiene engine checked a request (payload carries the sentence).
        "request_checked",
    }


def test_unknown_type_is_refused(db_session, seeded):
    with pytest.raises(ValueError):
        create_notification(
            db_session, user_id=seeded["users"]["staff"].id,
            type="change_request_maybe", payload={},
        )
    assert notifications_for(db_session, seeded["users"]["staff"]) == []


@pytest.mark.parametrize("notify_type", sorted(NOTIFY_TYPES))
def test_every_allowed_type_is_accepted(db_session, seeded, notify_type):
    # The training nudge carries only who nudged; every
    # other type takes the ticket id.
    payload = {"actor_id": "u-1"} if notify_type == "training_nudge" else {"ticket_id": "t-1"}
    create_notification(
        db_session, user_id=seeded["users"]["staff"].id, type=notify_type, payload=payload,
    )
    db_session.commit()
    assert [n.type for n in notifications_for(db_session, seeded["users"]["staff"])] == [notify_type]


def test_payload_over_the_ceiling_is_refused(db_session, seeded):
    oversize = {"note": "x" * (MAX_NOTIFICATION_PAYLOAD_CHARS + 1)}
    with pytest.raises(ValueError):
        create_notification(
            db_session, user_id=seeded["users"]["staff"].id,
            type="change_request_approved", payload=oversize,
        )
    assert notifications_for(db_session, seeded["users"]["staff"]) == []


def test_payload_is_measured_after_serialization(db_session, seeded):
    """Just under the ceiling once serialized is accepted -- the bound is on what
    reaches the column, not on any one field's length."""
    create_notification(
        db_session, user_id=seeded["users"]["staff"].id,
        type="change_request_approved", payload={"note": "x" * (MAX_NOTIFICATION_PAYLOAD_CHARS - 100)},
    )
    db_session.commit()
    assert len(notifications_for(db_session, seeded["users"]["staff"])) == 1


def test_helper_does_not_commit(db_session, seeded):
    """The whole point of the contract: the caller's transaction decides whether
    this row survives. If create_notification committed, a decision that failed
    after it would still have announced itself."""
    staff = seeded["users"]["staff"]
    create_notification(db_session, user_id=staff.id, type="ticket_reply", payload={})
    db_session.rollback()
    assert notifications_for(db_session, staff) == []


# --- written with the decision -----------------------------------------------

def test_approve_notifies_the_submitter(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = submit_update(client, office.id)

    assert client.post(
        f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD),
    ).status_code == 200

    rows = notifications_for(db_session, seeded["users"]["staff"])
    assert len(rows) == 1
    assert rows[0].type == "change_request_approved"
    assert rows[0].dismissed_at is None
    payload = rows[0].payload
    assert payload["request_id"] == cr["id"]
    assert payload["change_type"] == "update"
    assert payload["outcome"] == "approved"
    assert payload["offices"] == [office.provider_name]
    assert payload["office_count"] == 1


def test_reject_notifies_the_submitter_with_the_reason(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    cr = submit_update(client, office.id)

    assert client.post(
        f"/change-requests/{cr['id']}/reject",
        json={"reason": "Phone belongs to the billing office, not the practice"},
        headers=auth_headers(STEWARD),
    ).status_code == 200

    rows = notifications_for(db_session, seeded["users"]["staff"])
    assert len(rows) == 1
    assert rows[0].type == "change_request_rejected"
    assert rows[0].payload["outcome"] == "rejected"
    assert rows[0].payload["reason"].startswith("Phone belongs to the billing office")
    assert rows[0].payload["offices"] == [office.provider_name]


def test_reject_without_a_body_still_works_and_omits_the_reason(client, db_session, seeded):
    """Every client that existed before the reason did sends no body at all."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)

    assert client.post(
        f"/change-requests/{cr['id']}/reject", headers=auth_headers(STEWARD),
    ).status_code == 200

    rows = notifications_for(db_session, seeded["users"]["staff"])
    assert len(rows) == 1
    assert "reason" not in rows[0].payload


def test_no_notification_when_the_submitter_decides_their_own_request(client, db_session, seeded):
    """A steward approving their own submission already knows. Telling them
    reads as a bug, not as a service."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id, who=STEWARD)

    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))

    assert notifications_for(db_session, seeded["users"]["steward"]) == []


def test_a_refused_approval_leaves_no_notification(client, db_session, seeded):
    """Staff cannot approve. The role check refuses before the handler runs, so
    there must be no trace -- not a notification, and not a decision."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)

    resp = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STAFF))
    assert resp.status_code == 403

    assert notifications_for(db_session, seeded["users"]["staff"]) == []
    assert client.get(
        "/change-requests/mine", headers=auth_headers(STAFF),
    ).json()[0]["status"] == "Pending"


def test_a_failed_approval_rolls_back_the_notification_with_the_decision(
    client, db_session, seeded,
):
    """The transaction property, observed end to end. The office this request
    targets is deleted after submission, so approval 404s part way through --
    and the notification must go back with everything else."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = submit_update(client, office_id)

    # Enforced FKs will not let the office go while rows still point at it, so
    # the removal runs in the only order it could anywhere: status rows first,
    # the pending request detached, then the office itself. Approval then 404s
    # through the same no-office-left branch a dangling id used to hit.
    db_session.query(OfficeInsuranceStatus).filter_by(office_id=office_id).delete()
    db_session.query(ChangeRequest).filter_by(id=cr["id"]).update({"office_id": None})
    db_session.query(Office).filter(Office.id == office_id).delete()
    db_session.commit()

    resp = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))
    assert resp.status_code == 404

    assert notifications_for(db_session, seeded["users"]["staff"]) == []
    assert client.get(
        "/change-requests/mine", headers=auth_headers(STAFF),
    ).json()[0]["status"] == "Pending"


def test_an_already_decided_request_does_not_notify_twice(client, db_session, seeded):
    """Approve is idempotent -- a second call is a no-op, and a no-op has
    nothing to announce."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)
    for _ in range(3):
        client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))

    assert len(notifications_for(db_session, seeded["users"]["staff"])) == 1


# --- reading your own, and only your own -------------------------------------

def test_unauthenticated_reads_are_refused(client, seeded):
    assert client.get("/notifications").status_code == 401
    assert client.post("/notifications/1/dismiss").status_code == 401


def test_list_returns_only_the_callers_own(client, seeded):
    """Two people, two decisions, two inboxes. The steward's own notification
    must not appear in the staff user's list and vice versa."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    staff_cr = submit_update(client, office_id, phone="262-555-0109")
    steward_cr = submit_update(client, office_id, phone="262-555-0114", who=STEWARD)

    client.post(f"/change-requests/{staff_cr['id']}/approve", headers=auth_headers(STEWARD))
    # The owner decides the steward's, so the skip-your-own rule doesn't apply.
    client.post(f"/change-requests/{steward_cr['id']}/reject", headers=auth_headers(OWNER))

    staff_rows = client.get("/notifications", headers=auth_headers(STAFF)).json()
    steward_rows = client.get("/notifications", headers=auth_headers(STEWARD)).json()

    assert [r["payload"]["request_id"] for r in staff_rows] == [staff_cr["id"]]
    assert [r["payload"]["request_id"] for r in steward_rows] == [steward_cr["id"]]
    assert client.get("/notifications", headers=auth_headers(LITE)).json() == []


def test_list_is_newest_first_and_undismissed_by_default(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    first = submit_update(client, office_id, phone="262-555-0116")
    second = submit_update(client, office_id, phone="262-555-0117")
    client.post(f"/change-requests/{first['id']}/approve", headers=auth_headers(STEWARD))
    client.post(f"/change-requests/{second['id']}/reject", headers=auth_headers(STEWARD))

    rows = client.get("/notifications", headers=auth_headers(STAFF)).json()
    assert [r["payload"]["request_id"] for r in rows] == [second["id"], first["id"]]

    client.post(f"/notifications/{rows[0]['id']}/dismiss", headers=auth_headers(STAFF))

    remaining = client.get("/notifications", headers=auth_headers(STAFF)).json()
    assert [r["payload"]["request_id"] for r in remaining] == [first["id"]]

    with_dismissed = client.get(
        "/notifications?include_dismissed=1", headers=auth_headers(STAFF),
    ).json()
    assert len(with_dismissed) == 2


def test_limit_is_honored_and_capped(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    for i in range(3):
        cr = submit_update(client, office_id, phone=f"262-555-01{i}0")
        client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))

    assert len(client.get("/notifications?limit=2", headers=auth_headers(STAFF)).json()) == 2
    # The ceiling is server-side and refuses rather than silently narrowing, the
    # same shape every other paged route in this API uses.
    assert client.get("/notifications?limit=101", headers=auth_headers(STAFF)).status_code == 422
    assert client.get("/notifications?limit=100", headers=auth_headers(STAFF)).status_code == 200


# --- dismissing --------------------------------------------------------------

def test_dismiss_is_idempotent_and_keeps_the_first_timestamp(client, seeded):
    """A repeated click, a retry after a dropped connection, or a second device
    with the same toast on screen -- none is a problem worth reporting."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))
    notification_id = client.get("/notifications", headers=auth_headers(STAFF)).json()[0]["id"]

    first = client.post(f"/notifications/{notification_id}/dismiss", headers=auth_headers(STAFF))
    assert first.status_code == 200
    assert first.json()["dismissed_at"] is not None

    second = client.post(f"/notifications/{notification_id}/dismiss", headers=auth_headers(STAFF))
    assert second.status_code == 200
    assert second.json()["dismissed_at"] == first.json()["dismissed_at"]

    assert client.get("/notifications", headers=auth_headers(STAFF)).json() == []


def test_dismissing_someone_elses_notification_is_a_404(client, db_session, seeded):
    """404, not 403. A 403 confirms the row exists, which is exactly what an
    account walking the id space is trying to find out."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))
    notification_id = client.get("/notifications", headers=auth_headers(STAFF)).json()[0]["id"]

    for who in (STEWARD, OWNER, LITE):
        assert client.post(
            f"/notifications/{notification_id}/dismiss", headers=auth_headers(who),
        ).status_code == 404

    # Still live for the person it belongs to.
    assert len(client.get("/notifications", headers=auth_headers(STAFF)).json()) == 1


def test_dismissing_an_unknown_id_is_a_404(client, seeded):
    assert client.post(
        "/notifications/999999/dismiss", headers=auth_headers(STAFF),
    ).status_code == 404


# --- bulk decisions ----------------------------------------------------------

def test_a_bulk_decision_names_some_offices_and_counts_them_all(client, db_session, seeded):
    """The payload ceiling is 2,000 characters and one request can cover 50
    offices with 400-character names. The names are trimmed at the source; the
    count is not, so the client can still say how many were covered."""
    ids = [seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id]
    cr = client.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": ids, "payload": {"fax": "262-555-0199"},
    }, headers=auth_headers(STAFF)).json()

    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers(STEWARD))

    rows = notifications_for(db_session, seeded["users"]["staff"])
    assert len(rows) == 1
    assert rows[0].payload["office_count"] == 2
    assert set(rows[0].payload["offices"]) == {
        seeded["offices"]["cardio_pdvc"].provider_name,
        seeded["offices"]["cardio_cranston"].provider_name,
    }


def test_a_rejected_new_office_is_named_by_what_was_proposed(client, db_session, seeded):
    """Nothing exists to look up -- the office was never created. A notice
    naming no office would leave someone with several open requests guessing."""
    cr = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": {"provider_name": "Bayview Podiatry", "location": "Waukesha"},
    }, headers=auth_headers(STAFF)).json()

    client.post(
        f"/change-requests/{cr['id']}/reject",
        json={"reason": "Already in the directory under another name"},
        headers=auth_headers(STEWARD),
    )

    rows = notifications_for(db_session, seeded["users"]["staff"])
    assert rows[0].payload["offices"] == ["Bayview Podiatry"]
    assert rows[0].payload["change_type"] == "add_office"


def test_an_over_long_rejection_reason_is_refused_at_the_schema(client, seeded):
    """Bounded in schemas.py rather than discovered by create_notification, which
    raises -- and raising there would 500 the steward's rejection."""
    cr = submit_update(client, seeded["offices"]["cardio_pdvc"].id)
    resp = client.post(
        f"/change-requests/{cr['id']}/reject",
        json={"reason": "x" * 5_000},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 422
