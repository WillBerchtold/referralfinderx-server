"""Self-service password reset, POST /auth/forgot-password.

The properties under test:

- one answer (202, the same sentence) whatever the account's state;
- the link goes only to an eligible account's own, real contact email;
- the Turnstile check runs first and fails closed;
- the per-IP bucket, the per-account cooldown and caps, and the daily cap;
- the link is never logged or recorded;
- the reset leaves two-step sign-in and existing sessions alone.

The route does all account work in a background task, which TestClient runs
before it hands the response back -- so each test can read what happened.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ._auth_providers import dev_sign_in_supabase_accounts
import httpx
from app import auth_provider
from app import emailer, turnstile
from app.db import get_db
from app.models import Role, UsageEvent, User
from app.routers import forgot_password as fp
from app.routers import users as users_module

from . import _mail_fake
from ._app_main import reloaded_app_main

PATH = "/auth/forgot-password"
EVENT = "user.password_reset_requested"
LINK = "https://app.example.test/#setup_token=SECRET-TOKEN-abc123&type=recovery"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    fp._reset_state_for_tests()
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    monkeypatch.delenv("SELF_SERVICE_RESET_DAILY_CAP", raising=False)
    yield
    fp._reset_state_for_tests()


@pytest.fixture()
def linked(db_session, seeded):
    """Every seeded account linked to Supabase (conftest leaves them
    unlinked), so eligibility turns on the property each test changes."""
    for i, user in enumerate(seeded["users"].values()):
        user.auth_subject = f"auth-subject-{i}"
    db_session.commit()
    return seeded["users"]


@pytest.fixture()
def outbox(monkeypatch):
    """Every recovery mail the route hands the mailer, and a fixed link."""
    sent = []

    def fake_send(to_email, setup_link, kind="invite", **kwargs):
        sent.append({"to": to_email, "link": setup_link, "kind": kind, **kwargs})
        return True

    monkeypatch.setattr(emailer, "send_setup_email", fake_send)
    monkeypatch.setattr(fp, "_issue_link", lambda target: LINK)
    return sent


def _ask(client, identifier, token="tok"):
    return client.post(PATH, json={"identifier": identifier, "captcha_token": token})


def _assert_neutral(resp):
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"message": fp.NEUTRAL_MESSAGE}
    assert resp.json()["message"] == "If that account exists, we've emailed a reset link."


def _events(db_session):
    db_session.expire_all()
    return db_session.query(UsageEvent).filter(UsageEvent.event_type == EVENT).all()


# --- the happy path ----------------------------------------------------------

def test_an_eligible_account_is_mailed_a_recovery_link(client, linked, outbox, db_session):
    _assert_neutral(_ask(client, "staff"))
    assert len(outbox) == 1
    mail = outbox[0]
    assert mail["to"] == "staff@example.org"
    assert mail["link"] == LINK
    assert mail["kind"] == "recovery"
    assert mail["self_service"] is True
    assert mail["username"] == "staff"
    rows = _events(db_session)
    assert len(rows) == 1
    assert rows[0].user_id == linked["staff"].id
    assert rows[0].details == {"subject_id": linked["staff"].id, "username": "staff",
                               "method": "self_service_email"}


@pytest.mark.parametrize("typed", ["staff@example.org", "  Staff@Example.ORG ", "STAFF", " staff "])
def test_username_or_email_in_any_case(client, linked, outbox, typed):
    _assert_neutral(_ask(client, typed))
    assert [m["to"] for m in outbox] == ["staff@example.org"]


def test_the_link_is_minted_like_the_masters_reset(client, linked, monkeypatch, db_session):
    """Out of dev mode: the same admin generate_link call and the same
    fragment-carried hashed token the Master's "email" reset uses."""
    monkeypatch.setattr(dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key"),
                        "is_development", False)
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.test")
    # Out of dev mode the route needs the Turnstile secret too.
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secret")

    async def ok(token, remote_ip=None, expected_hostname=None):
        return True
    monkeypatch.setattr(turnstile, "verify", ok)

    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        return _mail_fake.FakeResponse(200, {"hashed_token": "HASHED-123"})
    monkeypatch.setattr(httpx, "post", fake_post)

    sent = []
    monkeypatch.setattr(emailer, "send_setup_email",
                        lambda to, link, kind="invite", **kw: sent.append((to, link, kind)) or True)

    _assert_neutral(_ask(client, "staff"))
    assert calls == [{"url": "https://your-project-ref.supabase.co/auth/v1/admin/generate_link",
                      "json": {"type": "recovery", "email": "staff@example.org",
                               "redirect_to": "https://app.example.test"}}]
    assert sent == [("staff@example.org",
                     "https://app.example.test/#setup_token=HASHED-123&type=recovery", "recovery")]


def test_the_real_mailer_sends_the_self_service_copy(client, linked, monkeypatch):
    """Through app/emailer.py to the (fake) provider: the right recipient,
    the recovery subject, and wording that names no admin as the sender."""
    monkeypatch.setattr(fp, "_issue_link", lambda target: LINK)
    provider = _mail_fake.FakeCloudflare().install(monkeypatch)
    _assert_neutral(_ask(client, "staff"))
    assert len(provider.posted) == 1
    message = provider.posted[0]
    assert message["to"] == ["staff@example.org"]
    assert message["subject"] == "Reset your ReferralFinderX password"
    assert "Someone asked to reset the password" in message["text"]
    assert "admin sent you" not in message["text"]
    assert LINK in message["text"]


# --- one answer, whatever the account ---------------------------------------

INELIGIBLE = {
    "unknown username": lambda db, users: "nobody-here",
    "unknown email": lambda db, users: "ghost@example.org",
    "disabled": lambda db, users: (setattr(users["staff"], "disabled_at", datetime.now(timezone.utc)), "staff")[1],
    "not linked to Supabase": lambda db, users: (setattr(users["staff"], "auth_subject", None), "staff")[1],
    "no contact email": lambda db, users: (setattr(users["staff"], "email", None), "staff")[1],
    "synthetic contact email": lambda db, users: (
        setattr(users["staff"], "email", "staff@users.referralfinderx.internal"), "staff")[1],
    "operators domain typed": lambda db, users: "jordan@operators.referralfinderx.internal",
    "synthetic domain typed": lambda db, users: "staff@users.referralfinderx.internal",
}


@pytest.mark.parametrize("case", sorted(INELIGIBLE))
def test_ineligible_requests_answer_the_same_and_send_nothing(client, linked, outbox, db_session, case):
    identifier = INELIGIBLE[case](db_session, linked)
    db_session.commit()
    _assert_neutral(_ask(client, identifier))
    assert outbox == []
    assert _events(db_session) == []


def test_known_and_unknown_answers_are_byte_identical(client, linked, outbox):
    known = _ask(client, "staff")
    unknown = _ask(client, "no-such-person")
    assert known.status_code == unknown.status_code == 202
    assert known.content == unknown.content
    assert known.headers.get("content-length") == unknown.headers.get("content-length")


def test_the_route_does_no_account_work_before_answering(client, linked, monkeypatch):
    """The whole decision runs as the background task, handed only the
    engine and the typed identifier -- nothing account-dependent happens on
    the path that produces the response (the timing half of "one answer")."""
    scheduled = []
    monkeypatch.setattr(fp, "process_request", lambda bind, identifier: scheduled.append(identifier))
    _assert_neutral(_ask(client, "staff"))
    _assert_neutral(_ask(client, "no-such-person"))
    assert scheduled == ["staff", "no-such-person"]


def test_an_empty_identifier_is_a_422_that_names_no_account(client, linked, outbox):
    resp = _ask(client, "   ")
    assert resp.status_code == 422
    assert outbox == []


# --- Turnstile ----------------------------------------------------------------

def test_a_refused_captcha_is_400_and_nothing_is_looked_up(client, linked, outbox, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secret")
    scheduled = []
    monkeypatch.setattr(fp, "process_request", lambda bind, identifier: scheduled.append(identifier))

    async def refuse(token, remote_ip=None, expected_hostname=None):
        return False
    monkeypatch.setattr(turnstile, "verify", refuse)
    resp = _ask(client, "staff")
    assert resp.status_code == 400
    assert resp.json() == {"detail": "captcha_failed"}
    assert scheduled == [] and outbox == []


def test_an_accepted_captcha_proceeds(client, linked, outbox, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secret")
    seen = []

    async def accept(token, remote_ip=None, expected_hostname=None):
        seen.append(token)
        return True
    monkeypatch.setattr(turnstile, "verify", accept)
    _assert_neutral(_ask(client, "staff", token="widget-token"))
    assert seen == ["widget-token"]
    assert len(outbox) == 1


def test_without_the_secret_outside_dev_mode_the_route_is_closed(client, linked, outbox, monkeypatch):
    monkeypatch.setattr(auth_provider.current(), "is_development", False)
    resp = _ask(client, "staff")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "reset_unavailable"}
    assert outbox == []


class _FakeAsyncClient:
    answer = None
    raises = None
    posted = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None):
        _FakeAsyncClient.posted.append((url, data))
        if _FakeAsyncClient.raises is not None:
            raise _FakeAsyncClient.raises
        return _mail_fake.FakeResponse(200, _FakeAsyncClient.answer)


@pytest.mark.parametrize("answer, raises, expected", [
    ({"success": True}, None, True),
    ({"success": False, "error-codes": ["invalid-input-response"]}, None, False),
    ({"success": "true"}, None, False),
    (None, None, False),  # not JSON
    ({"success": True}, TimeoutError("slow"), False),
])
def test_siteverify_fails_closed(monkeypatch, answer, raises, expected):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secret")
    _FakeAsyncClient.answer, _FakeAsyncClient.raises, _FakeAsyncClient.posted = answer, raises, []
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", _FakeAsyncClient)
    assert asyncio.run(turnstile.verify("tok", "203.0.113.9")) is expected
    url, form = _FakeAsyncClient.posted[0]
    assert url == turnstile.SITEVERIFY_URL
    assert form == {"secret": "secret", "response": "tok", "remoteip": "203.0.113.9"}


def test_siteverify_refuses_without_secret_or_token(monkeypatch):
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    assert asyncio.run(turnstile.verify("tok")) is False
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "secret")
    assert asyncio.run(turnstile.verify("")) is False
    assert asyncio.run(turnstile.verify("x" * 2049)) is False


# --- limits -------------------------------------------------------------------

def test_one_link_per_account_per_cooldown(client, linked, outbox, db_session):
    _assert_neutral(_ask(client, "staff"))
    _assert_neutral(_ask(client, "staff@example.org"))
    assert len(outbox) == 1
    assert len(_events(db_session)) == 1


def _backdate(db_session, minutes):
    for row in _events(db_session):
        row.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db_session.commit()


def test_after_the_cooldown_another_link_is_sent(client, linked, outbox, db_session):
    _assert_neutral(_ask(client, "staff"))
    _backdate(db_session, 16)
    _assert_neutral(_ask(client, "staff"))
    assert len(outbox) == 2


def test_at_most_three_links_per_account_per_day(client, linked, outbox, db_session):
    for _ in range(3):
        _assert_neutral(_ask(client, "staff"))
        _backdate(db_session, 20)
    _assert_neutral(_ask(client, "staff"))
    assert len(outbox) == 3
    # A day later the window has moved on.
    _backdate(db_session, 60 * 25)
    _assert_neutral(_ask(client, "staff"))
    assert len(outbox) == 4


def test_the_cooldown_is_per_account(client, linked, outbox):
    _assert_neutral(_ask(client, "staff"))
    _assert_neutral(_ask(client, "steward"))
    assert [m["to"] for m in outbox] == ["staff@example.org", "steward@example.org"]


def test_the_daily_cap_stops_sending_but_not_answering(client, linked, outbox, monkeypatch):
    monkeypatch.setenv("SELF_SERVICE_RESET_DAILY_CAP", "2")
    for name in ("staff", "steward", "lite"):
        _assert_neutral(_ask(client, name))
    assert [m["to"] for m in outbox] == ["staff@example.org", "steward@example.org"]


@pytest.fixture()
def limited_client(monkeypatch, db_session, seeded):
    """app.main reloaded with the limiter on (conftest turns it off for the
    suite), as test_alerts.py's `limiter` fixture does."""
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

    def override_get_db():
        yield db_session

    # Restores the original app.main afterwards, not a second reload (tests/_app_main.py).
    with reloaded_app_main() as module:
        module._request_log.clear()
        module.app.dependency_overrides[get_db] = override_get_db
        with TestClient(module.app) as c:
            yield module, c
        module.app.dependency_overrides.clear()
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


def test_five_a_minute_from_one_address(limited_client, outbox):
    module, c = limited_client
    assert module._EXPENSIVE_ROUTES[PATH] == 5
    codes = [_ask(c, f"person-{i}").status_code for i in range(6)]
    assert codes == [202] * 5 + [429]


# --- the link stays secret ------------------------------------------------------

def test_the_link_is_never_logged_or_recorded(client, linked, outbox, db_session, caplog):
    caplog.set_level(logging.DEBUG)
    _assert_neutral(_ask(client, "staff"))
    assert len(outbox) == 1
    assert "SECRET-TOKEN" not in caplog.text
    for row in _events(db_session):
        assert "SECRET-TOKEN" not in str(row.details)
    # The typed identifier of an unknown account is not logged either.
    caplog.clear()
    _assert_neutral(_ask(client, "stranger@elsewhere.example.org"))
    assert "stranger@elsewhere.example.org" not in caplog.text


def test_a_failed_mint_sends_nothing_and_records_nothing(client, linked, monkeypatch, db_session):
    def boom(target):
        raise RuntimeError("supabase down")
    monkeypatch.setattr(fp, "_issue_link", boom)
    sent = []
    monkeypatch.setattr(emailer, "send_setup_email", lambda *a, **k: sent.append(a) or True)
    _assert_neutral(_ask(client, "staff"))
    assert sent == []
    assert _events(db_session) == []


@pytest.mark.parametrize("exc", [
    RuntimeError("supabase says: user SECRET-GOTRUE-TEXT not found"),
    HTTPException(502, "Supabase error: SECRET-GOTRUE-TEXT (email rate limit)"),
])
def test_a_failed_mint_logs_the_exception_type_only(client, linked, monkeypatch, db_session, caplog, exc):
    """A failed mint logs the exception's type, never
    its text (a GoTrue error message can name the account or echo input)."""
    def boom(target):
        raise exc
    monkeypatch.setattr(fp, "_issue_link", boom)
    monkeypatch.setattr(emailer, "send_setup_email", lambda *a, **k: True)
    caplog.set_level(logging.DEBUG)
    _assert_neutral(_ask(client, "staff"))
    lines = [r.getMessage() for r in caplog.records if "Self-service reset request" in r.getMessage()]
    assert len(lines) == 1
    assert f"link_failed user={linked['staff'].id} ({type(exc).__name__})" in lines[0]
    assert "SECRET-GOTRUE-TEXT" not in caplog.text
    assert "Supabase" not in lines[0] and "supabase" not in lines[0]
    assert _events(db_session) == []


# --- two-step sign-in and sessions are left alone --------------------------------

def test_a_request_leaves_factors_and_sessions_alone(client, linked, outbox, db_session, monkeypatch):
    """Asking for a link touches neither the second factor nor the account's
    sessions: the link opens a password-only (aal1) session, and the checks
    that ask for the code (require_verified_user under MFA_ENFORCED; the
    client's challenge before a recovery password) are the same ones any
    sign-in meets."""
    def must_not_run(*args, **kwargs):
        raise AssertionError("the self-service path must never clear MFA factors")
    monkeypatch.setattr(auth_provider.current(), "reset_factors", must_not_run)
    before = linked["staff"].sessions_valid_from
    _assert_neutral(_ask(client, "staff"))
    db_session.expire_all()
    staff = db_session.get(User, linked["staff"].id)
    assert staff.sessions_valid_from == before
    assert db_session.query(UsageEvent).filter(UsageEvent.event_type == "user.mfa_reset").count() == 0
    assert len(outbox) == 1


def test_an_aal1_session_is_still_refused_when_mfa_is_enforced(client, linked, monkeypatch):
    """The session a recovery link opens is aal1. With enforcement on, the
    API refuses it exactly as it refuses any password-only session."""
    import app.auth as auth_module
    monkeypatch.setattr(auth_module, "MFA_ENFORCED", True)
    resp = client.get("/offices", headers={"X-Dev-User-Email": "staff@example.org", "X-Dev-AAL": "aal1"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "mfa_required"


def test_the_event_is_audited_and_not_alerted():
    from app import alerts, audit
    assert EVENT in audit.ADMIN_EVENT_TYPES
    assert EVENT in alerts.NOT_ALERTED
    assert EVENT not in alerts.ALERTING_EVENT_TYPES


def test_masters_are_eligible_like_anyone_else(client, linked, outbox):
    assert linked["owner"].role == Role.owner
    _assert_neutral(_ask(client, "owner"))
    assert [m["to"] for m in outbox] == ["owner@example.org"]
