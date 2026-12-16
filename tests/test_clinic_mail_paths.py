"""Clinic mail still goes out on every mail path an account can start.

These tests watch the one place mail leaves the process -- the provider request,
replaced by `tests/_mail_fake.FakeCloudflare`. Every path is walked:

- the Master's invite (`POST /users`, provisioning "email");
- the Master's emailed reset (`POST /users/{id}/reset-password`, provisioning "email");
- the self-service reset (`POST /auth/forgot-password`).

Fictional data only.
"""
import pytest

from app import emailer
from app.models import Organization, Role, User
from app.routers import forgot_password as fp

from . import _mail_fake
from .conftest import auth_headers

LINK = "https://app.example.test/#setup_token=FICTIONAL-TOKEN&type=recovery"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    fp._reset_state_for_tests()
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    monkeypatch.delenv("SELF_SERVICE_RESET_DAILY_CAP", raising=False)
    monkeypatch.setattr(fp, "_issue_link", lambda target: LINK)
    yield
    fp._reset_state_for_tests()


@pytest.fixture()
def wire(monkeypatch):
    """The provider, faked: every request that would leave the process is recorded."""
    return _mail_fake.FakeCloudflare().install(monkeypatch)


def _clinic(db, *, purpose, name, slug):
    org = Organization(name=name, slug=slug)
    db.add(org)
    db.flush()
    people = {}
    for role in ("owner", "staff"):
        people[role] = User(
            org_id=org.id, username=f"{slug}-{role}", email=f"{role}@{slug}.example.org",
            auth_email=f"{role}@{slug}.example.org", auth_subject=f"sub-{slug}-{role}", role=Role(role))
    db.add_all(people.values())
    db.commit()
    return org, people


@pytest.fixture()
def real_clinic(db_session, seeded):
    # An ordinary clinic organization.
    return _clinic(db_session, purpose="clinic", name="Fictional Family Clinic", slug="fictional-family")


def _invite(client, owner):
    return client.post(
        "/users", headers=auth_headers(owner.email),
        json={"username": "new.hire", "role": "staff", "email": "new.hire@fictional.example.org",
              "provisioning": "email"})


def _reset(client, owner, target):
    return client.post(f"/users/{target.id}/reset-password", headers=auth_headers(owner.email),
                       json={"provisioning": "email"})


def _self_service(client, target):
    return client.post("/auth/forgot-password", json={"identifier": target.username, "captcha_token": "tok"})


# --- the control: a clinic's mail still goes out --------------------------------


def test_control_a_clinic_invite_is_still_mailed(client, real_clinic, wire):
    _, people = real_clinic
    assert _invite(client, people["owner"]).status_code == 201
    assert len(wire.calls) == 1


def test_control_a_clinic_emailed_reset_is_still_mailed(client, real_clinic, wire):
    _, people = real_clinic
    assert _reset(client, people["owner"], people["staff"]).status_code == 200
    assert len(wire.calls) == 1


def test_control_a_clinic_self_service_reset_is_still_mailed(client, real_clinic, wire):
    _, people = real_clinic
    assert _self_service(client, people["staff"]).status_code == 202
    assert len(wire.calls) == 1


# --- the mailer's own send path, below the routes ---------------------------------


def test_the_mailer_still_sends_a_plain_setup_mail(wire):
    """The mailer's own send path still sends a plain setup mail."""
    assert emailer.send_setup_email("someone@fictional.example.org", LINK) is True
    assert len(wire.calls) == 1
