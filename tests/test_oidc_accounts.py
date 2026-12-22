"""Who gets in with the clinic's own identity system (AUTH_PROVIDER=oidc): only a
person a Master added, linked once by a single-use setup link
(app/sign_in_links.py), then found by the identity's permanent identifier.

Against the fake issuer in this process (tests/_fake_issuer.py). Invented
clinic and people only.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import sign_in_links
from app.admin.cli import main as admin_main
from app.db import get_db
from app.main import app
from app.models import Role, SignInSetupLink, UsageEvent, User, UserSession

from ._fake_issuer import TENANT, FakeIssuer, install

OWNER_OID = "0a0a0a0a-0000-4000-8000-000000000001"
NEW_OID = "0a0a0a0a-0000-4000-8000-000000000002"
OTHER_OID = "0a0a0a0a-0000-4000-8000-000000000003"
NEW_EMAIL = "riley.new@eastside.example.org"


@pytest.fixture()
def issuer():
    return FakeIssuer()


@pytest.fixture()
def oidc(monkeypatch, issuer):
    return install(monkeypatch, issuer)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _code(link: str) -> str:
    parts = urlsplit(link)
    assert parts.path == "/sign-in/link" and parts.fragment.startswith("code=")
    return parts.fragment[len("code="):]


def _link_owner(client, db_session, seeded, issuer, oidc) -> str:
    """Give the seeded Master a setup link from the server and redeem it; the Master's token."""
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    token = issuer.token(OWNER_OID, owner.auth_email)
    resp = client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token))
    assert resp.status_code == 200, resp.text
    return token


def _events(db_session, event_type):
    db_session.expire_all()
    return [e for e in db_session.query(UsageEvent).filter(UsageEvent.event_type == event_type).all()]


def _add_person(client, token, email=NEW_EMAIL, username="riley.new", provisioning="link"):
    return client.post("/users", headers=bearer(token), json={
        "username": username, "email": email, "display_name": "Riley New", "role": "owner",
        "provisioning": provisioning})


# --- linking --------------------------------------------------------------------------------------------------------

def test_a_master_adds_a_person_who_links_with_the_setup_link_and_signs_in(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    assert client.get("/me", headers=bearer(master)).json()["role"] == "owner"

    created = _add_person(client, master)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["temporary_password"] is None and body["setup_link"].startswith("https://app.example.test/")
    person = db_session.query(User).filter(User.username == "riley.new").one()
    assert person.auth_subject is None and person.auth_email == NEW_EMAIL
    stored = db_session.query(SignInSetupLink).filter(SignInSetupLink.user_id == person.id).one()
    assert _code(body["setup_link"]) not in stored.code_hash  # only the hash is kept

    token = issuer.token(NEW_OID, NEW_EMAIL.upper())  # the address is compared without case
    assert client.get("/me", headers=bearer(token)).status_code == 403  # not linked yet
    linked = client.post("/auth/oidc/link", json={"code": _code(body["setup_link"])}, headers=bearer(token))
    assert linked.status_code == 200 and linked.json() == {"username": "riley.new"}
    me = client.get("/me", headers=bearer(token))
    assert me.status_code == 200 and me.json()["username"] == "riley.new"
    assert me.json()["mfa_required"] is False
    db_session.expire_all()
    assert db_session.get(User, person.id).auth_subject == f"entra:{TENANT}:{NEW_OID}"
    added = _events(db_session, "user.sign_in_link_added")
    assert {e.details["username"] for e in added} == {"owner", "riley.new"}
    for event in added:  # never a token, a code, an address or the identifier
        flat = str(event.details)
        assert NEW_OID not in flat and OWNER_OID not in flat and "@" not in flat and "code" not in flat


def test_a_matching_address_alone_never_links_or_opens_an_account(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    resp = client.get("/me", headers=bearer(issuer.token(OWNER_OID, owner.auth_email)))
    assert resp.status_code == 403
    db_session.expire_all()
    assert db_session.get(User, owner.id).auth_subject is None


def test_a_link_opened_with_another_address_is_refused_and_stays_usable(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    wrong = client.post("/auth/oidc/link", json={"code": _code(link)},
                        headers=bearer(issuer.token(OTHER_OID, "someone.else@eastside.example.org")))
    assert wrong.status_code == 403 and wrong.json()["detail"]["code"] == "link_address_mismatch"
    refused = _events(db_session, "user.sign_in_link_refused")
    assert [e.details["reason"] for e in refused] == ["address_mismatch"]
    assert "@" not in str(refused[0].details)
    right = client.post("/auth/oidc/link", json={"code": _code(link)},
                        headers=bearer(issuer.token(OWNER_OID, owner.auth_email)))
    assert right.status_code == 200


def test_a_used_link_is_refused(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    token = issuer.token(OWNER_OID, owner.auth_email)
    assert client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token)).status_code == 200
    again = client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token))
    assert again.status_code == 400 and again.json()["detail"]["code"] == "link_not_valid"
    assert [e.details["reason"] for e in _events(db_session, "user.sign_in_link_refused")] == ["used"]


def test_an_expired_or_replaced_or_unknown_link_is_refused_with_one_answer(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    token = issuer.token(OWNER_OID, owner.auth_email)
    first = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    second = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url,
                                 hours=72)
    db_session.commit()
    answers = []
    answers.append(client.post("/auth/oidc/link", json={"code": _code(first)}, headers=bearer(token)))  # replaced
    row = db_session.query(SignInSetupLink).filter(SignInSetupLink.used_at.is_(None),
                                                   SignInSetupLink.expires_at > datetime.now(timezone.utc)).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    answers.append(client.post("/auth/oidc/link", json={"code": _code(second)}, headers=bearer(token)))  # expired
    answers.append(client.post("/auth/oidc/link", json={"code": "x" * 43}, headers=bearer(token)))  # unknown
    assert {a.status_code for a in answers} == {400}
    assert len({str(a.json()) for a in answers}) == 1
    assert [e.details["reason"] for e in _events(db_session, "user.sign_in_link_refused")] == ["expired", "expired"]
    db_session.expire_all()
    assert db_session.get(User, owner.id).auth_subject is None


def test_the_link_route_needs_a_full_token_with_the_second_step(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    assert client.post("/auth/oidc/link", json={"code": _code(link)}).status_code == 401
    no_mfa = issuer.token(OWNER_OID, owner.auth_email, amr=["pwd"])
    assert client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(no_mfa)).status_code == 403
    db_session.expire_all()
    assert db_session.query(SignInSetupLink).one().used_at is None


def test_one_identity_cannot_hold_two_accounts(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    staff = seeded["users"]["staff"]
    link = sign_in_links.issue(db_session, staff, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    # The Master's own identity, presenting the staff account's address, tries to take a second account.
    token = issuer.token(OWNER_OID, staff.auth_email)
    resp = client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token))
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "identity_already_linked"
    db_session.expire_all()
    assert db_session.get(User, staff.id).auth_subject is None
    assert client.get("/me", headers=bearer(master)).json()["username"] == "owner"


def test_a_changed_address_at_the_identity_system_changes_nothing(client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    renamed = issuer.token(OWNER_OID, "pat.renamed@eastside.example.org")
    me = client.get("/me", headers=bearer(renamed))
    assert me.status_code == 200 and me.json()["username"] == "owner"


def test_a_guest_cannot_link_or_sign_in(client, db_session, seeded, issuer, oidc):
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    guest = issuer.token(OWNER_OID, owner.auth_email, idp="live.com")
    resp = client.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(guest))
    assert resp.status_code == 403 and resp.json()["detail"] == "guest_account_refused"


def test_a_disabled_account_cannot_link_and_stops_at_the_next_request(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    created = _add_person(client, master).json()
    token = issuer.token(NEW_OID, NEW_EMAIL)
    person = db_session.query(User).filter(User.username == "riley.new").one()
    # Disabled before the link is used: the link is refused.
    assert client.patch(f"/users/{person.id}", json={"disabled": True}, headers=bearer(master)).status_code == 200
    resp = client.post("/auth/oidc/link", json={"code": _code(created["setup_link"])}, headers=bearer(token))
    assert resp.status_code == 403 and resp.json()["detail"]["code"] == "account_not_available"
    # Enabled, linked, signed in; then disabled again: the very next request is refused.
    assert client.patch(f"/users/{person.id}", json={"disabled": False}, headers=bearer(master)).status_code == 200
    assert client.post("/auth/oidc/link", json={"code": _code(created["setup_link"])},
                       headers=bearer(token)).status_code == 200
    assert client.get("/me", headers=bearer(token)).status_code == 200
    assert client.patch(f"/users/{person.id}", json={"disabled": True}, headers=bearer(master)).status_code == 200
    assert client.get("/me", headers=bearer(token)).status_code in (401, 403)


def test_a_removed_account_stops_at_the_next_request(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    created = _add_person(client, master, username="riley.two").json()
    token = issuer.token(NEW_OID, NEW_EMAIL)
    assert client.post("/auth/oidc/link", json={"code": _code(created["setup_link"])},
                       headers=bearer(token)).status_code == 200
    assert client.get("/me", headers=bearer(token)).status_code == 200
    person = db_session.query(User).filter(User.username == "riley.two").one()
    assert client.delete(f"/users/{person.id}", headers=bearer(master)).status_code == 204
    assert client.get("/me", headers=bearer(token)).status_code == 403


def test_a_new_setup_link_from_a_master_relinks_and_ends_the_old_sessions(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    created = _add_person(client, master).json()
    old = issuer.token(NEW_OID, NEW_EMAIL)
    assert client.post("/auth/oidc/link", json={"code": _code(created["setup_link"])},
                       headers=bearer(old)).status_code == 200
    assert client.get("/me", headers=bearer(old)).status_code == 200
    person = db_session.query(User).filter(User.username == "riley.new").one()
    reset = client.post(f"/users/{person.id}/reset-password", json={"provisioning": "link"}, headers=bearer(master))
    assert reset.status_code == 200 and reset.json()["temporary_password"] is None
    time.sleep(1.1)
    assert client.get("/me", headers=bearer(old)).status_code == 401  # every session ended with the new link
    # The person's new work identity (a replaced laptop account, say) takes the link.
    new = issuer.token(OTHER_OID, NEW_EMAIL, sid="sid-new-session")
    assert client.post("/auth/oidc/link", json={"code": _code(reset.json()["setup_link"])},
                       headers=bearer(new)).status_code == 200
    assert client.get("/me", headers=bearer(new)).status_code == 200
    db_session.expire_all()
    assert db_session.get(User, person.id).auth_subject == f"entra:{TENANT}:{OTHER_OID}"
    assert any(e.details.get("method") == "setup_link" for e in _events(db_session, "user.password_reset"))


def test_passwords_and_authenticators_answer_plainly(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    staff = seeded["users"]["staff"]
    assert _add_person(client, master, provisioning="password").status_code == 422
    no_address = client.post("/users", headers=bearer(master), json={
        "username": "no.address", "display_name": "No Address", "role": "owner", "provisioning": "link"})
    assert no_address.status_code == 422
    pw = client.post(f"/users/{staff.id}/reset-password", json={"provisioning": "password"}, headers=bearer(master))
    assert pw.status_code == 422 and "no password" in pw.json()["detail"].lower()
    mfa = client.post(f"/users/{staff.id}/mfa/reset", headers=bearer(master))
    assert mfa.status_code == 409 and "organization" in mfa.json()["detail"]
    forgot = client.post("/auth/forgot-password", json={"identifier": "owner", "captcha_token": "x"})
    assert forgot.status_code == 409 and forgot.json()["detail"]["code"] == "no_passwords"
    changed = client.post("/me/password-changed", headers=bearer(master))
    assert changed.status_code == 409 and changed.json()["detail"]["code"] == "no_passwords"


def test_the_link_route_is_absent_with_another_provider(client, db_session, seeded):
    assert client.post("/auth/oidc/link", json={"code": "x" * 43}).status_code == 404


def test_signing_out_ends_the_session_on_the_server(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    assert client.get("/me", headers=bearer(master)).status_code == 200
    assert client.post("/me/sign-out", headers=bearer(master)).status_code == 204
    refreshed = issuer.token(OWNER_OID, seeded["users"]["owner"].auth_email, iat=int(time.time()) + 5)
    resp = client.get("/me", headers=bearer(refreshed))
    assert resp.status_code == 401 and resp.json()["detail"]["code"] == "signed_out"


def test_a_token_without_a_session_id_is_refused(client, db_session, seeded, issuer, oidc):
    _link_owner(client, db_session, seeded, issuer, oidc)
    from ._fake_issuer import DROP
    token = issuer.token(OWNER_OID, seeded["users"]["owner"].auth_email, sid=DROP)
    assert client.get("/me", headers=bearer(token)).status_code == 401


def test_a_session_ends_twelve_hours_after_it_was_first_recorded(client, db_session, seeded, issuer, oidc):
    master = _link_owner(client, db_session, seeded, issuer, oidc)
    assert client.get("/me", headers=bearer(master)).status_code == 200
    row = db_session.query(UserSession).one()
    row.signed_in_at = datetime.now(timezone.utc) - timedelta(hours=13)
    db_session.commit()
    # A refreshed token has a new `iat`, but the session's recorded start still counts.
    refreshed = issuer.token(OWNER_OID, seeded["users"]["owner"].auth_email)
    resp = client.get("/me", headers=bearer(refreshed))
    assert resp.status_code == 401 and resp.json()["detail"]["code"] == "time_limit"


# --- two people, one link -----------------------------------------------------------------------------------------

def test_two_people_racing_one_link_have_one_winner_sqlite(db_session, seeded, issuer, oidc, monkeypatch):
    """The conditional update decides: the second redeemer finds the row already used even though it read it unused."""
    owner = seeded["users"]["owner"]
    link = sign_in_links.issue(db_session, owner, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
    db_session.commit()
    code = _code(link)
    identity = oidc.identity_from_claims(oidc.verify_token(issuer.token(OWNER_OID, owner.auth_email)))
    rival = oidc.identity_from_claims(oidc.verify_token(issuer.token(OTHER_OID, owner.auth_email)))
    real_query = type(db_session).query

    # Between the rival's read and its update, the first person's redeem commits.
    def interleaved(self, *entities, **kw):
        result = real_query(self, *entities, **kw)
        if entities and entities[0] is SignInSetupLink and not getattr(interleaved, "done", False):
            interleaved.done = True
            other = sessionmaker(bind=db_session.get_bind())()
            try:
                sign_in_links.redeem(other, code, identity)
            finally:
                other.close()
        return result

    monkeypatch.setattr(type(db_session), "query", interleaved)
    with pytest.raises(Exception) as lost:
        sign_in_links.redeem(db_session, code, rival)
    monkeypatch.undo()
    assert getattr(lost.value, "status_code", None) == 400
    db_session.expire_all()
    assert db_session.get(User, owner.id).auth_subject == f"entra:{TENANT}:{OWNER_OID}"


PG_URL = __import__("os").environ.get("RFX_TEST_PG_URL", "").strip()


@pytest.mark.skipif(not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)")
def test_two_people_racing_one_link_have_one_winner_postgres(issuer, monkeypatch):
    import uuid as _uuid

    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from app import migrations
    from app.models import Organization

    oidc = install(monkeypatch, issuer)
    admin = create_engine(make_url(PG_URL), isolation_level="AUTOCOMMIT")
    name = f"rfx_link_{_uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(PG_URL).set(database=name))
    try:
        migrations.upgrade(engine)
        Session = sessionmaker(bind=engine)
        with Session() as db:
            org = Organization(name="Invented Clinic", slug="invented-clinic", kind="tenant")
            db.add(org)
            db.flush()
            person = User(org_id=org.id, username="pat", email="pat@eastside.example.org",
                          auth_email="pat@eastside.example.org", role=Role.owner)
            db.add(person)
            db.flush()
            link = sign_in_links.issue(db, person, issued_by=None, frontend_url=oidc.settings.frontend_url, hours=72)
            db.commit()
            person_id = person.id
        code = _code(link)
        identities = [oidc.identity_from_claims(oidc.verify_token(issuer.token(oid, "pat@eastside.example.org")))
                      for oid in (OWNER_OID, OTHER_OID, NEW_OID, "0a0a0a0a-0000-4000-8000-000000000009")]
        barrier = threading.Barrier(len(identities))
        results = []

        def attempt(identity):
            with Session() as db:
                barrier.wait()
                try:
                    sign_in_links.redeem(db, code, identity)
                    results.append("won")
                except Exception as exc:  # noqa: BLE001
                    results.append(getattr(exc, "status_code", type(exc).__name__))

        threads = [threading.Thread(target=attempt, args=(i,)) for i in identities]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(results, key=str) == sorted(["won", 400, 400, 400], key=str), results
        with Session() as db:
            assert db.get(User, person_id).auth_subject is not None
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# --- the server's admin command: the first Master, and nobody locked out by the change --------------------------

def _admin(argv, environ, **kw):
    import io
    out, err = io.StringIO(), io.StringIO()
    code = admin_main(argv, environ=environ, stdout=out, stderr=err, **kw)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture()
def server_db(tmp_path):
    from app import migrations
    url = f"sqlite:///{tmp_path}/server.db"
    engine = create_engine(url)
    migrations.upgrade(engine)
    yield url, engine
    engine.dispose()


def _oidc_environ(url, issuer):
    from ._fake_issuer import BASE_ENV
    return {**BASE_ENV, "OIDC_ISSUER": issuer.issuer, "DATABASE_URL": url}


def _client_on(engine):
    Session = sessionmaker(bind=engine)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    return TestClient(app)


def test_bootstrap_prints_the_first_masters_setup_link_once_and_only_to_a_terminal(server_db, issuer, monkeypatch):
    url, engine = server_db
    environ = _oidc_environ(url, issuer)
    monkeypatch.setattr("app.admin.cli.select_admin_provider",
                        lambda env: install(monkeypatch, issuer))
    argv = ["bootstrap", "--org", "eastside-health", "--org-name", "Eastside Community Health",
            "--username", "pat.master", "--email", "pat@eastside.example.org", "--apply"]
    code, out, err = _admin(argv, environ)
    assert code == 2 and "terminal" in err
    code, out, err = _admin(argv, environ, link_to_non_terminal=True)
    assert code == 0, err
    link = next(line for line in out.splitlines() if "/sign-in/link#code=" in line)
    try:
        with _client_on(engine) as c:
            token = issuer.token(OWNER_OID, "pat@eastside.example.org")
            assert c.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token)).status_code == 200
            me = c.get("/me", headers=bearer(token))
            assert me.status_code == 200 and me.json()["role"] == "owner"
    finally:
        app.dependency_overrides.clear()


def test_a_setup_link_dry_run_needs_no_terminal_and_the_link_itself_still_does(server_db, issuer, monkeypatch):
    from app.models import SignInSetupLink
    url, engine = server_db
    environ = _oidc_environ(url, issuer)
    provider = install(monkeypatch, issuer)
    monkeypatch.setattr("app.admin.cli.select_admin_provider", lambda env: provider)
    org = ["--org", "eastside-health"]
    code, _, err = _admin(["bootstrap", *org, "--org-name", "Eastside Community Health", "--username", "pat.master",
                           "--email", "pat@eastside.example.org", "--apply"], environ, link_to_non_terminal=True)
    assert code == 0, err
    argv = ["recover", "setup-link", *org, "--username", "pat.master", "--reason", "Pat called the front desk",
            "--actor", "Jordan Example"]
    code, out, err = _admin(argv, environ)
    assert code == 0 and "Dry run: nothing changed" in out and "/sign-in/link" not in out, err
    code, out, err = _admin([*argv, "--apply"], environ)
    assert code == 2 and "terminal" in err and "/sign-in/link" not in out
    with sessionmaker(bind=engine)() as db:
        assert db.query(SignInSetupLink).count() == 1  # the one from bootstrap
        steward = User(org_id=db.query(User).one().org_id, username="sam", display_name="Sam Lee", role=Role.steward,
                       auth_email="sam@eastside.example.org")
        db.add(steward)
        db.commit()

    # Who is there, for the person who picks: the Masters, or the Advanced people one of whom can become one.
    code, out, err = _admin(["recover", "status", *org], environ)
    assert out.startswith("pat.master: enabled; ") and "address: pat@eastside.example.org; name: pat.master\n" in out
    assert "sam" not in out
    code, out, err = _admin(["recover", "status", *org, "--advanced"], environ)
    assert out.startswith("sam: enabled; ") and out.endswith("address: sam@eastside.example.org; name: Sam Lee\n")
    code, _, err = _admin([*argv, "--advanced"], environ)
    assert code == 2 and "--advanced goes with status only" in err


def test_a_master_linked_to_supabase_is_not_locked_out_by_the_switch(server_db, issuer, monkeypatch):
    """An installation moving from Supabase to its own identity system: the Master's old link
    (a Supabase account id) signs in to nothing, and the server's `recover setup-link` gets them back."""
    from app.models import Organization
    url, engine = server_db
    Session = sessionmaker(bind=engine)
    with Session() as db:
        org = Organization(name="Eastside Community Health", slug="eastside-health", kind="tenant")
        db.add(org)
        db.flush()
        from app import ticket_flow
        ticket_flow.ensure_clinic_structure(db, org.id)
        db.add(User(org_id=org.id, username="pat.master", email="pat@eastside.example.org",
                    auth_email="pat@eastside.example.org", role=Role.owner,
                    auth_subject="5f0c1a7e-0000-4000-8000-00000000abcd"))
        db.commit()
    environ = _oidc_environ(url, issuer)
    provider = install(monkeypatch, issuer)
    monkeypatch.setattr("app.admin.cli.select_admin_provider", lambda env: provider)
    token = issuer.token(OWNER_OID, "pat@eastside.example.org")
    try:
        with _client_on(engine) as c:
            assert c.get("/me", headers=bearer(token)).status_code == 403  # the address alone opens nothing
            # The old commands answer plainly.
            code, _, err = _admin(["recover", "reset-password", "--org", "eastside-health", "--username",
                                   "pat.master", "--reason", "Pat called the front desk line", "--actor",
                                   "Jordan Example"], environ)
            assert code == 2 and "setup-link" in err
            argv = ["recover", "setup-link", "--org", "eastside-health", "--username", "pat.master", "--reason",
                    "Moving to the clinic's own sign-in", "--actor", "Jordan Example"]
            code, out, err = _admin(argv, environ, link_to_non_terminal=True)
            assert code == 0 and "Dry run" in out and "/sign-in/link" not in out
            code, out, err = _admin(argv + ["--apply"], environ, link_to_non_terminal=True)
            assert code == 0, err
            link = next(line for line in out.splitlines() if "/sign-in/link#code=" in line)
            assert c.post("/auth/oidc/link", json={"code": _code(link)}, headers=bearer(token)).status_code == 200
            me = c.get("/me", headers=bearer(token))
            assert me.status_code == 200 and me.json()["role"] == "owner"
        with Session() as db:
            events = db.query(UsageEvent).filter(UsageEvent.event_type == "user.breakglass").all()
            assert [e.details["action"] for e in events] == ["setup_link"]
            assert "/sign-in/link" not in str(events[0].details)
    finally:
        app.dependency_overrides.clear()
