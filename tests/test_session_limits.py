"""Clinic sessions end on the server (OWASP ASVS 4.0 V3.3.1, V3.3.2, V3.3.4).

A clinic sign-in ends after 12 hours however active, or after 60 minutes untouched, and Sign out ends the
session on the server. The API enforces both limits on its own, so it does not rely on the sign-in service's
project setting alone:

1. `POST /me/sign-out` ends the caller's `user_sessions` row (`end_reason = 'signed_out'`); any later request with
   that session's token -- still unexpired, or refreshed -- answers 401.
2. A session older than `CLINIC_SESSION_MAX_HOURS` (default 12) since its password sign-in answers 401; a session
   with no API request for `CLINIC_SESSION_IDLE_MINUTES` (default 60) answers 401. Activity just under the idle
   limit keeps it alive; over it ends it. The operators' own 12-hour cap is unchanged.
3. Each of these 401s carries a code and a plain sentence the app can show ("signed out after 60 minutes without
   activity" / "signed out after 12 hours"), never internals.
4. The end-reason check takes the new words.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import update

from app import auth
from app import user_sessions as us
from app.models import UserSession
from app.routers import sign_out as sign_out_router

from ._auth_providers import sign_in_service
from .test_one_session_per_device_kind import (  # noqa: F401  -- fixtures
    IPHONE,
    S_A,
    S_B,
    WINDOWS_CHROME,
    _present,
    _refused,
    _rows,
    _token,
    hs256,
    staff,
)
from .test_session_revocation_survives_refresh import supabase_token

ROUTE = "/me/sign-out"


def _headers(token: str, ua: str = WINDOWS_CHROME) -> dict:
    return {"Authorization": f"Bearer {token}", "User-Agent": ua}


def _age_row(db, session_id: str, *, idle: timedelta) -> None:
    """Make the session's last API request `idle` ago (as if nobody had touched it since)."""
    db.execute(update(UserSession).where(UserSession.session_id == session_id)
               .values(last_seen_at=datetime.now(timezone.utc) - idle))
    db.commit()


# --- 1. the server sign-out ------------------------------------------------------------------------


def test_the_route_is_mounted_once_as_a_post():
    from app.main import app
    found = [r for r in app.routes if getattr(r, "path", None) == ROUTE]
    assert len(found) == 1 and found[0].methods == {"POST"}


def test_sign_out_ends_the_row_and_the_same_token_is_refused(client, db_session, staff, hs256):
    token = _token(S_A)
    assert client.get("/me", headers=_headers(token)).status_code == 200
    resp = client.post(ROUTE, headers=_headers(token))
    assert resp.status_code == 204
    row = _rows(db_session, staff.id)[0]
    assert row.ended_at is not None and row.end_reason == "signed_out"
    # The token has not expired (issued a minute ago, an hour's life), yet every request with it is refused.
    again = client.get("/me", headers=_headers(token))
    assert again.status_code == 401
    assert again.json() == {"detail": {"code": "signed_out", "message": us.SIGNED_OUT_MESSAGE}}
    assert client.post(ROUTE, headers=_headers(token)).status_code == 401


def test_a_refreshed_token_of_a_signed_out_session_is_refused_too(client, db_session, staff, hs256):
    token = _token(S_A, minutes_ago=20)
    client.get("/me", headers=_headers(token))
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    # A refresh keeps the session id and the sign-in time and mints a new `iat`.
    refreshed = _token(S_A, minutes_ago=20, issued_minutes_ago=0)
    assert _refused(db_session, refreshed)["code"] == "signed_out"


def test_sign_out_ends_only_the_calling_session(client, db_session, staff, hs256):
    computer, phone = _token(S_A), _token(S_B)
    assert client.get("/me", headers=_headers(computer)).status_code == 200
    assert client.get("/me", headers=_headers(phone, IPHONE)).status_code == 200
    assert client.post(ROUTE, headers=_headers(computer)).status_code == 204
    assert client.get("/me", headers=_headers(phone, IPHONE)).status_code == 200
    assert client.get("/me", headers=_headers(computer)).status_code == 401


def test_sign_out_of_a_session_never_recorded_still_ends_it(client, db_session, staff, seeded, hs256):
    """A demo invite records no session (not limited); signing out writes an ended row so the token stops."""
    staff.expires_at = datetime.now(timezone.utc) + timedelta(days=2)
    db_session.commit()
    token = _token(S_A)
    assert client.get("/me", headers=_headers(token)).status_code == 200
    assert _rows(db_session, staff.id) == []
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    [row] = _rows(db_session, staff.id)
    assert row.end_reason == "signed_out" and row.ended_at is not None
    assert client.get("/me", headers=_headers(token)).status_code == 401


def test_sign_out_also_ends_the_session_at_the_sign_in_service(client, db_session, staff, hs256, monkeypatch):
    calls = []
    monkeypatch.setattr(sign_out_router, "end_service_session", lambda authorization: calls.append(authorization))
    token = _token(S_A)
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    assert calls == [f"Bearer {token}"]


def test_the_service_call_is_scope_local_and_never_fails_the_sign_out(monkeypatch):
    sent = []

    class _Resp:
        status_code = 204

    sign_in_service(monkeypatch, "https://signin.example.test")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append(url) or _Resp())
    assert sign_out_router.end_service_session("Bearer x") is True
    assert sent == ["https://signin.example.test/auth/v1/logout?scope=local"]

    def boom(*_a, **_k):
        raise OSError("down")

    monkeypatch.setattr(httpx, "post", boom)
    assert sign_out_router.end_service_session("Bearer x") is False


def test_a_failed_server_write_is_not_reported_as_signed_out(client, db_session, staff, hs256, monkeypatch):
    token = _token(S_A)
    client.get("/me", headers=_headers(token))
    monkeypatch.setattr(us, "sign_out", lambda *_a, **_k: False)
    resp = client.post(ROUTE, headers=_headers(token))
    assert resp.status_code == 503
    assert resp.json()["detail"] == sign_out_router.NOT_ENDED


# --- 2. the two limits ----------------------------------------------------------------------------


def test_the_limits_are_named_settings_with_their_defaults():
    assert us.CLINIC_SESSION_MAX_HOURS == 12
    assert us.CLINIC_SESSION_IDLE_MINUTES == 60
    assert us.max_age() == timedelta(hours=12)
    assert us.idle_limit() == timedelta(minutes=60)


@pytest.mark.parametrize("raw,expected", [("8", 8), (" 24 ", 24), ("0", 12), ("-3", 12), ("twelve", 12), ("", 12)])
def test_a_bad_setting_falls_back_to_the_default(monkeypatch, raw, expected):
    monkeypatch.setenv("CLINIC_SESSION_MAX_HOURS", raw)
    assert us._positive_int_setting("CLINIC_SESSION_MAX_HOURS", 12) == expected


def test_a_sign_in_just_under_12_hours_old_is_let_through(db_session, staff, hs256):
    _present(db_session, _token(S_A, minutes_ago=12 * 60 - 2))


def test_a_sign_in_over_12_hours_old_is_refused_however_active(db_session, staff, hs256):
    first = _token(S_A, minutes_ago=11 * 60)
    _present(db_session, first)  # active all along: last seen just now
    late = _token(S_A, minutes_ago=12 * 60 + 1)
    detail = _refused(db_session, late)
    assert detail == {"code": "time_limit", "message": us.time_limit_message()}
    assert _rows(db_session, staff.id)[0].end_reason == "time_limit"


def test_the_12_hours_count_from_the_password_not_a_later_code(db_session, staff, hs256):
    """A later second-factor code (or a refresh) cannot move the start of the 12 hours."""
    now = datetime.now(timezone.utc)
    token = supabase_token(signed_in_at=now - timedelta(hours=13), totp_at=now - timedelta(minutes=5),
                           issued_at=now - timedelta(minutes=1), session_id=S_A)
    assert _refused(db_session, token)["code"] == "time_limit"


def test_the_12_hours_apply_to_a_session_never_recorded(db_session, staff, hs256):
    staff.expires_at = datetime.now(timezone.utc) + timedelta(days=2)
    db_session.commit()
    assert _refused(db_session, _token(S_A, minutes_ago=13 * 60))["code"] == "time_limit"


def test_activity_just_under_60_minutes_keeps_the_session_alive(db_session, staff, hs256):
    token = _token(S_A)
    _present(db_session, token)
    _age_row(db_session, S_A, idle=timedelta(minutes=59, seconds=30))
    _present(db_session, token)
    row = _rows(db_session, staff.id)[0]
    assert row.ended_at is None
    # The request counted as activity: the idle clock starts again.
    assert datetime.now(timezone.utc) - us._aware(row.last_seen_at) < timedelta(minutes=1)
    _age_row(db_session, S_A, idle=timedelta(minutes=59, seconds=30))
    _present(db_session, token)


def test_over_60_minutes_without_activity_ends_the_session(db_session, staff, hs256):
    token = _token(S_A)
    _present(db_session, token)
    # 61m30s since the stored write. `last_seen_at` is written at most once a minute, so 60m30s since the write
    # can be under 60 minutes since the last request; the refusal waits until 60 minutes are certain (see the
    # test just below for 60m30s).
    _age_row(db_session, S_A, idle=timedelta(minutes=61, seconds=30))
    detail = _refused(db_session, token)
    assert detail == {"code": "idle", "message": us.idle_message()}
    row = _rows(db_session, staff.id)[0]
    assert row.ended_at is not None and row.end_reason == "idle"
    # A refresh of the same session does not bring it back, even once a request has been refused.
    refreshed = _token(S_A, issued_minutes_ago=0)
    assert _refused(db_session, refreshed)["code"] == "idle"


def test_idle_never_ends_a_session_before_60_minutes_are_certain(db_session, staff, hs256):
    # A request within a minute of the last write does not move `last_seen_at`, so a write 60m30s
    # ago may stand for a request 59m31s ago. Not refused yet; refused once 60 minutes plus that minute have gone.
    token = _token(S_A)
    _present(db_session, token)
    _age_row(db_session, S_A, idle=timedelta(minutes=60, seconds=30))
    _present(db_session, token)
    assert _rows(db_session, staff.id)[0].ended_at is None
    _age_row(db_session, S_A, idle=us.idle_limit() + us.SEEN_EVERY + timedelta(seconds=5))
    assert _refused(db_session, token)["code"] == "idle"


def _push_back(db, session_id: str, by: timedelta) -> None:
    """Move the session's last activity `by` further into the past (time passing with nobody touching it)."""
    row = db.query(UserSession).filter(UserSession.session_id == session_id).one()
    db.execute(update(UserSession).where(UserSession.session_id == session_id)
               .values(last_seen_at=us._aware(row.last_seen_at) - by))
    db.commit()


def test_ten_background_polls_59_minutes_apart_do_not_keep_an_untouched_session_alive(
        client, db_session, staff, hs256):
    # The app polls GET /notifications once a minute in every open tab. Those polls carry
    # `X-RFX-Background: 1` and are not activity, so a tab nobody touches still ends after 60 minutes of no input.
    token = _token(S_A)
    poll = {**_headers(token), "X-RFX-Background": "1"}
    assert client.get("/me", headers=_headers(token)).status_code == 200  # a real request records the session
    answers = []
    for _ in range(10):
        _push_back(db_session, S_A, timedelta(minutes=59))
        answers.append(client.get("/notifications", headers=poll).status_code)
    # The first poll lands 59 minutes after the person's last request: still inside the limit, but it does not
    # restart the clock, so the second one (118 minutes of nobody) is refused and the session stays ended.
    assert answers[0] == 200 and set(answers[1:]) == {401}, answers
    row = _rows(db_session, staff.id)[0]
    assert row.ended_at is not None and row.end_reason == "idle"


def test_a_background_poll_does_not_move_the_idle_clock_but_a_real_request_does(client, db_session, staff, hs256):
    token = _token(S_A)
    assert client.get("/me", headers=_headers(token)).status_code == 200
    _age_row(db_session, S_A, idle=timedelta(minutes=30))
    before = _rows(db_session, staff.id)[0].last_seen_at
    assert client.get("/notifications", headers={**_headers(token), "X-RFX-Background": "1"}).status_code == 200
    assert _rows(db_session, staff.id)[0].last_seen_at == before
    assert client.get("/notifications", headers=_headers(token)).status_code == 200
    assert datetime.now(timezone.utc) - us._aware(_rows(db_session, staff.id)[0].last_seen_at) < timedelta(minutes=1)


def _claims_token(*, drop: str) -> str:
    """A clinic token like Supabase's, minus one claim the server's limits key on."""
    import jwt as _jwt

    from .test_session_revocation_survives_refresh import ISSUER as _ISS
    from .test_session_revocation_survives_refresh import SECRET as _SECRET
    from .test_session_revocation_survives_refresh import SUBJECT as _SUB
    from .test_session_revocation_survives_refresh import _ts
    now = datetime.now(timezone.utc)
    claims = {"sub": _SUB, "email": "staff@example.org", "aud": "authenticated", "iss": _ISS,
              "iat": _ts(now), "exp": _ts(now + timedelta(hours=1)), "aal": "aal2", "session_id": S_A,
              "amr": [{"method": "totp", "timestamp": _ts(now)}, {"method": "password", "timestamp": _ts(now)}],
              "role": "authenticated"}
    claims.pop(drop)
    return _jwt.encode(claims, _SECRET, algorithm="HS256")


@pytest.mark.parametrize("claim", ["session_id", "amr"])
def test_a_clinic_token_without_a_session_id_or_amr_is_refused(client, db_session, staff, hs256, claim):
    # Without `session_id` there is nothing to sign out or time out for idle; without `amr`
    # there is no sign-in time for the 12 hours. Supabase always sends both, so a token lacking one is refused.
    token = _claims_token(drop=claim)
    assert client.get("/me", headers=_headers(token)).status_code == 401
    assert client.post(ROUTE, headers=_headers(token)).status_code == 401


def test_the_limits_follow_their_settings(db_session, staff, hs256, monkeypatch):
    monkeypatch.setattr(us, "CLINIC_SESSION_IDLE_MINUTES", 15)
    monkeypatch.setattr(us, "CLINIC_SESSION_MAX_HOURS", 2)
    token = _token(S_A)
    _present(db_session, token)
    _age_row(db_session, S_A, idle=timedelta(minutes=16))
    assert _refused(db_session, token)["message"] == "You were signed out after 15 minutes without activity. " \
                                                     "Please sign in again."
    assert _refused(db_session, _token(S_B, minutes_ago=121))["message"] == ("You were signed out after 2 hours. "
                                                                             "Please sign in again.")


def test_last_seen_is_kept_fresh_enough_for_the_idle_limit():
    assert us.SEEN_EVERY <= timedelta(minutes=1)


def test_the_limit_refusals_are_not_counted_as_probes(db_session, staff, hs256):
    from types import SimpleNamespace
    request = SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": WINDOWS_CHROME},
                              client=SimpleNamespace(host="203.0.113.7"))
    with pytest.raises(HTTPException):
        auth.get_current_user(request, authorization=f"Bearer {_token(S_A, minutes_ago=13 * 60)}",
                              x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert request.state.signed_in_elsewhere is True


# --- 3. plain words ------------------------------------------------------------------------------


def test_the_messages_are_plain_words():
    assert us.idle_message() == "You were signed out after 60 minutes without activity. Please sign in again."
    assert us.time_limit_message() == "You were signed out after 12 hours. Please sign in again."
    for message in (us.idle_message(), us.time_limit_message(), us.SIGNED_OUT_MESSAGE):
        lowered = message.lower()
        assert not any(word in lowered for word in ("token", "jwt", "session_id", "amr", "iat", "row", "401"))


def test_the_idle_answer_reaches_the_app_as_json(client, db_session, staff, hs256):
    token = _token(S_A)
    assert client.get("/me", headers=_headers(token)).status_code == 200
    _age_row(db_session, S_A, idle=timedelta(minutes=61))
    resp = client.get("/me", headers=_headers(token))
    assert resp.status_code == 401
    assert resp.json() == {"detail": {"code": "idle", "message": us.idle_message()}}


# --- 4. the end-reason check ---------------------------------------------------------------------


def test_the_model_check_takes_every_end_reason():
    check = next(c for c in UserSession.__table__.constraints if c.name == "ck_user_sessions_end_reason")
    for reason in us.END_REASONS:
        assert f"'{reason}'" in str(check.sqltext)
    assert set(us.END_REASONS) == {"signed_in_elsewhere", "signed_out", "idle", "time_limit"}


