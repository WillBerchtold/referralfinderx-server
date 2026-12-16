"""Identity guards: leftover sign-in identities, the password-changed route, contact emails, the last
Master, and sign-in service errors.

* A new account never adopts a Supabase identity the sign-in service already holds. A leftover no row
  claims (an earlier delete that failed) is deleted, which ends its sessions, and the account is created afresh;
  one a row claims, or one that cannot be cleared, is refused and nothing is written.
* `POST /me/password-changed` needs a session that cleared the second factor (while it is enforced).
* `POST /users` answers a taken contact email with the same neutral 422 as a malformed one.
* No demotion, disable or delete leaves a clinic with no enabled Master, including when the other Master
  changed in a request that committed while this one was in flight (the re-read under the lock).
* A sign-in service failure reaches the Master as fixed words; its own text is never echoed or logged.

Fictional accounts and a stubbed sign-in service only; no call leaves the process.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
from sqlalchemy import update

from ._auth_providers import token_sign_in
from ._auth_providers import dev_sign_in_supabase_accounts
from app import auth_provider
from app import auth
from app.models import Organization, Role, User
from app.routers import password_changed
from app.routers import users as users_module

from .conftest import auth_headers
from .test_session_revocation_survives_refresh import ISSUER, SECRET, SUBJECT, supabase_token

OWNER = auth_headers("owner@example.org")
BASE = "https://your-project-ref.supabase.co"
LEFTOVER = "leftover-sub-0001"
FRESH = "fresh-sub-0002"


def _live_supabase(monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url=BASE, service_key="service-role-key")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.test")


def _resp(status_code, body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    if isinstance(body, Exception):
        resp.json.side_effect = body
    else:
        resp.json.return_value = body if body is not None else {}
    resp.text = text
    return resp


class _FakeService:
    """The admin API: the first create (or invite) says the address already exists; the lookup finds the
    leftover; the delete answers `delete_status`; the second create (or invite) succeeds."""

    def __init__(self, delete_status=200):
        self.creates = 0
        self.deleted: list[str] = []
        self.delete_status = delete_status

    def post(self, url, **kwargs):
        if url.endswith("/auth/v1/admin/users") or url.endswith("/auth/v1/invite"):
            self.creates += 1
            if self.creates == 1:
                return _resp(422, {"msg": "A user with this email address has already been registered"})
            return _resp(200, {"id": FRESH})
        if url.endswith("/auth/v1/admin/generate_link"):
            if (kwargs.get("json") or {}).get("redirect_to"):
                return _resp(200, {"hashed_token": "one-time-hash"})
            return _resp(200, {"id": LEFTOVER})
        raise AssertionError(f"unexpected POST {url}")

    def put(self, url, **kwargs):
        return _resp(200, {"id": url.rsplit("/", 1)[-1]})

    def delete(self, url, **kwargs):
        self.deleted.append(url.rsplit("/", 1)[-1])
        return _resp(self.delete_status)


def _patched(service):
    return patch.multiple(httpx, post=service.post, put=service.put, delete=service.delete)


# --- no silent adoption of a leftover identity --------------------------------------------------------------

@pytest.mark.parametrize("provisioning", ["link", "password"])
def test_a_leftover_identity_is_deleted_and_the_account_made_afresh(client, db_session, seeded, monkeypatch,
                                                                    provisioning):
    """The new row is never bound to the leftover (its refresh token would then sign in to this account)."""
    _live_supabase(monkeypatch)
    service = _FakeService()
    with _patched(service):
        resp = client.post("/users", json={"username": "alice", "role": "staff", "provisioning": provisioning},
                           headers=OWNER)
    assert resp.status_code == 201, resp.text
    assert service.deleted == [LEFTOVER]
    db_session.expire_all()
    row = db_session.query(User).filter(User.username == "alice").one()
    assert row.auth_subject == FRESH != LEFTOVER


def test_the_invite_path_never_adopts_either(client, db_session, seeded, monkeypatch):
    _live_supabase(monkeypatch)
    monkeypatch.setattr(users_module, "SUPABASE_EMAIL_PROVISIONING", True)
    service = _FakeService()
    with _patched(service):
        resp = client.post("/users", json={"username": "alice", "email": "alice@example.org", "role": "staff",
                                           "provisioning": "email"}, headers=OWNER)
    assert resp.status_code == 201, resp.text
    assert service.deleted == [LEFTOVER]
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "alice").one().auth_subject == FRESH


def test_an_identity_another_row_claims_is_refused_and_never_deleted(client, db_session, seeded, monkeypatch):
    other = Organization(name="Other Clinic", slug="other-clinic")
    db_session.add(other)
    db_session.flush()
    db_session.add(User(org_id=other.id, username="someone", auth_subject=LEFTOVER, role=Role.staff))
    db_session.commit()
    _live_supabase(monkeypatch)
    service = _FakeService()
    with _patched(service):
        resp = client.post("/users", json={"username": "alice", "role": "staff", "provisioning": "link"},
                           headers=OWNER)
    assert resp.status_code == 403 and resp.json() == {"detail": "identity_conflict"}
    assert service.deleted == []
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "alice").first() is None


def test_a_leftover_that_cannot_be_deleted_is_refused_not_adopted(client, db_session, seeded, monkeypatch):
    _live_supabase(monkeypatch)
    service = _FakeService(delete_status=500)
    with _patched(service):
        resp = client.post("/users", json={"username": "alice", "role": "staff", "provisioning": "link"},
                           headers=OWNER)
    assert resp.status_code == 502, resp.text
    assert service.creates == 1  # never created over the leftover
    db_session.expire_all()
    assert db_session.query(User).filter(User.username == "alice").first() is None


def test_a_failed_delete_on_user_delete_is_logged_as_an_error(client, db_session, seeded, monkeypatch, caplog):
    staff = seeded["users"]["staff"]
    staff.auth_subject = LEFTOVER
    db_session.commit()
    _live_supabase(monkeypatch)
    caplog.set_level(logging.ERROR, logger="app.routers.users")
    with patch.object(httpx, "delete", return_value=_resp(503)):
        resp = client.delete(f"/users/{staff.id}", headers=OWNER)
    assert resp.status_code == 204, resp.text
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("left behind" in line and LEFTOVER in line for line in lines), lines


# --- the password-changed route needs the second factor -----------------------------------------------------

@pytest.fixture()
def hs256(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


@pytest.fixture()
def staff_signed_in(seeded, db_session):
    person = seeded["users"]["staff"]
    person.auth_subject = SUBJECT
    db_session.commit()
    return person


def test_a_password_only_session_cannot_sign_the_person_out(client, db_session, staff_signed_in, hs256,
                                                            monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    asked = []
    monkeypatch.setattr(password_changed, "prove_recent_change",
                        lambda *a, **k: asked.append(a) or password_changed.PROVEN)
    now = datetime.now(timezone.utc)
    token = supabase_token(signed_in_at=now - timedelta(minutes=5), issued_at=now - timedelta(minutes=1))
    resp = client.post("/me/password-changed", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403 and resp.json() == {"detail": "mfa_required"}
    assert asked == []
    db_session.expire_all()
    assert db_session.get(User, staff_signed_in.id).sessions_valid_from is None


def test_a_session_past_the_second_factor_still_records_the_change(client, db_session, staff_signed_in, hs256,
                                                                   monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    monkeypatch.setattr(password_changed, "prove_recent_change", lambda *a, **k: password_changed.PROVEN)
    now = datetime.now(timezone.utc)
    token = supabase_token(signed_in_at=now - timedelta(minutes=5), issued_at=now - timedelta(minutes=1),
                           totp_at=now - timedelta(minutes=5))
    resp = client.post("/me/password-changed", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 204, resp.text
    db_session.expire_all()
    assert db_session.get(User, staff_signed_in.id).sessions_valid_from is not None


# --- one neutral answer for an email that cannot be used ----------------------------------------------------

def test_a_taken_and_a_malformed_email_get_the_same_answer(client, tenant_pair):
    """Clinic B's sign-in address, clinic A's own contact email and a two-recipient value: one 422, one text."""
    answers = []
    for i, email in enumerate(["staff@second-tenant.example.org", "steward@example.org",
                               "x@example.org, y@example.org"]):
        resp = client.post("/users", json={"username": f"neutral{i}", "email": email, "role": "staff"},
                           headers=OWNER)
        answers.append((resp.status_code, resp.json()))
    assert answers[0] == (422, {"detail": users_module.EMAIL_NOT_USABLE}), answers
    assert len(set(map(repr, answers))) == 1, answers


def test_a_free_email_still_creates(client, seeded):
    resp = client.post("/users", json={"username": "free1", "email": "free1@example.org", "role": "staff"},
                       headers=OWNER)
    assert resp.status_code == 201, resp.text


# --- never the clinic's last enabled Master ----------------------------------------------------------------

@pytest.fixture()
def two_masters(db_session, seeded):
    second = User(org_id=seeded["org"].id, username="owner2", email="owner2@example.org",
                  auth_email="owner2@example.org", role=Role.owner)
    db_session.add(second)
    db_session.commit()
    return seeded["users"]["owner"], second


def _other_master_demoted_meanwhile(monkeypatch, actor_id):
    """Stand in for the other Master's request, committed while this one was in flight: the actor's own row
    is demoted in the database (not in this session's copy) just before the check that runs under the lock."""
    real = users_module._refuse_if_last_master

    def racing(db, target, *, lock):
        if lock:
            db.execute(update(User).where(User.id == actor_id).values(role=Role.staff))
        return real(db, target, lock=lock)

    monkeypatch.setattr(users_module, "_refuse_if_last_master", racing)


def test_demoting_the_other_master_is_refused_when_they_demoted_you_meanwhile(client, db_session, two_masters,
                                                                               monkeypatch):
    actor, other = two_masters
    _other_master_demoted_meanwhile(monkeypatch, actor.id)
    resp = client.patch(f"/users/{other.id}", json={"role": "staff"}, headers=OWNER)
    assert resp.status_code == 409 and resp.json() == {"detail": users_module.LAST_MASTER}
    db_session.rollback()
    assert db_session.get(User, other.id).role == Role.owner


def test_disabling_the_other_master_is_refused_the_same_way(client, db_session, two_masters, monkeypatch):
    actor, other = two_masters
    _other_master_demoted_meanwhile(monkeypatch, actor.id)
    resp = client.patch(f"/users/{other.id}", json={"disabled": True}, headers=OWNER)
    assert resp.status_code == 409
    db_session.rollback()
    assert db_session.get(User, other.id).disabled_at is None


def test_deleting_the_other_master_is_refused_the_same_way(client, db_session, two_masters, monkeypatch):
    actor, other = two_masters
    _other_master_demoted_meanwhile(monkeypatch, actor.id)
    resp = client.delete(f"/users/{other.id}", headers=OWNER)
    assert resp.status_code == 409
    db_session.rollback()
    assert db_session.get(User, other.id) is not None


def test_with_another_master_left_the_change_goes_through(client, db_session, two_masters):
    _actor, other = two_masters
    resp = client.patch(f"/users/{other.id}", json={"role": "staff"}, headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(User, other.id).role == Role.staff


def test_a_disabled_or_expired_master_does_not_count(db_session, two_masters):
    actor, other = two_masters
    other.disabled_at = datetime.now(timezone.utc)
    db_session.commit()
    with pytest.raises(Exception) as exc:
        users_module._refuse_if_last_master(db_session, actor, lock=False)
    assert getattr(exc.value, "status_code", None) == 409
    other.disabled_at = None
    other.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    with pytest.raises(Exception):
        users_module._refuse_if_last_master(db_session, actor, lock=False)


# --- no sign-in service text reaches the caller --------------------------------------------------------------

UPSTREAM_PAGE = "<html><body>502 upstream internal-proxy-7.example: connection reset</body></html>"


@pytest.mark.parametrize("body", [ValueError("not json"), ["a", "list"], {"msg": "internal: db shard 4 down"}])
def test_a_service_failure_answers_fixed_words_and_logs_no_body(client, db_session, seeded, monkeypatch, caplog,
                                                                body):
    _live_supabase(monkeypatch)
    caplog.set_level(logging.DEBUG)
    with patch.object(httpx, "post", return_value=_resp(500, body, text=UPSTREAM_PAGE)):
        resp = client.post("/users", json={"username": "bob", "role": "staff", "provisioning": "link"},
                           headers=OWNER)
    assert resp.status_code == 502, resp.text
    assert resp.json() == {"detail": users_module.SIGN_IN_SERVICE_FAILED}
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "upstream" not in logged and "shard" not in logged
    assert "status=500" in logged


NOT_OBJECTS = [["a", "list"], "a string", 7, None, ValueError("not json")]


def _ok(body):
    return _resp(200, body) if body is not None else _resp(200, ValueError("empty"))


@pytest.mark.parametrize("body", NOT_OBJECTS)
def test_a_success_body_that_is_not_an_object_finds_no_id(monkeypatch, body):
    # A 200 body that is not a JSON object has no id: each `.get` on it answers absent, never a generic 500.
    _live_supabase(monkeypatch)
    with patch.object(httpx, "post", return_value=_ok(body)):
        assert auth_provider.current().find_subject("someone@example.org") is None
        assert auth_provider.current().invite_account("someone@example.org") is None
        with pytest.raises(users_module.HTTPException) as exc:
            auth_provider.current().setup_link("someone@example.org", users_module.FRONTEND_URL)
    assert exc.value.status_code == 502
    with patch.object(httpx, "get", return_value=_ok(body)), \
            pytest.raises(users_module.HTTPException) as exc:
        auth_provider.current().reset_factors(LEFTOVER)
    assert exc.value.status_code == 502


@pytest.mark.parametrize("body", [{"user": "not-an-object"}, {"properties": ["x"]}, {"factors": [None, "x"]}])
def test_nested_fields_that_are_not_objects_count_as_absent(monkeypatch, body):
    _live_supabase(monkeypatch)
    with patch.object(httpx, "post", return_value=_resp(200, body)):
        assert auth_provider.current().find_subject("someone@example.org") is None
    with patch.object(httpx, "get", return_value=_resp(200, body)), \
            patch.object(httpx, "delete") as deleted:
        assert auth_provider.current().reset_factors(LEFTOVER) == 0
    deleted.assert_not_called()


def test_a_list_from_generate_link_answers_502_not_500(client, seeded, monkeypatch):
    # POST /users in link mode, where the setup link's 200 body is a list.
    _live_supabase(monkeypatch)
    answers = iter([_resp(200, {"id": FRESH}), _resp(200, ["a", "list"])])
    with patch.object(httpx, "post", side_effect=lambda *a, **k: next(answers)), \
            patch.object(httpx, "delete", return_value=_resp(204)):
        resp = client.post("/users", json={"username": "bob", "role": "staff", "provisioning": "link"},
                           headers=OWNER)
    assert resp.status_code == 502, resp.text
    assert "Something went wrong" not in resp.text


def test_an_unreachable_service_names_no_exception_text(client, seeded, monkeypatch):
    import httpx

    _live_supabase(monkeypatch)
    with patch.object(httpx, "post", side_effect=httpx.ConnectError("dns: internal-host.local")):
        resp = client.post("/users", json={"username": "bob", "role": "staff", "provisioning": "link"},
                           headers=OWNER)
    assert resp.status_code == 502
    assert "internal-host" not in resp.text
