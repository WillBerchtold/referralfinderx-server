"""
Server-side enforcement of the second factor.

The point of these tests is that MFA is an access control and not a screen: a
session that stopped at a password is refused by the API regardless of what the
browser chose to show. A check that only exists in the client is a hidden
button, and a hidden button is not an access control.

The other half is the rollout. Enforcement ships switched off, everyone enrolls,
and only then is it turned on -- so `MFA_ENFORCED` unset must behave exactly as
the system did before this existed. That is what the first group asserts.
"""
import importlib

import pytest

from app import auth
from app.models import Role

from .conftest import auth_headers

OWNER = "owner@example.org"
STEWARD = "steward@example.org"
STAFF = "staff@example.org"
LITE = "lite@example.org"

# conftest runs in AUTH_DEV_MODE, where there is no real token and so no real
# assurance level. get_current_user honors this header instead, which is what
# makes the enforcement path reachable from a test.
PASSWORD_ONLY = {"X-Dev-AAL": "aal1"}
SECOND_FACTOR = {"X-Dev-AAL": "aal2"}


@pytest.fixture()
def enforced(monkeypatch):
    """Turn enforcement on for the duration of one test."""
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    yield


def headers(who, extra=None):
    return {**auth_headers(who), **(extra or {})}


# --- switched off: nothing changes -------------------------------------------

def test_a_password_only_session_works_when_enforcement_is_off(client, seeded):
    """The default, and the state the system ships in. Enrollment has to be
    possible before enforcement starts, or turning it on locks out everyone at
    once -- including whoever would have to turn it back off."""
    assert auth.MFA_ENFORCED is False
    for path, who in [("/me", LITE), ("/offices", LITE), ("/users", OWNER)]:
        assert client.get(path, headers=headers(who, PASSWORD_ONLY)).status_code == 200


def test_me_reports_enforcement_off_by_default(client, seeded):
    body = client.get("/me", headers=headers(STAFF)).json()
    assert body["mfa_required"] is False


# --- switched on --------------------------------------------------------------

def test_me_reports_enforcement_on(client, seeded, enforced, monkeypatch):
    """How the client learns to show the enrollment screen. It keeps no copy of
    the setting, so the switch is one server-side change with nothing for the
    two sides to disagree about."""
    import app.main as main
    monkeypatch.setattr(main, "MFA_ENFORCED", True)

    body = client.get("/me", headers=headers(STAFF, PASSWORD_ONLY)).json()
    assert body["mfa_required"] is True


def test_me_stays_reachable_before_the_second_factor(client, seeded, enforced):
    """Deliberate, and load-bearing: the client cannot render the enrollment
    screen if the call that tells it who it is refuses to answer. /me exposes
    the caller's own profile and nothing else."""
    resp = client.get("/me", headers=headers(STAFF, PASSWORD_ONLY))
    assert resp.status_code == 200
    assert resp.json()["username"] == "staff"


@pytest.mark.parametrize("method,path", [
    ("get", "/offices"),
    ("get", "/saved-filters"),
    ("get", "/specialties"),
    ("get", "/change-requests"),
    ("get", "/users"),
    ("get", "/logs"),
    ("get", "/snapshots"),
    ("get", "/notes"),
    ("get", "/catalog/insurance-plans"),
])
def test_everything_else_is_refused_before_the_second_factor(client, seeded, enforced, method, path):
    resp = getattr(client, method)(path, headers=headers(OWNER, PASSWORD_ONLY))
    assert resp.status_code == 403
    # Machine-readable, because the client has to tell "finish signing in" apart
    # from "your account cannot do this" and cannot branch on prose.
    assert resp.json()["detail"] == "mfa_required"


def test_writes_are_refused_before_the_second_factor(client, seeded, enforced):
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.patch(f"/offices/{office_id}", json={"phone": "262-555-0108"},
                        headers=headers(STEWARD, PASSWORD_ONLY)).status_code == 403
    assert client.post("/saved-filters", json={"name": "x", "filters": {}},
                       headers=headers(STAFF, PASSWORD_ONLY)).status_code == 403
    assert client.patch("/me", json={"display_name": "New"},
                        headers=headers(STAFF, PASSWORD_ONLY)).status_code == 403


def test_a_second_factor_session_works_normally(client, seeded, enforced):
    """The check must let through a session that actually cleared it, or it is
    just an outage."""
    for path, who in [("/offices", LITE), ("/saved-filters", STAFF),
                      ("/change-requests", STEWARD), ("/users", OWNER)]:
        resp = client.get(path, headers=headers(who, SECOND_FACTOR))
        assert resp.status_code == 200, f"{who} was refused {path} with a second factor"


def test_the_gate_applies_to_every_level_including_owner(client, seeded, enforced):
    """Required for all four levels, not only the privileged ones. An owner
    cannot exempt themselves by being an owner."""
    for who in (LITE, STAFF, STEWARD, OWNER):
        assert client.get("/offices", headers=headers(who, PASSWORD_ONLY)).status_code == 403


def test_the_gate_is_not_a_role_check(client, seeded, enforced):
    """A Lite account with a second factor still cannot reach owner-only
    surfaces -- the two controls are independent and both apply."""
    resp = client.get("/users", headers=headers(LITE, SECOND_FACTOR))
    assert resp.status_code == 403
    assert resp.json()["detail"] != "mfa_required"


def test_health_needs_neither(client, seeded, enforced):
    assert client.get("/health").status_code == 200


# --- break-glass ---------------------------------------------------------------

def test_resetting_a_factor_is_owner_only(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()

    for who in (LITE, STAFF, STEWARD):
        assert client.post(f"/users/{staff.id}/mfa/reset",
                           headers=auth_headers(who)).status_code == 403


def test_resetting_a_factor_revokes_that_accounts_sessions(client, seeded, db_session):
    """Removing the factor lowers what it takes to hold the account. A session
    established under the stronger requirement must not survive that, or a reset
    would quietly widen access rather than restoring it."""
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()

    resp = client.post(f"/users/{staff.id}/mfa/reset", headers=auth_headers(OWNER))

    assert resp.status_code == 200
    db_session.expire_all()
    assert db_session.get(type(staff), staff.id).sessions_valid_from is not None


def test_resetting_a_factor_is_audited(client, seeded, db_session):
    from app.models import UsageEvent

    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()
    client.post(f"/users/{staff.id}/mfa/reset", headers=auth_headers(OWNER))

    recorded = db_session.query(UsageEvent).filter(
        UsageEvent.event_type == "user.mfa_reset").all()
    assert len(recorded) == 1
    assert recorded[0].details["username"] == "staff"


def test_resetting_a_factor_is_tenant_scoped(client, seeded, db_session):
    from app.models import Organization, User

    other_org = Organization(name="Other Org", slug="other-org-mfa")
    db_session.add(other_org)
    db_session.flush()
    outsider = User(org_id=other_org.id, username="outsider", email="outsider@example.org",
                    auth_email="outsider@example.org", auth_subject="sub-outsider", role=Role.staff)
    db_session.add(outsider)
    db_session.commit()

    assert client.post(f"/users/{outsider.id}/mfa/reset",
                       headers=auth_headers(OWNER)).status_code == 404


def test_resetting_an_unlinked_account_is_refused(client, seeded):
    staff = seeded["users"]["staff"]
    assert staff.auth_subject is None
    assert client.post(f"/users/{staff.id}/mfa/reset",
                       headers=auth_headers(OWNER)).status_code == 400


# --- configuration -------------------------------------------------------------

def test_enforcement_is_off_unless_explicitly_switched_on(monkeypatch):
    """A missing environment variable must not silently switch on a check that
    can lock out the whole organization."""
    # Isolation: a reload rebinds every function in app.auth, so a later test
    # that imports `require_verified_user` inside its body would get a new
    # object that no router depends on -- its dependency override would miss
    # and the real guard would answer 401. The module's original namespace is
    # put back after.
    saved = dict(auth.__dict__)
    try:
        for value in (None, "", "0", "true", "yes"):
            if value is None:
                monkeypatch.delenv("MFA_ENFORCED", raising=False)
            else:
                monkeypatch.setenv("MFA_ENFORCED", value)
            reloaded = importlib.reload(auth)
            assert reloaded.MFA_ENFORCED is False, f"MFA_ENFORCED={value!r} turned enforcement on"

        monkeypatch.setenv("MFA_ENFORCED", "1")
        assert importlib.reload(auth).MFA_ENFORCED is True
    finally:
        auth.__dict__.clear()
        auth.__dict__.update(saved)
