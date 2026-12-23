"""`python -m app.admin`: a fresh install and a locked-out clinic, end to end.

1. Empty database -> `db upgrade` -> `bootstrap --apply` -> the API serves
   /health and an authenticated /me as that Master.
2. The only Master is locked out -> `recover` dry run (changes nothing) ->
   `--apply`: the clinic's Logs show the recovery, a second (Advanced, not
   Master) account is alerted in the app and by mail, the stubbed sign-in
   service got the call, and no secret reaches stdout, stderr, the audit row,
   the alert, the mail or the log.

Each runs on SQLite, and on a local Postgres when RFX_TEST_PG_URL is set. The
sign-in service is a stub of `httpx.request`; no call leaves the process.
Also here: the refusals, fail-closed audit, `--show-link-once`, and the proof
that nothing of this package is reachable over HTTP.
"""
from __future__ import annotations

import ast
import io
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import emailer, migrations
from app.admin import cli, recovery
from app.db import get_db
from app.main import app
from app.models import AdminAction, Notification, Organization, Role, UsageEvent, User

from .test_session_revocation_survives_refresh import hs256_mode, supabase_token  # noqa: F401  -- fixture

ROOT = Path(__file__).resolve().parent.parent
PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()
SERVICE_KEY = "stub-service-role-key-never-printed"
STUB_URL = "https://stub-project.example.test"
APP_URL = "https://app.example.test"
LINK = APP_URL + "/#setup_token=one-time-recovery-token&type=recovery"
SECRETS = (SERVICE_KEY, "one-time-recovery-token", LINK)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


# --- the stubbed sign-in service and mailer ---------------------------------------------------------


class StubSignIn:
    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.factors = {"f-1": True, "f-2": True}

    def __call__(self, method, url, *, headers=None, json=None, timeout=None):
        assert headers["Authorization"] == f"Bearer {SERVICE_KEY}"
        path = url.removeprefix(STUB_URL)
        self.calls.append((method, path, json))
        request = httpx.Request(method, url)
        if path == "/auth/v1/invite":
            return httpx.Response(200, json={"id": "subj-" + json["email"].split("@")[0]}, request=request)
        if path == "/auth/v1/recover":
            return httpx.Response(200, json={}, request=request)
        if path == "/auth/v1/admin/generate_link":
            # A real answer carries both; the command must print only the app link with the hashed token.
            return httpx.Response(200, json={
                "action_link": STUB_URL + "/auth/v1/verify?token=live-session-handoff&type=recovery",
                "properties": {"hashed_token": "one-time-recovery-token"}}, request=request)
        if method == "GET" and path.startswith("/auth/v1/admin/users/"):
            return httpx.Response(200, json={"factors": [{"id": f} for f in self.factors]}, request=request)
        if method == "DELETE" and "/factors/" in path:
            self.factors.pop(path.rsplit("/", 1)[1], None)
            return httpx.Response(204, request=request)
        return httpx.Response(404, json={"msg": "not stubbed"}, request=request)

    def paths(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _ in self.calls]


@pytest.fixture()
def signin(monkeypatch):
    stub = StubSignIn()
    monkeypatch.setenv("SUPABASE_URL", STUB_URL)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", SERVICE_KEY)
    monkeypatch.setattr(httpx, "request", stub)
    return stub


@pytest.fixture()
def mail(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(emailer, "email_configured", lambda: True)
    monkeypatch.setattr(emailer, "_send", lambda message: (sent.append(message), emailer._Sent(True, "sent"))[1])
    return sent


# --- running the command ----------------------------------------------------------------------------


def env_for(url: str) -> dict:
    """The environment a server's shell gives the command: the database and the sign-in service."""
    return {"DATABASE_URL": url, "SUPABASE_URL": STUB_URL, "SUPABASE_SERVICE_ROLE_KEY": SERVICE_KEY}


class Run:
    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err


def admin(url: str, *argv: str, environ: dict | None = None, tty: bool = False) -> Run:
    out, err = io.StringIO(), io.StringIO()
    if tty:
        out.isatty = lambda: True  # type: ignore[method-assign]
    code = cli.main(list(argv), environ=environ or env_for(url), stdout=out, stderr=err)
    return Run(code, out.getvalue(), err.getvalue())


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.skipif(
    not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)"))])
def empty_db(request, tmp_path):
    """An empty database: a new SQLite file, or a new database on the local Postgres."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'fresh.db'}"
        return
    admin_url = make_url(PG_URL)
    name = f"rfx_admin_{uuid.uuid4().hex[:10]}"
    server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield admin_url.set(database=name).render_as_string(hide_password=False)
    finally:
        with server.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        server.dispose()


@pytest.fixture()
def served(empty_db):
    """The API, serving from `empty_db` (once it is built)."""
    engine = create_engine(empty_db, **({"connect_args": {"check_same_thread": False}}
                                        if empty_db.startswith("sqlite") else {}))

    def override():
        db = Session(bind=engine)
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    try:
        with TestClient(app) as client:
            yield empty_db, engine, client
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def bearer(subject: str) -> dict:
    now = datetime.now(timezone.utc) - timedelta(seconds=5)
    token = supabase_token(signed_in_at=now, issued_at=now, totp_at=now, subject=subject,
                           session_id=str(uuid.uuid4()))
    return {"Authorization": f"Bearer {token}", "User-Agent": UA}


BOOT = ("bootstrap", "--org", "eastside-health", "--org-name", "Eastside Community Health",
        "--username", "pat.master", "--email", "pat@example.org")


def _bootstrapped(url: str, signin) -> None:
    assert admin(url, "db", "upgrade").code == 0
    done = admin(url, *BOOT, "--apply")
    assert done.code == 0, done.err


def _no_secret(*texts: str) -> None:
    for blob in texts:
        for secret in SECRETS:
            assert secret not in blob


# --- 1. fresh install -----------------------------------------------------------------------------


def test_a_fresh_database_is_built_bootstrapped_and_serves_its_master(served, signin, hs256_mode, caplog):
    url, engine, client = served
    caplog.set_level(logging.DEBUG)
    status = admin(url, "db", "status")
    assert status.code == 1 and "empty" in status.out
    assert client.get("/health").status_code == 200

    up = admin(url, "db", "upgrade")
    assert up.code == 0 and "Applied: " + ", ".join(migrations.REVISIONS) in up.out
    assert admin(url, "db", "upgrade").out.startswith("Nothing to do")

    dry = admin(url, *BOOT)
    assert dry.code == 0 and "Dry run: nothing changed" in dry.out
    assert "Eastside Community Health" in dry.out and "pat@example.org" in dry.out
    with Session(engine) as db:
        assert db.scalar(select(Organization).where(Organization.slug == "eastside-health")) is None
    assert signin.calls == []

    done = admin(url, *BOOT, "--apply")
    assert done.code == 0, done.err
    assert "Done. pat.master is the Master of Eastside Community Health." in done.out
    assert signin.calls == [("POST", "/auth/v1/invite", {"email": "pat@example.org"})]

    me = client.get("/me", headers=bearer("subj-pat"))
    assert me.status_code == 200, me.text
    assert me.json()["username"] == "pat.master" and me.json()["role"] == Role.owner.value
    assert client.get("/health").status_code == 200

    again = admin(url, *BOOT, "--apply")
    assert again.code == 2 and "already has a Master" in again.err
    with Session(engine) as db:
        rows = db.scalars(select(AdminAction)).all()
        assert [(r.command, r.outcome) for r in rows] == [("bootstrap", "completed")]
        assert db.scalar(select(UsageEvent.event_type)) == "user.created"
    _no_secret(up.out, done.out, done.err, caplog.text)


def test_the_first_master_has_the_name_that_was_typed(tmp_path):
    url = f"sqlite:///{tmp_path / 'dev.db'}"
    environ = {"DATABASE_URL": url, "AUTH_DEV_MODE": "1", "APP_ENV": "development"}
    assert admin(url, "db", "upgrade", environ=environ).code == 0
    for name, why in (("Data Hygiene Engine", "reserved"), ("ReferralFinderX (automatic)", "reserved"),
                      ("Pat <b>", "--name was refused"), ("P" * 121, "longer"),
                      ("Pat DOB 01/02/1990", "patient details")):
        done = admin(url, *BOOT, "--name", name, "--apply", environ=environ)
        assert done.code == 2 and why in done.err, done.err
    dry = admin(url, *BOOT, "--name", "José  Muñoz", environ=environ)
    assert dry.code == 0 and "the Master José Muñoz, pat.master <pat@example.org>" in dry.out
    assert admin(url, *BOOT, "--name", "José  Muñoz", "--apply", environ=environ).code == 0
    with Session(create_engine(url)) as db:
        assert db.scalars(select(User.display_name).where(User.role == Role.owner)).one() == "José Muñoz"


@pytest.mark.parametrize("actor, accepted", [
    ("Zoë Núñez", True), ("D’Arcy O'Neil-Smith Jr.", True), ("山田 花子", True), ("Zoe\u0301", True),
    ("Pat 4", False), ("pat@example.org", False), (".Pat", False), ("Pat\u202e", False), ("P" * 81, False), ("", False)])
def test_who_ran_the_command_is_a_plain_name_in_any_language(actor, accepted):
    from app.admin.common import Refused, check_actor

    if accepted:
        assert check_actor(actor)
    else:
        with pytest.raises(Refused, match="plain name"):
            check_actor(actor)


def test_bootstrap_on_a_development_database_needs_no_sign_in_service(tmp_path):
    url = f"sqlite:///{tmp_path / 'dev.db'}"
    environ = {"DATABASE_URL": url, "AUTH_DEV_MODE": "1", "APP_ENV": "development"}
    assert admin(url, "db", "upgrade", environ=environ).code == 0
    dry = admin(url, *BOOT, environ=environ)
    assert dry.code == 0 and "development sign-in" in dry.out
    done = admin(url, *BOOT, "--apply", environ=environ)
    assert done.code == 0, done.err


def test_reset_password_on_the_development_sign_in_is_refused_in_the_dry_run(tmp_path):
    """The development sign-in keeps no passwords: the preview says so instead of promising a mailed link."""
    url = f"sqlite:///{tmp_path / 'dev.db'}"
    environ = {"DATABASE_URL": url, "AUTH_DEV_MODE": "1", "APP_ENV": "development"}
    assert admin(url, "db", "upgrade", environ=environ).code == 0
    assert admin(url, *BOOT, "--apply", environ=environ).code == 0
    for apply in ((), ("--apply",)):
        done = admin(url, "recover", "reset-password", "--org", "eastside-health", "--username", "pat.master",
                     "--reason", "Testing the development sign-in", "--actor", "Jordan Example", *apply,
                     environ=environ)
        assert done.code == 2 and "keeps no passwords" in done.err, done.err
        assert "mail" not in done.out
    with Session(create_engine(url)) as db:
        assert db.scalars(select(AdminAction).where(AdminAction.command == "recover")).all() == []


def test_the_development_sign_in_is_refused_off_sqlite():
    environ = {"DATABASE_URL": "postgresql://rfx@127.0.0.1:1/none", "AUTH_DEV_MODE": "1", "APP_ENV": "development"}
    from app.admin.cli import select_admin_provider
    from app.admin.common import Refused
    with pytest.raises(Refused, match="SQLite"):
        select_admin_provider(environ)


def test_the_command_refuses_without_its_settings(tmp_path):
    assert "DATABASE_URL is not set" in admin("", "db", "status", environ={}).err
    url = f"sqlite:///{tmp_path / 'x.db'}"
    admin(url, "db", "upgrade", environ={"DATABASE_URL": url})
    done = admin(url, *BOOT, environ={"DATABASE_URL": url})
    assert done.code == 2 and "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY" in done.err


def test_bootstrap_and_recover_refuse_a_database_not_at_head(tmp_path, signin):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    for argv in (BOOT, ("recover", "status", "--org", "eastside-health")):
        done = admin(url, *argv)
        assert done.code == 2 and "db upgrade" in done.err


# --- 2. a locked-out clinic -------------------------------------------------------------------------


@pytest.fixture()
def locked_out(served, signin, mail):
    """Eastside, bootstrapped, with one Advanced account; its only Master has lost the authenticator."""
    url, engine, client = served
    _bootstrapped(url, signin)
    with Session(engine) as db:
        org = db.scalar(select(Organization).where(Organization.slug == "eastside-health"))
        db.add(User(org_id=org.id, username="sam.advanced", email="sam@example.org", auth_email="sam@example.org",
                    auth_subject="subj-sam", display_name="Sam Advanced", role=Role.steward))
        db.add(User(org_id=org.id, username="data-hygiene-engine-eastside", email=None,
                    auth_email="engine-eastside@users.referralfinderx.internal", role=Role.staff))
        db.commit()
    signin.calls.clear()
    mail.clear()
    return url, engine, client


RESET = ("recover", "reset-password", "--org", "eastside-health", "--username", "pat.master",
         "--reason", "Pat called from the front desk; authenticator and password both lost", "--actor", "Jordan Example")


def _logs(client) -> list[dict]:
    resp = client.get("/logs", headers=bearer("subj-pat"))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["rows"]


def test_a_locked_out_master_is_recovered_and_the_clinic_sees_it(locked_out, signin, mail, hs256_mode, caplog):
    url, engine, client = locked_out
    caplog.set_level(logging.DEBUG)
    with Session(engine) as db:
        before = db.scalar(select(User).where(User.username == "pat.master")).sessions_valid_from

    dry = admin(url, *RESET)
    assert dry.code == 0, dry.err
    assert "Asks Supabase to mail Pat" not in dry.out  # display name defaults to the username
    assert "pat.master" in dry.out and "1 person at Eastside Community Health will be alerted" in dry.out
    assert "Dry run: nothing changed" in dry.out
    assert signin.calls == [] and mail == []
    with Session(engine) as db:
        assert db.scalars(select(AdminAction).where(AdminAction.command == "recover")).all() == []
        assert db.scalar(select(User).where(User.username == "pat.master")).sessions_valid_from == before

    done = admin(url, *RESET, "--apply")
    assert done.code == 0, done.err
    assert "Supabase is mailing the recovery link" in done.out and "1 alerted, 1 mailed" in done.out
    assert signin.calls == [("POST", "/auth/v1/recover", {"email": "pat@example.org"})]

    mfa = admin(url, "recover", "reset-mfa", "--org", "eastside-health", "--username", "pat.master",
                "--reason", "Authenticator lost with the phone", "--actor", "Jordan Example", "--apply")
    assert mfa.code == 0, mfa.err
    assert "2 second factor(s) removed" in mfa.out
    assert ("DELETE", "/auth/v1/admin/users/subj-pat/factors/f-1") in signin.paths()
    assert signin.factors == {}

    # The clinic's Logs: who, why, what -- never a secret.
    logs = [r for r in _logs(client) if r["event_type"] == "user.breakglass"]
    assert {r["details"]["action"] for r in logs} == {"password_reset", "mfa_reset"}
    for row in logs:
        assert row["details"]["admin"] == "Jordan Example" and row["details"]["username"] == "pat.master"
        assert row["details"]["reason"]
    with Session(engine) as db:
        sam = db.scalar(select(User).where(User.username == "sam.advanced"))
        alerts = db.scalars(select(Notification).where(Notification.user_id == sam.id)).all()
        assert len(alerts) == 2
        assert all("Jordan Example, running the server's admin command" in str(a.payload) for a in alerts)
        assert all("front desk" not in str(a.payload) for a in alerts)  # the reason stays in the Logs
        actions = db.scalars(select(AdminAction).where(AdminAction.command == "recover")).all()
        assert [(a.action, a.outcome, a.actor) for a in actions] == [
            ("reset-password", "completed", "Jordan Example"), ("reset-mfa", "completed", "Jordan Example")]
        audit_blob = str([(e.event_type, e.details) for e in db.scalars(select(UsageEvent)).all()])
        alert_blob = str([a.payload for a in db.scalars(select(Notification)).all()])
        action_blob = str([(a.reason, a.failure) for a in actions])
    assert [m["to"] for m in mail] == ["sam@example.org", "sam@example.org"]
    assert all("An account at your clinic was changed" == m["subject"] for m in mail)
    _no_secret(dry.out, dry.err, done.out, done.err, mfa.out, mfa.err, audit_blob, alert_blob, action_blob,
               str(mail), caplog.text)


def test_promote_master_works_when_the_only_master_is_locked_out(locked_out, hs256_mode, mail):
    url, engine, client = locked_out
    with Session(engine) as db:
        db.scalar(select(User).where(User.username == "pat.master")).disabled_at = datetime.now(timezone.utc)
        db.commit()
    done = admin(url, "recover", "promote-master", "--org", "eastside-health", "--username", "sam.advanced",
                 "--reason", "The only Master left the clinic", "--actor", "Jordan Example", "--apply")
    assert done.code == 0, done.err
    me = client.get("/me", headers=bearer("subj-sam"))
    assert me.status_code == 200 and me.json()["role"] == Role.owner.value
    logs = _logs_as(client, "subj-sam")
    assert any(r["event_type"] == "user.breakglass" and r["details"]["action"] == "promoted_master" for r in logs)


def _logs_as(client, subject) -> list[dict]:
    resp = client.get("/logs", headers=bearer(subject))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["rows"]


def test_status_lists_the_masters_and_their_factors(locked_out, signin):
    url, _, _ = locked_out
    done = admin(url, "recover", "status", "--org", "eastside-health")
    assert done.code == 0 and "pat.master: enabled; second factors: 2" in done.out
    assert [m for m, _ in signin.paths()] == ["GET"]


# --- refusals ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("argv,needle", [
    (("--username", "data-hygiene-engine-eastside", "--reason", "x y", "--actor", "Jordan Example"),
     "organization's system account"),
    (("--username", "pat.master", "--reason", "x y", "--actor", "jordan@example.org"), "plain name"),
    (("--username", "pat.master", "--reason", "", "--actor", "Jordan Example"), "--reason is required"),
    (("--username", "nobody", "--reason", "x y", "--actor", "Jordan Example"), "no account 'nobody'"),
])
def test_recover_refuses_before_changing_anything(locked_out, signin, argv, needle):
    url, engine, _ = locked_out
    done = admin(url, "recover", "reset-password", "--org", "eastside-health", *argv, "--apply")
    assert done.code == 2 and needle in done.err
    assert signin.calls == []
    with Session(engine) as db:
        assert db.scalars(select(AdminAction).where(AdminAction.command == "recover")).all() == []


def test_disabling_the_last_master_is_refused(locked_out):
    url, _, _ = locked_out
    done = admin(url, "recover", "disable", "--org", "eastside-health", "--username", "pat.master",
                 "--reason", "Testing the last Master rule", "--actor", "Jordan Example", "--apply")
    assert done.code == 2 and "at least one enabled Master" in done.err


def test_disable_then_enable_round_trip(locked_out):
    url, engine, _ = locked_out
    common = ("--org", "eastside-health", "--username", "sam.advanced", "--reason", "Left for a month",
              "--actor", "Jordan Example", "--apply")
    assert admin(url, "recover", "disable", *common).code == 0
    with Session(engine) as db:
        assert db.scalar(select(User).where(User.username == "sam.advanced")).disabled_at is not None
    assert admin(url, "recover", "disable", *common).code == 2
    assert admin(url, "recover", "enable", *common).code == 0
    with Session(engine) as db:
        assert db.scalar(select(User).where(User.username == "sam.advanced")).disabled_at is None


def test_apply_is_refused_when_the_audit_cannot_be_written(locked_out, signin, monkeypatch):
    url, engine, _ = locked_out

    def broken(*_a, **_k):
        raise RuntimeError("the audit table is gone")

    monkeypatch.setattr(recovery.audit, "record", broken)
    done = admin(url, *RESET, "--apply")
    assert done.code == 2 and "audit log cannot be written" in done.err
    assert signin.calls == []  # the sign-in service was never asked
    with Session(engine) as db:
        pat = db.scalar(select(User).where(User.username == "pat.master"))
        assert pat.disabled_at is None
        assert db.scalar(select(UsageEvent).where(UsageEvent.event_type == "user.breakglass")) is None


def test_a_sign_in_service_failure_is_recorded_and_changes_nothing_else(locked_out, signin, monkeypatch):
    url, engine, _ = locked_out
    real = signin.__call__

    def failing(method, url_, **kwargs):
        if url_.endswith("/auth/v1/recover"):
            return httpx.Response(429, json={"msg": "rate limited"}, request=httpx.Request(method, url_))
        return real(method, url_, **kwargs)

    monkeypatch.setattr(httpx, "request", failing)
    done = admin(url, *RESET, "--apply")
    assert done.code == 1 and "rate limited" in done.err and SERVICE_KEY not in done.err
    with Session(engine) as db:
        rows = db.scalars(select(AdminAction).where(AdminAction.command == "recover")).all()
        assert [(r.outcome, r.failure) for r in rows] == [("failed", "sign-in service: Could not start the "
                                                                      "password recovery: rate limited")]
        assert db.scalar(select(UsageEvent).where(UsageEvent.event_type == "user.breakglass")) is None


# --- --show-link-once -------------------------------------------------------------------------------


def test_show_link_once_refuses_when_the_output_is_not_a_terminal(locked_out, signin):
    url, _, _ = locked_out
    done = admin(url, *RESET, "--show-link-once", "--apply")
    assert done.code == 2 and "only with the output on a terminal" in done.err
    assert signin.calls == []


def test_show_link_once_refuses_without_an_app_address(locked_out, signin):
    url, _, _ = locked_out
    done = admin(url, *RESET, "--show-link-once", "--apply", tty=True)
    assert done.code == 2 and "needs FRONTEND_URL" in done.err
    assert signin.calls == []


def test_show_link_once_prints_the_link_once_to_stdout_and_nowhere_else(locked_out, signin, mail, caplog):
    url, engine, _ = locked_out
    caplog.set_level(logging.DEBUG)
    done = admin(url, *RESET, "--show-link-once", "--apply", tty=True,
                 environ={**env_for(url), "FRONTEND_URL": APP_URL + "/"})
    assert done.code == 0, done.err
    assert done.out.count(LINK) == 1 and LINK not in done.err
    assert "live-session-handoff" not in done.out and "/verify" not in done.out
    assert signin.paths() == [("POST", "/auth/v1/admin/generate_link")]
    assert signin.calls[0][2]["redirect_to"] == APP_URL
    with Session(engine) as db:
        stored = str([(e.details) for e in db.scalars(select(UsageEvent)).all()]) + \
            str([n.payload for n in db.scalars(select(Notification)).all()]) + \
            str([(a.reason, a.failure) for a in db.scalars(select(AdminAction)).all()])
    _no_secret(stored, str(mail), caplog.text)


# --- never over HTTP --------------------------------------------------------------------------------


def test_no_route_reaches_the_admin_command():
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        module = getattr(endpoint, "__module__", "") or ""
        assert not module.startswith("app.admin"), route.path


def test_the_api_never_imports_the_admin_command():
    """Importing the API leaves the package unloaded, and no app module outside it names it."""
    done = subprocess.run(
        [sys.executable, "-c", "import sys; import app.main; "
         "print(sorted(m for m in sys.modules if m.startswith('app.admin')))"],
        cwd=str(ROOT), env={"PATH": "/usr/bin:/bin", "DATABASE_URL": os.environ["DATABASE_URL"],
                            "AUTH_DEV_MODE": "1", "APP_ENV": "development", "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"
    offenders = []
    for path in (ROOT / "app").rglob("*.py"):
        if "admin" in path.relative_to(ROOT / "app").parts[:1]:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.ImportFrom) and node.module and (
                    node.module.startswith("app.admin") or (node.level and node.module.startswith("admin"))):
                offenders.append(str(path))
            if isinstance(node, ast.Import) and any(a.name.startswith("app.admin") for a in node.names):
                offenders.append(str(path))
            if isinstance(node, ast.ImportFrom) and node.module in ("app", None) and any(
                    a.name == "admin" for a in node.names):
                offenders.append(str(path))
    assert offenders == []


def test_recovery_never_makes_a_password():
    """Recovery never makes or sets a password, not even a temporary one."""
    for path in list((ROOT / "app").rglob("*.py")) + list(ROOT.glob("*.py")) + list((ROOT / "tools").glob("*.py")):
        assert "def generate_temp_password" not in path.read_text(encoding="utf-8"), path
    for path in (ROOT / "app" / "admin").rglob("*.py"):
        body = path.read_text(encoding="utf-8")
        assert "temp_password" not in body and "set_password" not in body, path
