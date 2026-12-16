"""The kept session's limits and the one log line on a failed sign-in-service call (the
password-change route itself is covered in tests/test_own_password_change_sessions.py).

- The kept session is spared only while the cut-off it was kept with stands: any later cut-off (a
  Master's sign-out-everywhere here) refuses it too.
- A token with no `session_id` is never spared.
- A failed sign-in-service call logs exactly one line that names neither the token nor the bearer.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import jwt
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from ._auth_providers import sign_in_service, token_sign_in, use
from app import auth_provider
from app.auth_provider import DevProvider, SupabaseProvider
from app import auth
from app.models import User

from .conftest import auth_headers
from .test_session_revocation_survives_refresh import ISSUER, SECRET, SUBJECT, assert_refused, present, supabase_token
from ._minimal_insert import minimal_insert
from ._schema_template import create_schema

ROUTE = "/me/password-changed"
SERVICE_URL = "https://project.example.test"
CALLING = "aaaaaaaa-0000-0000-0000-000000000011"
PG_URL = os.environ.get("RFX_TEST_PG_URL", "").strip()


@pytest.fixture()
def hs256(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


@pytest.fixture()
def staff(seeded, db_session):
    person = seeded["users"]["staff"]
    person.auth_subject = SUBJECT
    person.auth_email = "staff@example.org"
    db_session.commit()
    return person


def _calling_token(session_id: str = CALLING) -> str:
    now = datetime.now(timezone.utc)
    return supabase_token(signed_in_at=now - timedelta(minutes=20), issued_at=now - timedelta(minutes=1),
                          totp_at=now - timedelta(minutes=20), session_id=session_id)


def _change(client, token: str):
    resp = client.post(ROUTE, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 204, resp.text
    return resp


# --- the kept session's limits ----------------------------------------------------------------


def test_the_kept_session_is_recorded_on_the_callers_row(client, db_session, staff, hs256):
    _change(client, _calling_token())
    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_kept_session == CALLING


def test_a_later_masters_sign_out_everywhere_refuses_the_kept_session_too(
        client, db_session, staff, hs256, monkeypatch):
    token = _calling_token()
    _change(client, token)
    db_session.expire_all()
    assert present(db_session, token).id == staff.id
    # The Master acts through the suite's dev sign-in (no token check), then tokens are checked again.
    tokens = auth_provider.current()
    use(monkeypatch, DevProvider())
    with patch.object(httpx, "post"):
        resp = client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text
    use(monkeypatch, tokens)
    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_kept_session is None
    assert_refused(db_session, token)


def test_any_direct_write_of_the_cutoff_clears_the_kept_session(db_session, staff):
    staff.sessions_valid_from = datetime.now(timezone.utc)
    staff.sessions_kept_session = CALLING
    db_session.commit()
    staff.sessions_valid_from = datetime.now(timezone.utc)
    db_session.commit()
    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_kept_session is None


def test_a_token_without_a_session_id_is_never_spared(db_session, staff, hs256):
    now = datetime.now(timezone.utc)
    staff.sessions_valid_from = now
    staff.sessions_kept_session = CALLING
    db_session.commit()
    claims = {
        "sub": SUBJECT, "email": "staff@example.org", "aud": "authenticated", "iss": ISSUER,
        "iat": int((now - timedelta(minutes=1)).timestamp()), "exp": int((now + timedelta(hours=1)).timestamp()),
        "aal": "aal1", "amr": [{"method": "password", "timestamp": int((now - timedelta(minutes=20)).timestamp())}],
        "role": "authenticated",
    }
    assert_refused(db_session, jwt.encode(claims, SECRET, algorithm="HS256"))


def test_another_session_cannot_borrow_the_kept_one(db_session, staff, hs256):
    staff.sessions_valid_from = datetime.now(timezone.utc)
    staff.sessions_kept_session = CALLING
    db_session.commit()
    assert_refused(db_session, _calling_token("eeeeeeee-0000-0000-0000-000000000099"))


# --- the one log line --------------------------------------------------------------------------


@pytest.fixture()
def proven(monkeypatch):
    """The sign-in service's proof of a recent change answers "proven" (its own cases are below)."""
    from app.routers import password_changed

    monkeypatch.setattr(password_changed, "prove_recent_change", lambda *_a, **_k: password_changed.PROVEN)


@pytest.mark.parametrize("failure", ["raises", "refused"])
def test_a_failed_service_call_logs_one_line_without_the_token(
        client, db_session, staff, hs256, monkeypatch, caplog, failure, proven):
    sign_in_service(monkeypatch, SERVICE_URL)
    if failure == "raises":
        patcher = patch.object(httpx, "post", side_effect=httpx.ConnectError("down"))
    else:
        patcher = patch.object(httpx, "post", return_value=httpx.Response(500, text="boom"))
    token = _calling_token()
    with patcher, caplog.at_level(logging.WARNING, logger="app.routers.password_changed"):
        _change(client, token)
    lines = [r.getMessage() for r in caplog.records if r.name == "app.routers.password_changed"]
    assert len(lines) == 1, lines
    assert "did not end other sessions" in lines[0]
    assert token not in caplog.text and "bearer" not in lines[0].lower()


def test_an_accepted_service_call_logs_nothing(client, db_session, staff, hs256, monkeypatch, caplog, proven):
    sign_in_service(monkeypatch, SERVICE_URL)
    with patch.object(httpx, "post", return_value=httpx.Response(204)), \
            caplog.at_level(logging.DEBUG, logger="app.routers.password_changed"):
        _change(client, _calling_token())
    assert [r for r in caplog.records if r.name == "app.routers.password_changed"] == []


pg = pytest.mark.skipif(not PG_URL, reason="set RFX_TEST_PG_URL to a local Postgres")


# =================================================================================================
# Races on the kept session, the logout call's key, and proof of a real change
# =================================================================================================

PROJECT_KEY = "fictional-project-key-not-a-secret"
THIEF = "dddddddd-0000-0000-0000-000000000044"


def _claims(session_id: str, *, signed_in_minutes_ago: int = 60) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "sub": SUBJECT, "iat": int((now - timedelta(minutes=1)).timestamp()), "session_id": session_id,
        "amr": [{"method": "password", "timestamp": int((now - timedelta(minutes=signed_in_minutes_ago)).timestamp())}],
    }


def _masters_cutoff(loaded: User, at: datetime) -> None:
    """What every other cut-off writer does (users.py sign-out-everywhere, resets, break-glass): set the
    cut-off through the ORM attribute on the row its request loaded earlier (held, so the session's
    identity map keeps the stale copy, as a live request does)."""
    loaded.sessions_valid_from = at


# --- the kept-session race, in both orders ------------------------------------------------------


def test_order1_on_sqlite_a_cutoff_on_a_row_loaded_earlier_still_clears_the_kept_session(
        db_session, staff):
    """Order 1 without row locks (SQLite): the Master's request loads the row (kept = null); the
    thief's change commits kept = S_att; the Master's cut-off commits. The clear must be written."""
    from sqlalchemy.orm import Session as OrmSession

    master = OrmSession(bind=db_session.get_bind())
    try:
        loaded = master.get(User, staff.id)  # loaded: kept is null
        staff.sessions_valid_from = datetime.now(timezone.utc)
        staff.sessions_kept_session = THIEF
        db_session.commit()
        _masters_cutoff(loaded, datetime.now(timezone.utc) + timedelta(seconds=2))
        master.commit()
    finally:
        master.close()
    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_kept_session is None


def test_the_route_rereads_the_row_under_a_lock_and_rechecks_the_caller(db_session, staff):
    """A cut-off that committed after the signed-in check refuses the caller on the locked row with a 401,
    and the route never writes a kept session over it (the SQLite half; Postgres below)."""
    from fastapi import HTTPException

    from app.routers import password_changed

    stale = db_session.get(User, staff.id)  # what get_current_user loaded
    db_session.execute(text("UPDATE users SET sessions_valid_from = :t WHERE id = :i"),
                       {"t": datetime.now(timezone.utc), "i": staff.id})
    with pytest.raises(HTTPException) as refused:
        password_changed._locked_and_still_usable(db_session, stale, _claims(THIEF))
    assert refused.value.status_code == 401


def _pg_db():
    import db_url_guard

    assert db_url_guard.classify_url(PG_URL) == db_url_guard.LOCAL_POSTGRES, "RFX_TEST_PG_URL must be local"
    name = f"sp_race_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    create_schema(engine)
    with engine.begin() as conn:
        minimal_insert(conn, "organizations", id="org-1", slug="org-one", name="Org One Example")
        minimal_insert(conn, "users", id="user-1", org_id="org-1", username="ada.example", auth_subject=SUBJECT)
    return admin, name, engine


@pytest.fixture()
def race_pg():
    admin, name, engine = _pg_db()
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _stored(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT sessions_valid_from, sessions_kept_session FROM users "
                                 "WHERE id = 'user-1'")).one()


def _thiefs_change(session) -> None:
    """The route's write half, as `password_changed` runs it once the proof passed."""
    from app.routers import password_changed

    user = password_changed._locked_and_still_usable(session, session.get(User, "user-1"), _claims(THIEF))
    user.sessions_valid_from = datetime.now(timezone.utc)
    user.sessions_kept_session = THIEF
    session.commit()


@pg
def test_order1_on_postgres_the_masters_later_commit_clears_the_kept_session(race_pg):
    """Attack order 1: the Master's request loads the row (kept null); the thief's change commits
    kept = S_att; the Master's cut-off commits after it. The thief's session must not be spared."""
    from sqlalchemy.orm import Session as OrmSession

    master, thief = OrmSession(bind=race_pg), OrmSession(bind=race_pg)
    try:
        loaded = master.get(User, "user-1")  # the Master's request read the row: kept is null
        _thiefs_change(thief)
        assert _stored(race_pg)[1] == THIEF
        _masters_cutoff(loaded, datetime.now(timezone.utc) + timedelta(seconds=2))
        master.commit()
    finally:
        master.close()
        thief.close()
    cutoff, kept = _stored(race_pg)
    assert kept is None, "the Master's cut-off left the thief's session kept"
    with OrmSession(bind=race_pg) as check:
        with pytest.raises(Exception) as refused:
            auth._usable_account(check.get(User, "user-1"), _claims(THIEF)["iat"],
                                 auth.token_signed_in_at(_claims(THIEF)), THIEF)
        assert getattr(refused.value, "status_code", None) == 401


@pg
def test_order2_on_postgres_a_masters_cutoff_committed_mid_request_refuses_the_thief(race_pg):
    """Attack order 2: the thief's request loads the row before the Master's commit and writes after
    it. The locked re-read sees the Master's cut-off and answers 401; nothing is written over it."""
    from fastapi import HTTPException
    from sqlalchemy.orm import Session as OrmSession

    master, thief = OrmSession(bind=race_pg), OrmSession(bind=race_pg)
    try:
        held = thief.get(User, "user-1")  # get_current_user passed: no cut-off yet  # noqa: F841
        masters_at = datetime.now(timezone.utc)
        _masters_cutoff(master.get(User, "user-1"), masters_at)
        master.commit()
        with pytest.raises(HTTPException) as refused:
            _thiefs_change(thief)
        assert refused.value.status_code == 401
        thief.rollback()
    finally:
        master.close()
        thief.close()
    cutoff, kept = _stored(race_pg)
    assert kept is None and abs((cutoff - masters_at).total_seconds()) < 1


@pg
def test_on_postgres_a_master_writing_while_the_change_holds_the_lock_waits_and_wins(race_pg):
    """The thief's change holds the row lock; the Master's cut-off blocks on it, then commits after the
    thief and clears the kept session."""
    import threading

    from sqlalchemy.orm import Session as OrmSession

    from app.routers import password_changed

    thief = OrmSession(bind=race_pg)
    done = threading.Event()
    errors: list[BaseException] = []

    def masters_request():
        try:
            with OrmSession(bind=race_pg) as master:
                loaded = master.get(User, "user-1")  # loaded before the thief commits: kept is null
                _masters_cutoff(loaded, datetime.now(timezone.utc) + timedelta(seconds=2))
                master.commit()  # blocks on the thief's row lock
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    try:
        user = password_changed._locked_and_still_usable(thief, thief.get(User, "user-1"), _claims(THIEF))
        worker = threading.Thread(target=masters_request)
        worker.start()
        assert not done.wait(1.0), "the Master's write did not wait for the row lock"
        user.sessions_valid_from = datetime.now(timezone.utc)
        user.sessions_kept_session = THIEF
        thief.commit()
        assert done.wait(10.0)
        worker.join(5)
    finally:
        thief.close()
    assert not errors, errors
    assert _stored(race_pg)[1] is None


# --- the project apikey on the sign-in-service logout call ------------------------------------------


def test_the_password_change_logout_carries_the_project_apikey(
        client, db_session, staff, hs256, monkeypatch, proven):
    sign_in_service(monkeypatch, SERVICE_URL, PROJECT_KEY)
    token = _calling_token()
    with patch.object(httpx, "post", return_value=httpx.Response(204)) as post:
        _change(client, token)
    (call,) = [c for c in post.call_args_list if "/logout" in str(c.args[0])]
    assert str(call.args[0]) == f"{SERVICE_URL}/auth/v1/logout?scope=others"
    assert call.kwargs["headers"] == {"Authorization": f"Bearer {token}", "apikey": PROJECT_KEY}


# --- proof of a real change ------------------------------------------------------------------------


def _user_answer(updated_minutes_ago: float, subject: str = SUBJECT) -> httpx.Response:
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=updated_minutes_ago)).isoformat().replace("+00:00", "Z")
    return httpx.Response(200, json={"id": subject, "updated_at": stamp})


@pytest.fixture()
def service(monkeypatch):
    sign_in_service(monkeypatch, SERVICE_URL, PROJECT_KEY)


def _refused_rows(db_session):
    from app.models import UsageEvent

    return db_session.query(UsageEvent).filter(UsageEvent.event_type == "user.password_changed_refused").all()


def test_a_proven_recent_change_keeps_the_session_and_asks_with_the_callers_token(
        client, db_session, staff, hs256, service):
    token = _calling_token()
    with patch.object(httpx, "get", return_value=_user_answer(0.5)) as get, \
            patch.object(httpx, "post", return_value=httpx.Response(204)):
        _change(client, token)
    (call,) = get.call_args_list
    assert str(call.args[0]) == f"{SERVICE_URL}/auth/v1/user"
    assert call.kwargs["headers"] == {"Authorization": f"Bearer {token}", "apikey": PROJECT_KEY}
    db_session.expire_all()
    assert db_session.get(User, staff.id).sessions_kept_session == CALLING


@pytest.mark.parametrize("answer", ["not_recent", "other_account", "token_refused"])
def test_no_proof_is_refused_403_with_no_cutoff_one_log_line_and_an_audit_row(
        client, db_session, staff, hs256, service, caplog, answer):
    from app.routers import password_changed

    reply = {"not_recent": _user_answer(30), "other_account": _user_answer(0.5, "someone-else"),
             "token_refused": httpx.Response(401, json={"msg": "invalid"})}[answer]
    token = _calling_token()
    with patch.object(httpx, "get", return_value=reply), patch.object(httpx, "post") as post, \
            caplog.at_level(logging.DEBUG, logger="app.routers.password_changed"):
        resp = client.post(ROUTE, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403 and resp.json()["detail"] == password_changed.NOT_PROVEN
    post.assert_not_called()
    db_session.expire_all()
    row = db_session.get(User, staff.id)
    assert row.sessions_valid_from is None and row.sessions_kept_session is None
    lines = [r.getMessage() for r in caplog.records if r.name == "app.routers.password_changed"]
    assert len(lines) == 1 and "refused" in lines[0], lines
    assert token not in caplog.text and PROJECT_KEY not in caplog.text
    refused = _refused_rows(db_session)
    assert len(refused) == 1 and refused[0].user_id == staff.id


@pytest.mark.parametrize("failure", ["raises", "server_error"])
def test_the_service_unreachable_is_a_503_and_nothing_changes(
        client, db_session, staff, hs256, service, caplog, failure):
    from app.routers import password_changed

    if failure == "raises":
        patcher = patch.object(httpx, "get", side_effect=httpx.ConnectError("down"))
    else:
        patcher = patch.object(httpx, "get", return_value=httpx.Response(503, text="busy"))
    with patcher, patch.object(httpx, "post") as post, \
            caplog.at_level(logging.DEBUG, logger="app.routers.password_changed"):
        resp = client.post(ROUTE, headers={"Authorization": f"Bearer {_calling_token()}"})
    assert resp.status_code == 503 and resp.json()["detail"] == password_changed.SERVICE_UNREACHABLE
    post.assert_not_called()
    db_session.expire_all()
    row = db_session.get(User, staff.id)
    assert row.sessions_valid_from is None and row.sessions_kept_session is None
    assert len([r for r in caplog.records if r.name == "app.routers.password_changed"]) == 1
    assert _refused_rows(db_session) == []


def test_with_no_sign_in_service_outside_dev_mode_the_proof_fails_closed(monkeypatch):
    from app.routers import password_changed

    use(monkeypatch, SupabaseProvider(jwt_secret=SECRET))
    assert password_changed.prove_recent_change("Bearer x", SUBJECT) == password_changed.UNREACHABLE
