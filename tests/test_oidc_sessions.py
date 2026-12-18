"""Sessions with the clinic's own identity system (AUTH_PROVIDER=oidc), and accounts that come from a Supabase
installation.

A session is the token's `sid` and `auth_time` together (app/auth_provider/oidc.py). Microsoft Entra keeps one
`sid` for every token issued from one sign-in at the browser, refreshes and later single sign-ons included, so an
ended session must stay ended for that pair, and a new sign-in (a new `auth_time`, which the web app asks for with
`prompt=login`) must open a new one. Each way a session ends is tried, then a renewal, then signing in again.

Against the fake issuer in this process (tests/_fake_issuer.py); invented clinic and people only.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import sessionmaker

from app import sign_in_links
from app.models import Role, SignInSetupLink, UsageEvent, User, UserSession

from ._fake_issuer import BASE_ENV, DROP, TENANT, FakeIssuer, install
from .test_oidc_accounts import (
    NEW_OID,
    OWNER_OID,
    _admin,
    _client_on,
    _code,
    _link_owner,
    _oidc_environ,
    bearer,
    server_db,  # noqa: F401 -- the fixture
)

SID = f"sid-{OWNER_OID}"


@pytest.fixture()
def issuer():
    return FakeIssuer()


@pytest.fixture()
def oidc(monkeypatch, issuer):
    return install(monkeypatch, issuer)


def _owner_token(issuer, seeded, **claims) -> str:
    return issuer.token(OWNER_OID, seeded["users"]["owner"].auth_email, **claims)


def _renewal(issuer, seeded, **claims) -> str:
    """A refreshed access token: a new `iat`, the same `sid` and `auth_time`."""
    now = int(time.time())
    return _owner_token(issuer, seeded, iat=now, nbf=now, **claims)


def _row(db_session, auth_time: int) -> UserSession:
    db_session.expire_all()
    return db_session.query(UserSession).filter(UserSession.session_id == f"oidc:{SID}:{auth_time}").one()


def _end_signed_out(client, db_session, issuer, seeded, token):
    assert client.post("/me/sign-out", headers=bearer(token)).status_code == 204


def _end_idle(client, db_session, issuer, seeded, token):
    row = _row(db_session, issuer.auth_times[SID])
    row.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db_session.commit()


def _end_time_limit(client, db_session, issuer, seeded, token):
    row = _row(db_session, issuer.auth_times[SID])
    row.signed_in_at = datetime.now(timezone.utc) - timedelta(hours=13)
    db_session.commit()


def _end_signed_in_elsewhere(client, db_session, issuer, seeded, token):
    # The same person on another computer: a newer session of the same kind ends this one.
    time.sleep(0.01)
    other = _owner_token(issuer, seeded, sid="sid-other-computer")
    assert client.get("/me", headers=bearer(other)).status_code == 200


ENDINGS = {"signed_out": _end_signed_out, "idle": _end_idle, "time_limit": _end_time_limit,
           "signed_in_elsewhere": _end_signed_in_elsewhere}


@pytest.mark.parametrize("reason", sorted(ENDINGS))
def test_an_ended_session_stays_ended_and_signing_in_again_opens_a_new_one(
        reason, client, db_session, seeded, issuer, oidc):
    token = _link_owner(client, db_session, seeded, issuer, oidc)
    assert client.get("/me", headers=bearer(token)).status_code == 200
    ENDINGS[reason](client, db_session, issuer, seeded, token)

    # The next request, and a renewal of the same session (a new iat, the same sid and auth_time): refused.
    for attempt in (token, _renewal(issuer, seeded)):
        refused = client.get("/me", headers=bearer(attempt))
        assert refused.status_code == 401
        assert refused.json()["detail"]["code"] == reason

    # Signing in again (prompt=login): the same sid, a new auth_time, a new session.
    issuer.sign_in_again(SID)
    again = _owner_token(issuer, seeded)
    assert client.get("/me", headers=bearer(again)).status_code == 200
    assert _row(db_session, issuer.auth_times[SID]).ended_at is None


def test_single_sign_on_the_next_morning_onto_yesterdays_ended_session(client, db_session, seeded, issuer, oidc):
    token = _link_owner(client, db_session, seeded, issuer, oidc)
    assert client.get("/me", headers=bearer(token)).status_code == 200
    yesterday = issuer.auth_times[SID]
    _end_idle(client, db_session, issuer, seeded, token)
    assert client.get("/me", headers=bearer(token)).json()["detail"]["code"] == "idle"
    # Single sign-on the next morning: a fresh token from the same browser session at Entra.
    morning = _renewal(issuer, seeded)
    refused = client.get("/me", headers=bearer(morning))
    assert refused.status_code == 401 and refused.json()["detail"]["code"] == "idle"
    assert _row(db_session, yesterday).end_reason == "idle"  # still ended, for good
    issuer.sign_in_again(SID)
    assert client.get("/me", headers=bearer(_owner_token(issuer, seeded))).status_code == 200


def test_twelve_hours_count_from_the_sessions_start_not_from_an_old_auth_time(
        client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    # Signed in at the identity system three days ago; this API sees the session for the first time now.
    days_old = int(time.time()) - 3 * 24 * 3600
    issuer.sign_in_again("sid-sso", days_old)
    token = _owner_token(issuer, seeded, sid="sid-sso")
    assert client.get("/me", headers=bearer(token)).status_code == 200
    db_session.expire_all()
    row = db_session.query(UserSession).filter(UserSession.session_id == f"oidc:sid-sso:{days_old}").one()
    started = row.signed_in_at if row.signed_in_at.tzinfo else row.signed_in_at.replace(tzinfo=timezone.utc)
    assert datetime.now(timezone.utc) - started < timedelta(minutes=1)
    row.signed_in_at = started - timedelta(hours=13)
    db_session.commit()
    assert client.get("/me", headers=bearer(token)).json()["detail"]["code"] == "time_limit"


def test_signing_out_everywhere_needs_a_new_sign_in_not_a_renewal(client, db_session, seeded, issuer, oidc):
    issuer.sign_in_again(SID, int(time.time()) - 600)  # signed in at the identity system ten minutes ago
    _link_owner(client, db_session, seeded, issuer, oidc)
    owner = db_session.get(User, seeded["users"]["owner"].id)
    owner.sessions_valid_from = datetime.now(timezone.utc)  # signed out everywhere, now
    db_session.commit()
    assert client.get("/me", headers=bearer(_renewal(issuer, seeded))).status_code == 401
    issuer.sign_in_again(SID)
    assert client.get("/me", headers=bearer(_owner_token(issuer, seeded))).status_code == 200


def test_an_auth_time_in_the_future_is_refused(client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    future = _owner_token(issuer, seeded, auth_time=int(time.time()) + 120)
    assert client.get("/me", headers=bearer(future)).status_code == 401
    near = _owner_token(issuer, seeded, auth_time=int(time.time()) + 5)  # within the leeway
    assert client.get("/me", headers=bearer(near)).status_code == 200


def test_a_token_without_auth_time_is_refused_with_a_sentence_naming_the_setup_step(
        client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    refused = client.get("/me", headers=bearer(_owner_token(issuer, seeded, auth_time=DROP)))
    assert refused.status_code == 403 and refused.json()["detail"] == "auth_time_missing"
    assert client.get("/me", headers=bearer(_owner_token(issuer, seeded, auth_time=True))).status_code == 403


def test_a_recent_sign_in_is_auth_time_which_a_renewal_does_not_move(client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    issuer.sign_in_again(SID, int(time.time()) - 20 * 60)
    renewed = _renewal(issuer, seeded)  # issued now, signed in 20 minutes ago
    assert client.get("/me", headers=bearer(renewed)).status_code == 200
    changed = client.patch("/me", headers=bearer(renewed), json={"email": "owner.new@example.org"})
    assert changed.status_code == 403 and changed.json()["detail"]["code"] == "recent_sign_in_required"
    issuer.sign_in_again(SID)
    fresh = _owner_token(issuer, seeded)
    assert client.patch("/me", headers=bearer(fresh), json={"email": "owner.new@example.org"}).status_code == 200


def test_a_tenant_id_in_capitals_is_written_in_small_letters(monkeypatch, issuer):
    from app.auth_provider.oidc import OidcSettings
    settings = OidcSettings({**BASE_ENV, "OIDC_ISSUER": f"https://LOGIN.microsoftonline.com/{TENANT.upper()}/v2.0"})
    assert settings.issuer == f"https://login.microsoftonline.com/{TENANT}/v2.0" and settings.tenant == TENANT
    provider = install(monkeypatch, issuer, OIDC_ISSUER=f"https://login.microsoftonline.com/{TENANT.upper()}/v2.0")
    assert provider.verify_token(issuer.token(OWNER_OID, "owner@example.org"))["tid"] == TENANT


# --- accounts from a Supabase installation: made-up sign-in addresses ------------------------------------------------

MADE_UP = "owner@users.referralfinderx.internal"


def _supabase_shaped(db_session, seeded):
    """The accounts as a Supabase installation left them: usernames, made-up sign-in addresses, Supabase ids."""
    for n, key in enumerate(("owner", "staff")):
        person = db_session.get(User, seeded["users"][key].id)
        person.auth_email = f"{person.username}@users.referralfinderx.internal"
        person.email = None
        person.auth_subject = f"5f0c1a7e-0000-4000-8000-0000000000{n:02d}"
    db_session.commit()


def test_no_setup_link_is_issued_for_a_made_up_address(client, db_session, seeded, issuer, oidc):
    _supabase_shaped(db_session, seeded)
    owner = db_session.get(User, seeded["users"]["owner"].id)
    with pytest.raises(Exception) as refused:
        sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    assert refused.value.status_code == 422 and refused.value.detail["code"] == "made_up_address"
    db_session.rollback()


def test_a_masters_new_setup_link_replaces_a_made_up_address(client, db_session, seeded, issuer, oidc):
    _supabase_shaped(db_session, seeded)
    # One Master the server linked (recover setup-link --email, below, does it for a clinic with none).
    owner = db_session.get(User, seeded["users"]["owner"].id)
    owner.auth_email = "owner@example.org"
    db_session.commit()
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    staff = db_session.get(User, seeded["users"]["staff"].id)
    url = f"/users/{staff.id}/reset-password"

    plain = client.post(url, json={"provisioning": "link"}, headers=bearer(master))
    assert plain.status_code == 422 and plain.json()["detail"]["code"] == "made_up_address"
    for bad, status in (("staff@users.referralfinderx.internal", 422), ("not an address", 422),
                        ("owner@example.org", 409)):
        answer = client.post(url, json={"provisioning": "link", "email": bad}, headers=bearer(master))
        assert answer.status_code == status, (bad, answer.text)
    db_session.expire_all()
    assert db_session.get(User, staff.id).auth_email == "staff@users.referralfinderx.internal"  # nothing changed

    issued = client.post(url, json={"provisioning": "link", "email": "Staff.Person@Eastside.example.org"},
                         headers=bearer(master))
    assert issued.status_code == 200, issued.text
    db_session.expire_all()
    assert db_session.get(User, staff.id).auth_email == "staff.person@eastside.example.org"
    record = [e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == "user.password_reset")][-1]
    assert record.details["address_changed"] is True and "@" not in str(record.details)
    token = issuer.token(NEW_OID, "staff.person@eastside.example.org")
    assert client.post("/auth/oidc/link", json={"code": _code(issued.json()["setup_link"])},
                       headers=bearer(token)).status_code == 200
    assert client.get("/me", headers=bearer(token)).json()["username"] == "staff"

    # A second new link with another address ends the older links.
    again = client.post(url, json={"provisioning": "link", "email": "staff.other@eastside.example.org"},
                        headers=bearer(master))
    assert again.status_code == 200
    db_session.expire_all()
    live = db_session.query(SignInSetupLink).filter(SignInSetupLink.user_id == staff.id,
                                                    SignInSetupLink.used_at.is_(None)).all()
    assert len([lk for lk in live if lk.expires_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)]) == 1


def test_a_person_cannot_be_added_with_a_made_up_address(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    resp = client.post("/users", headers=bearer(master), json={
        "username": "made.up", "email": "made.up@users.referralfinderx.internal", "display_name": "Made Up",
        "role": "owner", "provisioning": "link"})
    assert resp.status_code == 422


def test_recover_setup_link_with_email_gets_a_clinic_of_made_up_masters_back(server_db, issuer, monkeypatch):
    from app import ticket_flow
    from app.models import Organization
    url, engine = server_db
    Session = sessionmaker(bind=engine)
    with Session() as db:
        org = Organization(name="Eastside Community Health", slug="eastside-health", kind="tenant")
        db.add(org)
        db.flush()
        ticket_flow.ensure_clinic_structure(db, org.id)
        db.add(User(org_id=org.id, username="pat.master", email=None,
                    auth_email="pat.master@users.referralfinderx.internal", role=Role.owner,
                    auth_subject="5f0c1a7e-0000-4000-8000-00000000abcd"))
        db.add(User(org_id=org.id, username="other", email="taken@eastside.example.org",
                    auth_email="taken@eastside.example.org", role=Role.staff))
        db.commit()
    environ = _oidc_environ(url, issuer)
    provider = install(monkeypatch, issuer)
    monkeypatch.setattr("app.admin.cli.select_admin_provider", lambda env: provider)
    argv = ["recover", "setup-link", "--org", "eastside-health", "--username", "pat.master", "--reason",
            "Moving to the clinic's own sign-in", "--actor", "Jordan Example"]
    code, out, err = _admin(argv + ["--apply"], environ, link_to_non_terminal=True)
    assert code == 2 and "--email" in err and "made-up" in err
    code, out, err = _admin(argv + ["--email", "taken@eastside.example.org", "--apply"], environ,
                            link_to_non_terminal=True)
    assert code == 2 and "already used" in err
    code, out, err = _admin(argv + ["--email", "pat@eastside.example.org"], environ, link_to_non_terminal=True)
    assert code == 0 and "pat@eastside.example.org" in out and "/sign-in/link" not in out
    code, out, err = _admin(argv + ["--email", "pat@eastside.example.org", "--apply"], environ,
                            link_to_non_terminal=True)
    assert code == 0, err
    link = next(line for line in out.splitlines() if "/sign-in/link#code=" in line)
    token = issuer.token(OWNER_OID, "pat@eastside.example.org")
    from app.main import app
    try:
        with _client_on(engine) as c:
            assert c.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token)).status_code == 200
            assert c.get("/me", headers=bearer(token)).json()["role"] == "owner"
    finally:
        app.dependency_overrides.clear()
    with Session() as db:
        assert db.query(User).filter(User.username == "pat.master").one().auth_email == "pat@eastside.example.org"
        event = db.query(UsageEvent).filter(UsageEvent.event_type == "user.breakglass").one()
        assert event.details["address_changed"] is True and "pat@" not in str(event.details)
