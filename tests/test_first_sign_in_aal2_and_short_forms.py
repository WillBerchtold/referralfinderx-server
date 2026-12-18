"""The first sign-in stamp on a full sign-in only, and two specialty short forms.

- `users.first_signed_in_at` is stamped only on a full sign-in (aal2, or an account not asked for a second
  factor), never on the aal1 `GET /me` an invite link makes; both clinic sign-in paths.
- "cardio" -> Cardiology and "BH" -> Behavioral Health through the vocabulary (two entries in
  app/vocabulary_decisions.json; the reviewed base list stays as it is).

Fictional data only: `.example` hosts, 555 numbers, invented names.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

from app import auth, vocabulary
from app.models import User

from ._auth_providers import token_sign_in
from .conftest import auth_headers

APP_DIR = Path(__file__).resolve().parent.parent / "app"
ALIAS_BASE = APP_DIR / "vocabulary_sources" / "specialty_aliases.base.json"
DECISIONS = APP_DIR / "vocabulary_decisions.json"
GENERATED = APP_DIR / "specialty_aliases.json"


# ---------------------------------------------------------------------------
# The first sign-in stamp only on a full sign-in.
# ---------------------------------------------------------------------------


@pytest.fixture()
def enforced(monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)


def _stamp(db_session, user_id):
    db_session.expire_all()
    return db_session.get(User, user_id).first_signed_in_at


def test_the_aal1_me_an_invite_link_makes_does_not_stamp_and_aal2_does(client, seeded, db_session, enforced):
    """Dev-header path: with the second factor required, GET /me at aal1 answers 200 and stamps nothing;
    the same account at aal2 is stamped."""
    owner = seeded["users"]["owner"]
    assert client.get("/me", headers={**auth_headers(owner.email), "X-Dev-AAL": "aal1"}).status_code == 200
    assert _stamp(db_session, owner.id) is None
    assert client.get("/me", headers={**auth_headers(owner.email), "X-Dev-AAL": "aal2"}).status_code == 200
    assert _stamp(db_session, owner.id) is not None


def _token(user, aal, secret, issuer):
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": f"auth-subject-{user.username}", "email": user.email, "aud": "authenticated",
                       "iss": issuer, "iat": now, "exp": now + timedelta(hours=1), "aal": aal,
                       "session_id": f"hr2-session-{aal}",
                       "amr": [{"method": "password", "timestamp": int(now.timestamp())}]}, secret,
                      algorithm="HS256")


def test_the_token_path_stamps_at_aal2_only(db_session, seeded, monkeypatch, enforced):
    """Verified-token path: a token at aal1 signs the account in for /me but does not stamp; aal2 does."""
    secret, issuer = "test-signing-secret-not-used-anywhere-real", "https://your-project-ref.supabase.co/auth/v1"
    token_sign_in(monkeypatch, secret=secret, issuer=issuer)
    user = seeded["users"]["steward"]
    user.auth_subject = "auth-subject-steward"
    db_session.commit()
    for aal, stamped in (("aal1", False), ("aal2", True)):
        got = auth.get_current_user(SimpleNamespace(state=SimpleNamespace()),
                                    authorization=f"Bearer {_token(user, aal, secret, issuer)}",
                                    x_dev_user_email=None, x_dev_aal=None, db=db_session)
        assert got.id == user.id
        assert (_stamp(db_session, user.id) is not None) is stamped, aal


def test_without_enforcement_a_password_sign_in_is_a_full_sign_in(client, seeded, db_session):
    """An account that is not asked for a second factor (enforcement off) is stamped at aal1, so the tour
    can still be marked for it."""
    assert auth.MFA_ENFORCED is False
    staff = seeded["users"]["staff"]
    assert client.get("/me", headers={**auth_headers(staff.email), "X-Dev-AAL": "aal1"}).status_code == 200
    assert _stamp(db_session, staff.id) is not None


# ---------------------------------------------------------------------------
# Specialty short forms through the vocabulary.
# ---------------------------------------------------------------------------


def test_the_vocabulary_knows_cardio_and_bh():
    """"cardio" is Cardiology and "BH" is Behavioral Health, whatever the case."""
    for typed, canonical in (("cardio", "Cardiology"), ("Cardio", "Cardiology"), ("BH", "Behavioral Health"),
                             ("bh", "Behavioral Health")):
        assert [c for _k, c in vocabulary.lookup("specialty", typed)] == [canonical], typed


def test_the_new_spellings_are_vocabulary_decisions_and_the_base_list_is_untouched():
    """The two spellings are entries in app/vocabulary_decisions.json (the generated alias file carries them);
    the reviewed base list is unchanged."""
    decisions = {r["id"]: r for r in json.loads(DECISIONS.read_text(encoding="utf-8"))}
    for rid, spelling, target in (("spelling-cardio", "Cardio", "Cardiology"), ("spelling-bh", "BH", "Behavioral Health")):
        assert decisions[rid]["decided_by"] == "maintainers"
        assert decisions[rid]["apply"] == {"action": "add_spelling", "spelling": spelling, "target": target,
                                           "alias_kind": decisions[rid]["apply"]["alias_kind"]}
    generated = {e["name"]: e for e in json.loads(GENERATED.read_text(encoding="utf-8"))["entries"]}
    assert generated["Cardio"]["stands_for"] == ["Cardiology"]
    assert generated["BH"]["stands_for"] == ["Behavioral Health"]
    assert generated["BH"]["decided"] == "2026-10-18"
    base = {e["name"] for e in json.loads(ALIAS_BASE.read_text(encoding="utf-8"))["entries"]}
    assert not {"Cardio", "BH"} & base
