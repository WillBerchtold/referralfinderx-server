"""users.first_signed_in_at is stamped once, on the two clinic sign-in paths only, by one
`UPDATE users SET first_signed_in_at = ... WHERE ... first_signed_in_at IS NULL`.

Fixtures are fictional, on `.example`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest

from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from ._auth_providers import token_sign_in
from app import auth
from app.models import User

from .conftest import auth_headers


# ---------------------------------------------------------------------------
# users.first_signed_in_at: stamped once, on the two clinic sign-in paths only.
# ---------------------------------------------------------------------------


def _statements(engine):
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen, lambda: event.remove(engine, "before_cursor_execute", record)


def test_a_clinic_sign_in_stamps_the_first_time_once_and_by_one_guarded_update(
        client, seeded, db_session):
    """The dev-header sign-in sets users.first_signed_in_at on the first request, never moves it on a
    second, touches only the signing-in user, and does it with UPDATE ... first_signed_in_at IS NULL."""
    owner, staff = seeded["users"]["owner"], seeded["users"]["staff"]
    assert owner.first_signed_in_at is None
    seen, stop = _statements(db_session.get_bind())
    try:
        assert client.get("/me", headers=auth_headers(owner.email)).status_code == 200
        db_session.expire_all()
        first = db_session.get(User, owner.id).first_signed_in_at
        assert first is not None
        assert client.get("/me", headers=auth_headers(owner.email)).status_code == 200
    finally:
        stop()
    db_session.expire_all()
    assert db_session.get(User, owner.id).first_signed_in_at == first
    assert db_session.get(User, staff.id).first_signed_in_at is None
    stamps = [s for s in seen if s.lstrip().upper().startswith("UPDATE") and "first_signed_in_at" in s]
    assert stamps and all("first_signed_in_at IS NULL" in s for s in stamps)


def test_the_real_token_sign_in_stamps_too(db_session, seeded, monkeypatch):
    """The second clinic path (a verified bearer token, app/auth.py's token branch) stamps the same way."""
    secret, issuer = "test-signing-secret-not-used-anywhere-real", "https://your-project-ref.supabase.co/auth/v1"
    token_sign_in(monkeypatch, secret=secret, issuer=issuer)
    user = seeded["users"]["steward"]
    user.auth_subject = "auth-subject-steward"
    db_session.commit()
    now = datetime.now(timezone.utc)
    token = jwt.encode({"sub": "auth-subject-steward", "email": user.email, "aud": "authenticated", "iss": issuer,
                        "iat": now, "exp": now + timedelta(hours=1), "session_id": "s1-1e-session",
                        "amr": [{"method": "password", "timestamp": int(now.timestamp())}]},
                       secret, algorithm="HS256")
    assert user.first_signed_in_at is None
    got = auth.get_current_user(SimpleNamespace(state=SimpleNamespace()), authorization=f"Bearer {token}",
                                x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert got.id == user.id
    db_session.expire_all()
    assert db_session.get(User, user.id).first_signed_in_at is not None


def test_a_stamp_error_leaves_the_sign_in_working(client, seeded, db_session):
    """When the stamp's own statement fails, the request still succeeds and the stamp stays empty."""
    user = seeded["users"]["lite"]
    engine = db_session.get_bind()

    def fail_stamp(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE") and "first_signed_in_at" in statement:
            raise OperationalError(statement, parameters, Exception("the stamp could not be written"))

    event.listen(engine, "before_cursor_execute", fail_stamp)
    try:
        resp = client.get("/me", headers=auth_headers(user.email))
    finally:
        event.remove(engine, "before_cursor_execute", fail_stamp)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(User, user.id).first_signed_in_at is None
