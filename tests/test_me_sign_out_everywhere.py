"""A clinic person can sign their own account out on every device.

`POST /me/sign-out-everywhere`, no body, any signed-in clinic account:

1. The account's cut-off (`sessions_valid_from`) moves to now, so every token issued before it -- on any device,
   this one included -- answers 401 on its next request. The kept session of an earlier password change is cleared
   by the same write (models.py), so nothing is spared.
2. Every live `user_sessions` row of the account ends with `signed_out`, so a session whose token is inside the
   cut-off's 60-second leeway is refused all the same.
3. The audit trail records `user.signed_out_everywhere` (actor and subject: the account itself; not alerted).
4. Best effort, the sign-in service ends every session of the account (`scope=global`, the caller's own bearer).
   A failure there never fails the request.
5. The owner in oversight is refused, as on `POST /me/sign-out`. The cut-off write
   failing answers 503, so the app never reports a sign-out that did not happen.

Account recovery from the server (`python -m app.admin recover`) is tested in tests/test_admin_cli.py.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app import alerts, audit, auth
from app import user_sessions as us
from app.models import UsageEvent, User
from app.routers import sign_out as sign_out_router

from ._auth_providers import sign_in_service
from .test_one_session_per_device_kind import (  # noqa: F401  -- fixtures
    IPHONE,
    S_A,
    S_B,
    WINDOWS_CHROME,
    _refused,
    _rows,
    _token,
    hs256,
    staff,
    steward,
)

ROUTE = "/me/sign-out-everywhere"
EVENT = "user.signed_out_everywhere"


def _headers(token: str, ua: str = WINDOWS_CHROME) -> dict:
    return {"Authorization": f"Bearer {token}", "User-Agent": ua}


def _events(db, user_id: str) -> list[UsageEvent]:
    db.expire_all()
    return db.query(UsageEvent).filter(UsageEvent.event_type == EVENT, UsageEvent.user_id == user_id).all()


def test_the_route_is_mounted_once_as_a_post():
    from app.main import app
    found = [r for r in app.routes if getattr(r, "path", None) == ROUTE]
    assert len(found) == 1 and found[0].methods == {"POST"}


def test_every_session_of_the_account_is_refused_afterwards(client, db_session, staff, hs256):
    computer, phone = _token(S_A), _token(S_B)
    assert client.get("/me", headers=_headers(computer)).status_code == 200
    assert client.get("/me", headers=_headers(phone, IPHONE)).status_code == 200
    resp = client.post(ROUTE, headers=_headers(computer))
    assert resp.status_code == 204, resp.text
    assert client.get("/me", headers=_headers(computer)).status_code == 401
    assert client.get("/me", headers=_headers(phone, IPHONE)).status_code == 401
    rows = _rows(db_session, staff.id)
    assert len(rows) == 2 and all(r.ended_at is not None and r.end_reason == "signed_out" for r in rows)


def test_the_cut_off_moves_to_now(client, db_session, staff, hs256):
    before = datetime.now(timezone.utc)
    assert client.post(ROUTE, headers=_headers(_token(S_A))).status_code == 204
    db_session.expire_all()
    cutoff = db_session.get(User, staff.id).sessions_valid_from
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    assert cutoff >= before


def test_a_token_minted_inside_the_leeway_is_still_refused(client, db_session, staff, hs256):
    """The cut-off spares tokens issued in its last 60 seconds (clock skew); the ended rows close that gap."""
    fresh = _token(S_A, minutes_ago=0, issued_minutes_ago=0)
    assert client.get("/me", headers=_headers(fresh)).status_code == 200
    assert client.post(ROUTE, headers=_headers(fresh)).status_code == 204
    assert _refused(db_session, fresh)["code"] == "signed_out"


def test_a_refreshed_token_of_an_ended_session_is_refused(client, db_session, staff, hs256):
    token = _token(S_A, minutes_ago=20)
    client.get("/me", headers=_headers(token))
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    refreshed = _token(S_A, minutes_ago=20, issued_minutes_ago=0)
    assert client.get("/me", headers=_headers(refreshed)).status_code == 401


def test_a_new_sign_in_afterwards_works(client, db_session, staff, hs256):
    assert client.post(ROUTE, headers=_headers(_token(S_A))).status_code == 204
    # A sign-in after the cut-off: its password sign-in and its token are both newer than the cut-off and its leeway.
    db_session.expire_all()
    person = db_session.get(User, staff.id)
    person.sessions_valid_from = datetime.now(timezone.utc) - auth.REVOCATION_LEEWAY * 3
    db_session.commit()
    again = _token(S_B, minutes_ago=0, issued_minutes_ago=0)
    assert client.get("/me", headers=_headers(again)).status_code == 200


def test_another_account_is_not_touched(client, db_session, staff, steward, hs256):
    from .test_one_session_per_device_kind import OTHER_SUBJECT
    theirs = _token(S_B, subject=OTHER_SUBJECT)
    assert client.get("/me", headers=_headers(theirs)).status_code == 200
    assert client.post(ROUTE, headers=_headers(_token(S_A))).status_code == 204
    assert client.get("/me", headers=_headers(theirs)).status_code == 200
    assert all(r.ended_at is None for r in _rows(db_session, steward.id))


def test_it_is_audited_on_the_account_and_not_alerted(client, db_session, staff, hs256):
    assert client.post(ROUTE, headers=_headers(_token(S_A))).status_code == 204
    [event] = _events(db_session, staff.id)
    assert event.org_id == staff.org_id
    assert EVENT in audit.ADMIN_EVENT_TYPES
    assert EVENT in alerts.NOT_ALERTED and EVENT not in alerts.ALERTING_EVENT_TYPES


def test_the_sign_in_service_is_asked_to_end_every_session(client, db_session, staff, hs256, monkeypatch):
    calls = []
    monkeypatch.setattr(sign_out_router, "end_service_session",
                        lambda authorization, scope="local": calls.append((authorization, scope)))
    token = _token(S_A)
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    assert calls == [(f"Bearer {token}", "global")]


def test_the_service_call_takes_the_scope_and_never_fails(monkeypatch):
    sent = []

    class _Resp:
        status_code = 204

    sign_in_service(monkeypatch, "https://signin.example.test")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append(url) or _Resp())
    assert sign_out_router.end_service_session("Bearer x", scope="global") is True
    assert sign_out_router.end_service_session("Bearer x") is True
    assert sent == ["https://signin.example.test/auth/v1/logout?scope=global",
                    "https://signin.example.test/auth/v1/logout?scope=local"]

    def boom(*_a, **_k):
        raise OSError("down")

    monkeypatch.setattr(httpx, "post", boom)
    assert sign_out_router.end_service_session("Bearer x", scope="global") is False


def test_a_service_failure_still_signs_out(client, db_session, staff, hs256, monkeypatch):
    sign_in_service(monkeypatch, "https://signin.example.test")

    def boom(*_a, **_k):
        raise OSError("down")

    monkeypatch.setattr(httpx, "post", boom)
    token = _token(S_A)
    assert client.post(ROUTE, headers=_headers(token)).status_code == 204
    assert client.get("/me", headers=_headers(token)).status_code == 401


def test_a_failed_cut_off_write_is_not_reported_as_signed_out(client, db_session, staff, hs256, monkeypatch):
    token = _token(S_A)
    client.get("/me", headers=_headers(token))

    def refuse(*_a, **_k):
        raise SQLAlchemyError("down")

    monkeypatch.setattr(sign_out_router.audit, "record", refuse)
    resp = client.post(ROUTE, headers=_headers(token))
    assert resp.status_code == 503
    assert resp.json()["detail"] == sign_out_router.NOT_ENDED_EVERYWHERE
    assert client.get("/me", headers=_headers(token)).status_code == 200


def test_the_ended_rows_writer_ends_only_live_rows_of_that_account(client, db_session, staff, steward, hs256):
    from .test_one_session_per_device_kind import OTHER_SUBJECT
    client.get("/me", headers=_headers(_token(S_A)))
    client.get("/me", headers=_headers(_token(S_B, subject=OTHER_SUBJECT)))
    assert us.sign_out_everywhere(db_session, staff) is True
    assert all(r.end_reason == "signed_out" for r in _rows(db_session, staff.id))
    assert all(r.ended_at is None for r in _rows(db_session, steward.id))
