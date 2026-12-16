"""
Security alerts to Master accounts.

The audit trail already records every administrative action. What it does not do
is tell anybody. These tests cover the push: a defined subset of audited actions
also writes a notification to the organization's other Master accounts.

Three properties carry the weight, and most of what follows exists for them:

1. **The alert is written in the same transaction as the action.** An action
   that is refused, or that fails after being recorded, must alert nobody --
   otherwise Master is told about changes that never happened, which is the
   failure that teaches people to ignore the channel.
2. **The subset is deliberate.** Every admin event type is either alerting for a
   stated reason or excluded for one. A new event type is neither until somebody
   decides, and the test below is what makes that decision visible.
3. **The probe counters can never fail a request.** They fire on refused
   requests, which is exactly when the system is already having a bad time.

What is NOT tested here, because it cannot happen here: failed password
attempts. Passwords belong to Supabase and a wrong one never reaches this API.
See the module docstring in app/alerts.py.
"""
import asyncio
from collections import deque

import logging

import pytest

from app import alerts, audit
from app.models import Notification, Role, User
from app.notifications import NOTIFY_TYPES
from app.snapshots import create_snapshot

from ._app_main import reloaded_app_main
from .conftest import _core_insert, auth_headers

OWNER = "owner@example.org"
OWNER2 = "owner2@example.org"
STEWARD = "steward@example.org"
STAFF = "staff@example.org"
LITE = "lite@example.org"


# --- fixtures ----------------------------------------------------------------
#
# `seeded` has one Master account, and one Master account acting alone alerts
# nobody by design (the actor is never told about their own action). A second
# one is what makes any of this observable.

@pytest.fixture()
def second_owner(db_session, seeded):
    owner = User(
        org_id=seeded["org"].id, username="owner2", email=OWNER2,
        auth_email=OWNER2, display_name="Second Master", role=Role.owner,
    )
    db_session.add(owner)
    db_session.commit()
    return owner


@pytest.fixture()
def linked_staff(db_session, seeded):
    """The staff account with a Supabase identity attached.

    Password reset and MFA reset both refuse an account that has none, so
    without this those two routes 400 before they reach the audit call.
    """
    staff = seeded["users"]["staff"]
    staff.auth_subject = "sub-staff"
    db_session.commit()
    return staff


def alerts_for(db_session, user):
    return (
        db_session.query(Notification)
        .filter(Notification.user_id == user.id,
                Notification.type == alerts.ALERT_TYPE)
        .order_by(Notification.id)
        .all()
    )


# --- the subset is a decision, not an accident -------------------------------

def test_the_alerting_subset_is_exactly_the_agreed_events():
    """Frozen deliberately. Widening this set means more interruptions for the
    people least able to ignore them, and narrowing it means an administrative
    action nobody is told about -- neither should happen as a side effect."""
    assert alerts.ALERTING_EVENT_TYPES == {
        "user.created",
        "user.deleted",
        "user.role_changed",
        "user.renamed",
        "user.disabled",
        "user.password_reset",
        "user.mfa_reset",
        "user.sessions_revoked",
        "snapshot.restored",
        # The owner account's break-glass recovery of a clinic account.
        "user.breakglass",
        # A raise of what someone can do through a team change alerts like
        # `user.role_changed`.
        "user.acting_role_raised",
        # Leaving an account out of contributor badges, and including it again,
        # alert the clinic's other enabled Masters; the switch and the levels
        # (`contributors.setting_changed`, `contributors.thresholds_changed`)
        # are in NOT_ALERTED.
        "contributors.account_excluded",
        "contributors.account_included",
    }


def test_every_alerting_event_is_a_real_admin_event():
    """A typo here would alert on an event that is never recorded, so the
    feature would look present and do nothing."""
    assert alerts.ALERTING_EVENT_TYPES <= audit.ADMIN_EVENT_TYPES


def test_every_admin_event_is_accounted_for_one_way_or_the_other():
    """The guard on the next event type somebody adds to audit.py. It lands in
    neither set, this fails, and whoever added it decides on purpose."""
    covered = alerts.ALERTING_EVENT_TYPES | alerts.NOT_ALERTED
    assert audit.ADMIN_EVENT_TYPES - covered == set(), "admin events with no alerting decision"
    assert covered - audit.ADMIN_EVENT_TYPES == set(), "alerting decisions for events that don't exist"


def test_phi_review_and_the_ticket_events_are_the_documented_exclusions():
    """Named individually because each was argued over: a Master reading the PHI
    report is a routine Master action, and ticket movement is operational."""
    assert "phi_review.viewed" in alerts.NOT_ALERTED
    assert "ticket.status_changed" in alerts.NOT_ALERTED
    assert "ticket.escalated" in alerts.NOT_ALERTED


def test_the_alert_type_is_one_the_client_will_accept():
    assert alerts.ALERT_TYPE in NOTIFY_TYPES


def test_every_alerting_event_has_a_sentence_that_fully_renders(seeded):
    """A template with an unfilled placeholder reaches Master as `{username}`."""
    actor = seeded["users"]["owner"]
    details = {"username": "jsmith", "previous_username": "jsmit", "role": "staff",
               "previous": "staff", "current": "owner"}
    for event_type in sorted(alerts.ALERTING_EVENT_TYPES):
        summary = alerts.summarize(actor, event_type, details)
        assert "{" not in summary and "}" not in summary, event_type
        assert summary.endswith("."), event_type


def test_role_names_in_a_summary_are_the_ones_the_interface_uses(seeded):
    """`steward` is a database value. The Users tab says Advanced, and so does
    the alert about it."""
    summary = alerts.summarize(
        seeded["users"]["owner"], "user.role_changed",
        {"username": "jsmith", "previous": "staff", "current": "steward"},
    )
    assert "Basic" in summary and "Advanced" in summary
    assert "staff" not in summary and "steward" not in summary


def test_alert_owners_refuses_an_event_outside_the_subset(db_session, seeded):
    with pytest.raises(ValueError):
        alerts.alert_owners(db_session, seeded["users"]["owner"], "ticket.escalated", {})


# --- each alerting action, through the route that performs it ----------------

def _create_user(client):
    return client.post(
        "/users",
        json={"username": "newhire", "email": "newhire@example.org",
              "display_name": "New Hire", "role": "staff"},
        headers=auth_headers(OWNER),
    )


def test_creating_an_account_alerts_the_other_master(client, db_session, seeded, second_owner):
    assert _create_user(client).status_code == 201

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["event_type"] == "user.created"
    assert "newhire" in payload["summary"]
    assert payload["details"]["role"] == "staff"


def test_changing_a_role_alerts_the_other_master(client, db_session, seeded, second_owner):
    target = seeded["users"]["staff"]
    resp = client.patch(f"/users/{target.id}", json={"role": "steward"}, headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.role_changed"
    assert rows[0].payload["details"] == {
        "subject_id": target.id, "username": "staff",
        "previous": "staff", "current": "steward",
    }


def test_renaming_an_account_alerts_the_other_master(client, db_session, seeded, second_owner):
    """For a locally provisioned account the username is what it signs in under,
    so a rename moves its Supabase identity with it."""
    target = seeded["users"]["staff"]
    resp = client.patch(f"/users/{target.id}", json={"username": "renamed.staff"},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["event_type"] == "user.renamed"
    assert "staff" in payload["summary"] and "renamed.staff" in payload["summary"]
    assert payload["details"]["previous_username"] == "staff"


def test_disabling_an_account_alerts_the_other_master(client, db_session, seeded, second_owner):
    target = seeded["users"]["staff"]
    resp = client.patch(f"/users/{target.id}", json={"disabled": True}, headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.disabled"


def test_signing_someone_out_everywhere_alerts_the_other_master(
    client, db_session, seeded, second_owner,
):
    target = seeded["users"]["staff"]
    resp = client.post(f"/users/{target.id}/sign-out-everywhere", headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.sessions_revoked"


def test_resetting_a_password_alerts_the_other_master(
    client, db_session, seeded, second_owner, linked_staff,
):
    resp = client.post(f"/users/{linked_staff.id}/reset-password", headers=auth_headers(OWNER))
    assert resp.status_code == 200
    issued = resp.json()

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.password_reset"

    # The credential itself never leaves the response it was issued in.
    serialized = str(rows[0].payload)
    assert issued["temporary_password"] not in serialized


def test_resetting_a_second_factor_alerts_the_other_master(
    client, db_session, seeded, second_owner, linked_staff,
):
    resp = client.post(f"/users/{linked_staff.id}/mfa/reset", headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.mfa_reset"


def test_deleting_an_account_alerts_the_other_master(client, db_session, seeded, second_owner):
    target = seeded["users"]["staff"]
    resp = client.delete(f"/users/{target.id}", headers=auth_headers(OWNER))
    assert resp.status_code == 204

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "user.deleted"
    assert rows[0].payload["details"]["username"] == "staff"


def test_restoring_a_snapshot_alerts_the_other_master(client, db_session, seeded, second_owner):
    snap = create_snapshot(db_session, seeded["org"].id, "manual", "before the edit",
                           seeded["users"]["owner"].id)
    db_session.commit()

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=auth_headers(OWNER))
    assert resp.status_code == 200

    rows = alerts_for(db_session, second_owner)
    assert len(rows) == 1
    assert rows[0].payload["event_type"] == "snapshot.restored"


# --- who is told -------------------------------------------------------------

def test_the_actor_is_not_told_about_their_own_action(client, db_session, seeded, second_owner):
    """Following _notify_submitter in routers/change_requests.py: a toast telling
    you what you just did reads as a bug rather than as a service."""
    assert _create_user(client).status_code == 201

    assert alerts_for(db_session, seeded["users"]["owner"]) == []
    assert len(alerts_for(db_session, second_owner)) == 1


def test_accounts_below_master_are_not_told(client, db_session, seeded, second_owner):
    assert _create_user(client).status_code == 201

    for role in ("lite", "staff", "steward"):
        assert alerts_for(db_session, seeded["users"][role]) == [], role


def test_a_disabled_master_is_not_told(client, db_session, seeded, second_owner):
    from datetime import datetime, timezone

    second_owner.disabled_at = datetime.now(timezone.utc)
    db_session.commit()

    assert _create_user(client).status_code == 201
    assert alerts_for(db_session, second_owner) == []


def test_a_master_being_disabled_is_not_told_about_their_own_suspension(
    client, db_session, seeded, second_owner,
):
    """routers/users.py sets disabled_at before the audit call, and SessionLocal
    runs with autoflush off, so SQL alone would still return this account."""
    resp = client.patch(f"/users/{second_owner.id}", json={"disabled": True},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert alerts_for(db_session, second_owner) == []


def test_alerts_do_not_cross_an_organization_boundary(client, db_session, seeded, second_owner):
    from app.models import Organization

    other_org = Organization(name="Second Tenant", slug="second-tenant-alerts")
    db_session.add(other_org)
    db_session.flush()
    outsider = User(org_id=other_org.id, username="b-owner", email="owner@b.example.org",
                    auth_email="owner@b.example.org", role=Role.owner)
    db_session.add(outsider)
    db_session.commit()

    assert _create_user(client).status_code == 201

    assert len(alerts_for(db_session, second_owner)) == 1
    assert alerts_for(db_session, outsider) == []


# --- nothing else alerts -----------------------------------------------------

def test_deciding_a_change_request_alerts_nobody(client, db_session, seeded, second_owner):
    """Operational, not security. A steward decides dozens of these a week."""
    office = seeded["offices"]["cardio_pdvc"]
    created = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office.id, "payload": {"phone": "262-555-0162"}},
        headers=auth_headers(STAFF),
    ).json()
    resp = client.post(f"/change-requests/{created['id']}/approve", headers=auth_headers(STEWARD))
    assert resp.status_code == 200

    assert alerts_for(db_session, second_owner) == []
    assert alerts_for(db_session, seeded["users"]["owner"]) == []


def test_moving_a_ticket_alerts_nobody(client, db_session, seeded, second_owner):
    created = client.post(
        "/tickets",
        json={"category": "question", "subject": "Where is the fax field?",
              "body": "I cannot find it on the record."},
        headers=auth_headers(STAFF),
    ).json()
    # `PATCH /tickets/{id}` is gone; a Master resolves with a reply.
    resp = client.post(f"/tickets/{created['id']}/resolve", json={"reply": "It is under Contact."},
                       headers=auth_headers(OWNER))
    assert resp.status_code == 200

    assert alerts_for(db_session, second_owner) == []


def test_re_enabling_an_account_alerts_nobody(client, db_session, seeded, second_owner):
    """`user.enabled` is a deliberate exclusion -- the disable that preceded it
    already alerted. Named here so removing it from NOT_ALERTED is a visible
    change rather than a silent one."""
    target = seeded["users"]["staff"]
    client.patch(f"/users/{target.id}", json={"disabled": True}, headers=auth_headers(OWNER))
    before = len(alerts_for(db_session, second_owner))

    resp = client.patch(f"/users/{target.id}", json={"disabled": False}, headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert len(alerts_for(db_session, second_owner)) == before


def test_viewing_the_phi_report_alerts_nobody(client, db_session, seeded, second_owner):
    from app.models import PersonalNote

    # Through Core, not the ORM: personal_notes.text is a guarded column
    # (app/phi_guard.py), and this row is deliberately synthetic patient-shaped
    # text so /phi-review has something flagged to show.
    _core_insert(db_session, PersonalNote, user_id=seeded["users"]["staff"].id,
                office_id=seeded["offices"]["cardio_pdvc"].id,
                text="chart number 44821, call back")
    db_session.commit()

    resp = client.get("/phi-review", headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["total"] >= 1

    assert alerts_for(db_session, second_owner) == []


# --- refused actions leave nothing behind ------------------------------------

def test_a_refused_action_alerts_nobody(client, db_session, seeded, second_owner):
    """A steward cannot create accounts. The refusal must not announce one."""
    resp = client.post(
        "/users",
        json={"username": "sneaky", "role": "owner"},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 403
    assert alerts_for(db_session, second_owner) == []


def test_an_action_against_a_missing_account_alerts_nobody(
    client, db_session, seeded, second_owner,
):
    resp = client.delete("/users/does-not-exist", headers=auth_headers(OWNER))
    assert resp.status_code == 404
    assert alerts_for(db_session, second_owner) == []


def test_the_alert_rolls_back_with_the_action_it_announces(db_session, seeded, second_owner):
    """The property the whole design rests on. alert_owners rides the caller's
    transaction, so an action abandoned after being recorded takes its alerts
    with it -- exactly as the audit row does."""
    audit.record(db_session, seeded["users"]["owner"], "user.sessions_revoked",
                 subject_id=seeded["users"]["staff"].id, username="staff")
    db_session.rollback()

    assert alerts_for(db_session, second_owner) == []


def test_the_alert_and_the_audit_row_land_together(db_session, seeded, second_owner):
    from app.models import UsageEvent

    audit.record(db_session, seeded["users"]["owner"], "user.sessions_revoked",
                 subject_id=seeded["users"]["staff"].id, username="staff")
    db_session.commit()

    assert db_session.query(UsageEvent).filter(
        UsageEvent.event_type == "user.sessions_revoked").count() == 1
    assert len(alerts_for(db_session, second_owner)) == 1


# --- what an alert may carry -------------------------------------------------

def test_the_payload_shape_is_the_one_the_client_renders(client, db_session, seeded, second_owner):
    """Frozen: the web app's notification toast reads `summary` and nothing else it
    cannot do without. A missing key reaches the user as a blank toast."""
    assert _create_user(client).status_code == 201

    payload = alerts_for(db_session, second_owner)[0].payload
    assert set(payload) == {"event_type", "summary", "details", "actor_id", "actor_name"}
    assert isinstance(payload["summary"], str) and payload["summary"]
    assert payload["actor_id"] == seeded["users"]["owner"].id


def test_details_never_carry_more_than_the_allow_list(client, db_session, seeded, second_owner):
    assert _create_user(client).status_code == 201
    payload = alerts_for(db_session, second_owner)[0].payload
    assert set(payload["details"]) <= set(alerts.SAFE_DETAIL_KEYS)


def test_a_detail_outside_the_allow_list_is_dropped(db_session, seeded, second_owner):
    """Fail-closed. A key added to an audit call later stays out of the
    notification until somebody decides it belongs there."""
    audit.record(db_session, seeded["users"]["owner"], "user.sessions_revoked",
                 subject_id="s", username="staff", note_text="a personal note",
                 token="secret-value")
    db_session.commit()

    payload = alerts_for(db_session, second_owner)[0].payload
    assert "note_text" not in payload["details"]
    assert "token" not in payload["details"]
    assert "secret-value" not in str(payload)


def test_a_long_username_cannot_burst_the_payload_limit(db_session, seeded, second_owner):
    """create_notification raises over 2,000 characters, and that exception would
    fire inside the action's own transaction and turn a legitimate change into a
    500. Bounded here instead."""
    audit.record(db_session, seeded["users"]["owner"], "user.sessions_revoked",
                 subject_id="s", username="x" * 5_000)
    db_session.commit()

    payload = alerts_for(db_session, second_owner)[0].payload
    assert len(payload["summary"]) <= alerts.MAX_ALERT_SUMMARY_CHARS
    assert len(payload["details"]["username"]) <= alerts.MAX_ALERT_NAME_CHARS


# --- the probe counters ------------------------------------------------------
#
# Built against the middleware module directly rather than through TestClient,
# for the reason test_hardening.py gives: conftest sets RATE_LIMIT_DISABLED for
# the rest of the suite, because one process means every test would otherwise
# share one budget -- and here, would also write real notifications.

@pytest.fixture()
def limiter(monkeypatch):
    """A fresh copy of app.main with the limiter and the probe counters on."""
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    # Restores the original app.main afterwards, not a second reload (tests/_app_main.py).
    with reloaded_app_main() as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        yield module
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.fixture()
def sent(monkeypatch):
    """Every alert the middleware tries to write, without writing one."""
    calls = []

    def _capture(event_type, summary, details):
        calls.append((event_type, summary, details))
        return 1

    monkeypatch.setattr(alerts, "alert_owners_out_of_band", _capture)
    return calls


class _Refused:
    def __init__(self, status_code):
        self.status_code = status_code


class _Request:
    """The one attribute _counts_as_auth_failure reads."""
    def __init__(self, mfa_challenge=False):
        self.state = type("S", (), {"mfa_challenge": mfa_challenge})()


def _burst(limiter, key, times, now):
    """The middleware's own composition: count, then check the throttle."""
    fired = 0
    for _ in range(times):
        if (limiter._record_auth_failure(key, now)
                and not limiter._probe_throttled(f"auth:{key}", now)):
            fired += 1
    return fired


def test_a_401_counts_and_a_success_does_not(limiter):
    assert limiter._counts_as_auth_failure(_Request(), _Refused(401)) is True
    assert limiter._counts_as_auth_failure(_Request(), _Refused(403)) is True
    assert limiter._counts_as_auth_failure(_Request(), _Refused(200)) is False
    assert limiter._counts_as_auth_failure(_Request(), _Refused(429)) is False


def test_an_mfa_challenge_is_not_a_probe(limiter):
    """Every request from an un-enrolled account answers 403 mfa_required on the
    day enforcement is switched on. Counting those would alert Master about the
    rollout instead of about an attack."""
    assert limiter._counts_as_auth_failure(_Request(mfa_challenge=True), _Refused(403)) is False


def test_a_burst_under_the_threshold_says_nothing(limiter):
    below = limiter._PROBE_AUTH_FAILURE_THRESHOLD - 1
    assert _burst(limiter, "10.0.0.1", below, 100.0) == 0


def test_crossing_the_threshold_alerts_once_however_long_the_probe_runs(limiter):
    """A sustained probe crosses the threshold on every single request after the
    first. One alert, not one per request."""
    assert _burst(limiter, "10.0.0.1", 500, 100.0) == 1


def test_the_probe_alert_returns_after_the_cooldown(limiter):
    assert _burst(limiter, "10.0.0.1", 100, 100.0) == 1
    later = 100.0 + limiter._PROBE_ALERT_COOLDOWN_S + 1
    assert _burst(limiter, "10.0.0.1", 100, later) == 1


def test_refusals_older_than_the_window_do_not_count(limiter):
    below = limiter._PROBE_AUTH_FAILURE_THRESHOLD - 1
    assert _burst(limiter, "10.0.0.1", below, 100.0) == 0
    # Far enough on that everything above has aged out; one more refusal is one
    # refusal, not the threshold.
    later = 100.0 + limiter._PROBE_WINDOW_S + 1
    assert _burst(limiter, "10.0.0.1", 1, later) == 0


def test_two_clients_are_counted_separately(limiter):
    below = limiter._PROBE_AUTH_FAILURE_THRESHOLD - 1
    assert _burst(limiter, "10.0.0.1", below, 100.0) == 0
    assert _burst(limiter, "10.0.0.2", below, 100.0) == 0


def test_the_failure_table_does_not_grow_without_bound(limiter):
    for i in range(limiter._MAX_TRACKED_PROBE_CLIENTS + 50):
        limiter._record_auth_failure(f"client-{i}", 100.0)
    assert len(limiter._auth_failures) <= limiter._MAX_TRACKED_PROBE_CLIENTS


def test_the_cooldown_table_does_not_grow_without_bound(limiter):
    for i in range(limiter._MAX_TRACKED_PROBE_CLIENTS + 50):
        limiter._probe_throttled(f"auth:client-{i}", 100.0)
    assert len(limiter._probe_alerted_at) <= limiter._MAX_TRACKED_PROBE_CLIENTS


def test_saturation_is_reported_once_per_cooldown(limiter, sent):
    assert limiter._would_saturate("anyone") is False
    for i in range(limiter._MAX_TRACKED_CLIENTS):
        limiter._request_log[f"client-{i}"] = deque([100.0])
    assert limiter._would_saturate("one-too-many") is True

    asyncio.run(limiter._report_saturation(100.0))
    asyncio.run(limiter._report_saturation(101.0))

    assert [c[0] for c in sent] == [limiter._PROBE_LIMITER_SATURATED]
    assert "refusing new ones" in sent[0][1]


def test_a_saturated_limiter_still_answers_429_when_the_alert_fails(limiter, monkeypatch):
    """The property that matters more than the alert itself: a request already
    being refused must be refused, not turned into a 500."""
    from fastapi.testclient import TestClient

    def _explode(*_args, **_kwargs):
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(alerts, "alert_owners_out_of_band", _explode)
    # Stamped now, not at an arbitrary 100.0: the middleware sweeps entries that
    # have aged out of the window before it checks anything, and a table full of
    # stale keys is not a full table.
    import time
    now = time.monotonic()
    for i in range(limiter._MAX_TRACKED_CLIENTS):
        limiter._request_log[f"client-{i}"] = deque([now])

    # Deliberately unrouted: the limiter runs ahead of routing, so this needs no
    # database and no session.
    with TestClient(limiter.app) as c:
        assert c.get("/no-such-route").status_code == 429


def test_the_out_of_band_writer_swallows_a_broken_writer(monkeypatch):
    """Never raises, whatever breaks underneath -- see write_operator_alert's
    own contract."""
    def _explode(*_a, **_k):
        raise RuntimeError("no log handler")

    monkeypatch.setattr(alerts, "_write_operator_alert_now", _explode)
    assert alerts.alert_owners_out_of_band("probe.auth_failures", "anything", {}) is None


def test_the_out_of_band_writer_logs_for_the_server_and_tells_no_clinic(db_session, seeded, second_owner, caplog):
    """Probe alerts describe the platform, not the clinic: one WARNING line on the
    `app.alerts` log for whoever runs the server, and no User is told."""
    caplog.set_level(logging.WARNING, logger="app.alerts")
    alerts.alert_owners_out_of_band(
        "probe.auth_failures", "20 or more requests were refused.",
        {"client": "10.0.0.1", "window_minutes": 5, "threshold": 20})
    lines = [r.getMessage() for r in caplog.records if r.name == "app.alerts"]
    assert len(lines) == 1 and "probe.auth_failures" in lines[0] and "10.0.0.1" in lines[0]
    assert alerts_for(db_session, seeded["users"]["owner"]) == []
    assert alerts_for(db_session, second_owner) == []
