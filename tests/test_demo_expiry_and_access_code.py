"""Expiring demo invites and the organization code on /me.

An expired account is refused with 401 `demo_expired` from `_usable_account`
on every route; `/me` carries the organization's code, name and purpose plus
the account's `expires_at`; an expiring account cannot change its email; an
expiring account still needs its second factor.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app import auth
from app.models import Organization, Role, User

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers


def _future(hours=72):
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def _past(hours=1):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _org(db_session, name, slug, *, purpose="clinic", code=None):
    org = Organization(name=name, slug=slug)
    if purpose == "demo":
        turn_on_specialty_links(org)
    if code is not None:
        org.access_code = code
    db_session.add(org)
    db_session.flush()
    return org


def _user(db_session, org, username, *, expires_at=None, role=Role.staff):
    email = f"{username}@example.org"
    user = User(org_id=org.id, username=username, email=email,
                auth_email=email, role=role, expires_at=expires_at)
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture()
def enforced(monkeypatch):
    """MFA enforcement on in both modules that read it: app.auth guards the
    routes, app.main reports /me (same split test_mfa.py patches)."""
    import app.main as main
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    monkeypatch.setattr(main, "MFA_ENFORCED", True)
    yield


PASSWORD_ONLY = {"X-Dev-AAL": "aal1"}


def _headers(user, extra=None):
    headers = auth_headers(user.email)
    if extra:
        headers.update(extra)
    return headers


# --- expiry refuses every route -------------------------------------------------


def test_expired_account_is_refused_on_me(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "expired-me", expires_at=_past())
    resp = client.get("/me", headers=auth_headers(user.email))
    assert resp.status_code == 401
    assert resp.json()["detail"] == "demo_expired"


def test_expired_account_is_refused_on_an_office_route(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "expired-office", expires_at=_past())
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.get(f"/offices/{office_id}", headers=auth_headers(user.email))
    assert resp.status_code == 401
    assert resp.json()["detail"] == "demo_expired"


def test_an_expired_lite_account_is_refused_on_reads_and_writes(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "expired-lite", expires_at=_past(), role=Role.lite)
    headers = auth_headers(user.email)
    for method, path in (("GET", "/offices"), ("GET", "/me"), ("POST", "/saved-filters")):
        resp = client.request(method, path, json={}, headers=headers)
        assert resp.status_code == 401 and resp.json() == {"detail": "demo_expired"}, (method, path)


def test_unexpired_account_is_unchanged(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "fresh-invite", expires_at=_future())
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.get("/me", headers=auth_headers(user.email)).status_code == 200
    assert client.get(f"/offices/{office_id}", headers=auth_headers(user.email)).status_code == 200


def test_account_without_expiry_is_unchanged(client, seeded):
    assert seeded["users"]["staff"].expires_at is None
    resp = client.get("/me", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["expires_at"] is None


# --- /me carries the organization and the expiry --------------------------------


def test_me_carries_org_code_name_purpose_and_expiry(client, seeded, db_session):
    seeded["org"].access_code = "ABC"
    seeded["users"]["staff"].expires_at = _future()
    db_session.commit()
    body = client.get("/me", headers=auth_headers("staff@example.org")).json()
    assert body["org"] == {"code": "ABC", "name": seeded["org"].name, "purpose": "clinic"}
    assert datetime.fromisoformat(body["expires_at"]).tzinfo is not None


def test_me_org_code_is_null_until_set(client, seeded):
    assert seeded["org"].access_code is None
    body = client.get("/me", headers=auth_headers("staff@example.org")).json()
    assert body["org"]["code"] is None
    assert body["org"]["name"] == seeded["org"].name
    assert body["org"]["purpose"] == "clinic"


# --- an expiring account cannot change its email --------------------------------


def test_expiring_account_cannot_change_email(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "locked-mail", expires_at=_future())
    resp = client.patch("/me", json={"email": "changed@example.org"},
                        headers=auth_headers(user.email))
    assert resp.status_code == 403
    db_session.expire_all()
    assert db_session.get(User, user.id).email == "locked-mail@example.org"


def test_expiring_account_can_still_update_other_fields(client, seeded, db_session):
    user = _user(db_session, seeded["org"], "open-fields", expires_at=_future())
    resp = client.patch("/me", json={"display_name": "Demo Guest"},
                        headers=auth_headers(user.email))
    assert resp.status_code == 200
    assert resp.json()["display_name"] == "Demo Guest"


def test_expiring_account_may_keep_its_email(client, seeded, db_session):
    """Keeping the same address is not a change, so a full-profile save that
    happens to include the email still works."""
    user = _user(db_session, seeded["org"], "same-mail", expires_at=_future())
    resp = client.patch("/me", json={"email": user.email}, headers=auth_headers(user.email))
    assert resp.status_code == 200


# --- an expiring account still needs its second factor --------------------------


def test_clinic_account_with_expiry_still_requires_mfa(client, seeded, db_session, enforced):
    user = _user(db_session, seeded["org"], "clinic-expiring", expires_at=_future())
    headers = _headers(user, PASSWORD_ONLY)
    resp = client.get("/offices", headers=headers)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "mfa_required"
    assert client.get("/me", headers=headers).json()["mfa_required"] is True


def test_demo_account_without_expiry_still_requires_mfa(client, seeded, db_session, enforced):
    org = _org(db_session, "Demo Org 2", "demo-org-a1b", purpose="demo")
    user = _user(db_session, org, "demo-noexpiry")
    resp = client.get("/offices", headers=_headers(user, PASSWORD_ONLY))
    assert resp.status_code == 403
    assert resp.json()["detail"] == "mfa_required"


# --- access_code shape ------------------------------------------------------------


def test_access_code_is_null_until_set(seeded):
    assert seeded["org"].access_code is None


def test_access_code_unique(db_session, seeded):
    seeded["org"].access_code = "UNIQ1"
    db_session.add(Organization(name="Other", slug="other-a1", access_code="UNIQ1"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_access_code_is_case_sensitive(db_session, seeded):
    seeded["org"].access_code = "ABC"
    other = Organization(name="Other", slug="other-a1cs", access_code="abc")
    db_session.add(other)
    db_session.flush()  # must not raise: a different code
    assert db_session.query(Organization).filter_by(access_code="abc").one().id == other.id


@pytest.mark.parametrize("bad", ["x", "toolongcode1234", "has space", "ui-9", "a!"])
def test_access_code_pattern(seeded, bad):
    with pytest.raises(ValueError):
        seeded["org"].access_code = bad


@pytest.mark.parametrize("reserved", ["ui", "UI", "login", "SETUP", "Master"])
def test_access_code_reserved_words(seeded, reserved):
    with pytest.raises(ValueError):
        seeded["org"].access_code = reserved


def test_reserved_list_includes_bare_ui():
    from app.models import ACCESS_CODE_RESERVED
    assert "ui" in ACCESS_CODE_RESERVED


@pytest.mark.parametrize("good", ["ABC", "ab", "a1", "Demo42", "abcdefghijkl"])
def test_access_code_valid(db_session, seeded, good):
    seeded["org"].access_code = good
    db_session.flush()
    assert seeded["org"].access_code == good
