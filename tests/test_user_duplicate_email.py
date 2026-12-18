"""Adding a user whose email another account already uses.

POST /users with a taken email raised UniqueViolation at the flush, before the
route's IntegrityError handler, and answered 500 -- after Supabase already
held a new sign-in account for the person. The route now refuses up front,
case-insensitively, before Supabase is called, and the rare race that slips
past the check answers 409 and removes the account it provisioned.
"""
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.models import User
from app.routers import users as users_module

from ._auth_providers import dev_sign_in_supabase_accounts
from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")


def _live_supabase(monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")


def _fake_response(status_code, json_body=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = ""
    return resp


@pytest.mark.parametrize("email", ["staff@example.org", "  Staff@Example.ORG "])
def test_taken_email_is_refused_before_supabase_is_called(client, db_session, seeded, monkeypatch, email):
    # The neutral 422, the same answer as a malformed address, not a 409 that would name the address as another
    # account's.
    _live_supabase(monkeypatch)
    with patch.object(httpx, "post") as mock_post, \
         patch.object(httpx, "delete") as mock_delete:
        resp = client.post("/users", json={"username": "karen2", "email": email, "role": "staff"},
                           headers=OWNER)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == users_module.EMAIL_NOT_USABLE
    mock_post.assert_not_called()  # no sign-in account was ever created
    mock_delete.assert_not_called()
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "karen2").first() is None


def test_taken_mixed_case_stored_email_is_still_caught(client, db_session, seeded):
    """Older rows written before emails were normalized may hold mixed case; the
    unique index alone would miss them, the up-front check does not."""
    staff = db_session.query(User).filter(User.username == "staff").one()
    staff.email = "Karen.M@Example.org"
    db_session.commit()
    resp = client.post("/users", json={"username": "karen2", "email": "karen.m@example.org", "role": "staff"},
                       headers=OWNER)
    assert resp.status_code == 422  # the neutral answer
    assert resp.json()["detail"] == users_module.EMAIL_NOT_USABLE


def test_free_email_still_creates(client, seeded):
    resp = client.post("/users", json={"username": "karen2", "email": "karen2@example.org", "role": "staff"},
                       headers=OWNER)
    assert resp.status_code == 201, resp.text
    assert resp.json()["email"] == "karen2@example.org"


def test_race_past_the_check_is_a_409_and_removes_the_new_sign_in_account(
        client, db_session, seeded, monkeypatch):
    """The check can be raced by a second request; the insert then trips the
    unique index. That answers 409, not 500, and the Supabase account this
    request created is deleted again."""
    _live_supabase(monkeypatch)
    monkeypatch.setattr(users_module, "_email_in_use", lambda db, email: False)
    with patch.object(httpx, "post", return_value=_fake_response(200, {"id": "fresh-sub-1"})), \
         patch.object(httpx, "delete", return_value=_fake_response(200)) as mock_delete:
        resp = client.post("/users", json={"username": "karen2", "email": "staff@example.org", "role": "staff"},
                           headers=OWNER)
    assert resp.status_code == 409, resp.text
    mock_delete.assert_called_once()
    assert mock_delete.call_args[0][0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/fresh-sub-1"
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "karen2").first() is None


def test_race_never_deletes_a_sign_in_account_another_row_claims(client, db_session, seeded, monkeypatch):
    """If Supabase handed back an account that already belongs to someone
    (the "already exists" path), the refused insert must leave it alone."""
    _live_supabase(monkeypatch)
    staff = db_session.query(User).filter(User.username == "staff").one()
    staff.auth_subject = "fake-subject"
    db_session.commit()
    monkeypatch.setattr(users_module, "_email_in_use", lambda db, email: False)
    with patch.object(httpx, "post", return_value=_fake_response(200, {"id": "fake-subject"})), \
         patch.object(httpx, "delete") as mock_delete:
        resp = client.post("/users", json={"username": "karen2", "email": "staff@example.org", "role": "staff"},
                           headers=OWNER)
    assert resp.status_code == 409
    mock_delete.assert_not_called()
