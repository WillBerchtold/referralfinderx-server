"""One computer and one phone per person.

- the device kind is read from the browser's user agent by the API (phone or computer; tablets are computers);
- a session is recorded (`user_sessions`) on its first full sign-in request: aal2, or an account not asked for a
  second factor; a password alone never records one, so it can never sign anyone out;
- a new session ends every older live session of the same kind for that person; "older" is the token's own
  sign-in time, which a refresh cannot move;
- an ended session's next request, refreshed or not, is refused 401 {code: signed_in_elsewhere, device: <kind>};
- each person has their own limit (two staff on one PC never touch each other);
- not limited: demo invites, an organization with the switch off; a clinic token without a session id is refused;
- only a network prefix and a short browser label are stored, never the address or the whole user agent;
- on the next recording, ended rows older than 400 days and live rows nobody used for 30 days are deleted.

Fictional tokens and accounts only; no call leaves the process.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine

from ._auth_providers import token_sign_in
from app import auth
from app import user_sessions as us
from app.models import Organization, User, UserSession

from .test_session_revocation_survives_refresh import ISSUER, SECRET, SUBJECT, supabase_token
from ._schema_template import create_schema

WINDOWS_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0.0.0 Safari/537.36")
MAC_SAFARI = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
              "Version/18.0 Safari/605.1.15")
IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
          "Version/18.0 Mobile/15E148 Safari/604.1")
ANDROID_PHONE = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
                 "Chrome/130.0.0.0 Mobile Safari/537.36")
ANDROID_TABLET = ("Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0.0.0 Safari/537.36")
IPAD = ("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/17.0 Mobile/15E148 Safari/604.1")

S_A = "aaaaaaaa-0000-0000-0000-00000000000a"
S_B = "bbbbbbbb-0000-0000-0000-00000000000b"
S_C = "cccccccc-0000-0000-0000-00000000000c"
OTHER_SUBJECT = "auth-subject-steward"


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


@pytest.fixture()
def steward(seeded, db_session):
    person = seeded["users"]["steward"]
    person.auth_subject = OTHER_SUBJECT
    person.auth_email = "steward@example.org"
    db_session.commit()
    return person


def _token(session_id: str, *, minutes_ago: int = 10, subject: str = SUBJECT, mfa: bool = True,
           issued_minutes_ago: int = 1) -> str:
    now = datetime.now(timezone.utc)
    signed_in = now - timedelta(minutes=minutes_ago)
    return supabase_token(signed_in_at=signed_in, issued_at=now - timedelta(minutes=issued_minutes_ago),
                          totp_at=signed_in if mfa else None, session_id=session_id, subject=subject)


def _request(ua: str = WINDOWS_CHROME, addr: str = "203.0.113.7"):
    return SimpleNamespace(state=SimpleNamespace(), headers={"user-agent": ua},
                           client=SimpleNamespace(host=addr))


def _present(db, token: str, ua: str = WINDOWS_CHROME, addr: str = "203.0.113.7") -> User:
    return auth.get_current_user(_request(ua, addr), authorization=f"Bearer {token}",
                                 x_dev_user_email=None, x_dev_aal=None, db=db)


def _refused(db, token: str, ua: str = WINDOWS_CHROME) -> dict:
    with pytest.raises(HTTPException) as exc:
        _present(db, token, ua)
    assert exc.value.status_code == 401
    return exc.value.detail


def _rows(db, user_id: str) -> list[UserSession]:
    db.expire_all()
    return db.query(UserSession).filter(UserSession.user_id == user_id).all()


# --- the device kind ---------------------------------------------------------------------------


@pytest.mark.parametrize("ua,kind", [
    (IPHONE, "phone"), (ANDROID_PHONE, "phone"), (WINDOWS_CHROME, "computer"), (MAC_SAFARI, "computer"),
    (IPAD, "computer"), (ANDROID_TABLET, "computer"), ("", "computer"), (None, "computer"),
])
def test_the_device_kind_comes_from_the_user_agent(ua, kind):
    assert us.device_kind(ua) == kind


def test_the_browser_label_is_short_and_plain():
    assert us.browser_label(WINDOWS_CHROME) == "Chrome on Windows"
    assert us.browser_label(IPHONE) == "Safari on iPhone"
    assert us.browser_label(ANDROID_PHONE) == "Chrome on Android"
    assert us.browser_label("") == "Unknown browser"


@pytest.mark.parametrize("addr,prefix", [
    ("203.0.113.7", "203.0.0.0/16"), ("2001:db8:abcd:1::5", "2001:db8::/32"), ("", ""), ("not-an-ip", ""),
])
def test_only_a_network_prefix_is_kept(addr, prefix):
    assert us.network_prefix(addr) == prefix


# --- recording -----------------------------------------------------------------------------------


def test_a_full_sign_in_records_one_session(db_session, staff, hs256):
    assert _present(db_session, _token(S_A)).id == staff.id
    _present(db_session, _token(S_A))  # the same session again: still one row
    rows = _rows(db_session, staff.id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.session_id, row.device_kind, row.ended_at) == (S_A, "computer", None)
    assert row.network == "203.0.0.0/16"
    assert row.browser == "Chrome on Windows"
    assert "203.0.113.7" not in repr(row.__dict__) and "Mozilla" not in repr(row.__dict__)


def test_a_password_alone_records_nothing_and_ends_nothing(db_session, staff, hs256, monkeypatch):
    monkeypatch.setattr(auth, "MFA_ENFORCED", True)
    _present(db_session, _token(S_A, minutes_ago=30))
    _present(db_session, _token(S_B, minutes_ago=1, mfa=False))  # aal1 only: someone with the password alone
    rows = _rows(db_session, staff.id)
    assert [r.session_id for r in rows] == [S_A]
    assert rows[0].ended_at is None
    _present(db_session, _token(S_A, minutes_ago=30))


# --- the rule ------------------------------------------------------------------------------------


def test_a_second_computer_signs_out_the_first(db_session, staff, hs256):
    first, second = _token(S_A, minutes_ago=30), _token(S_B, minutes_ago=1)
    _present(db_session, first)
    _present(db_session, second, MAC_SAFARI)
    assert _refused(db_session, first) == {"code": "signed_in_elsewhere", "device": "computer"}
    assert _present(db_session, second, MAC_SAFARI).id == staff.id
    ended = {r.session_id: r for r in _rows(db_session, staff.id)}[S_A]
    assert ended.end_reason == "signed_in_elsewhere" and ended.ended_at is not None


def test_a_refreshed_token_of_the_ended_session_is_still_refused(db_session, staff, hs256):
    _present(db_session, _token(S_A, minutes_ago=30))
    _present(db_session, _token(S_B, minutes_ago=1))
    assert _refused(db_session, _token(S_A, minutes_ago=30, issued_minutes_ago=0))["code"] == "signed_in_elsewhere"


def test_a_phone_and_a_computer_stay_signed_in_together(db_session, staff, hs256):
    computer, phone = _token(S_A, minutes_ago=30), _token(S_B, minutes_ago=1)
    _present(db_session, computer)
    _present(db_session, phone, IPHONE)
    _present(db_session, computer)
    _present(db_session, phone, IPHONE)
    assert all(r.ended_at is None for r in _rows(db_session, staff.id))


def test_a_second_phone_signs_out_the_first_phone_only(db_session, staff, hs256):
    computer, phone1, phone2 = _token(S_A, minutes_ago=40), _token(S_B, minutes_ago=20), _token(S_C, minutes_ago=1)
    _present(db_session, computer)
    _present(db_session, phone1, IPHONE)
    _present(db_session, phone2, ANDROID_PHONE)
    assert _refused(db_session, phone1, IPHONE) == {"code": "signed_in_elsewhere", "device": "phone"}
    _present(db_session, computer)
    _present(db_session, phone2, ANDROID_PHONE)


def test_a_tablet_counts_as_a_computer(db_session, staff, hs256):
    _present(db_session, _token(S_A, minutes_ago=30))
    _present(db_session, _token(S_B, minutes_ago=1), IPAD)
    assert _refused(db_session, _token(S_A, minutes_ago=30))["device"] == "computer"


def test_an_older_sign_in_seen_late_is_the_one_signed_out(db_session, staff, hs256):
    newer, older = _token(S_B, minutes_ago=1), _token(S_A, minutes_ago=90)
    _present(db_session, newer)
    assert _refused(db_session, older)["code"] == "signed_in_elsewhere"
    assert _present(db_session, newer).id == staff.id


def test_two_people_on_one_shared_computer_never_touch_each_other(db_session, staff, steward, hs256):
    mine, theirs = _token(S_A, minutes_ago=30), _token(S_B, minutes_ago=1, subject=OTHER_SUBJECT)
    _present(db_session, mine)
    _present(db_session, theirs)
    assert _present(db_session, mine).id == staff.id
    assert _present(db_session, theirs).id == steward.id


def test_the_organization_switch_off_ends_nothing(db_session, staff, hs256):
    org = db_session.get(Organization, staff.org_id)
    org.session_limit = False
    db_session.commit()
    first = _token(S_A, minutes_ago=30)
    _present(db_session, first)
    _present(db_session, _token(S_B, minutes_ago=1))
    assert _present(db_session, first).id == staff.id
    assert len(_rows(db_session, staff.id)) == 2


def test_a_new_organization_has_the_limit_on():
    assert Organization.__table__.c.session_limit.server_default.arg in ("true", "1")


def test_demo_accounts_are_not_limited(db_session, staff, hs256):
    staff.expires_at = datetime.now(timezone.utc) + timedelta(days=2)
    db_session.commit()
    first = _token(S_A, minutes_ago=30)
    _present(db_session, first)
    _present(db_session, _token(S_B, minutes_ago=1))
    assert _present(db_session, first).id == staff.id
    assert _rows(db_session, staff.id) == []


def test_a_token_without_a_session_id_is_refused_and_not_recorded(db_session, staff, hs256):
    # A clinic token without `session_id` could not be signed out or timed out for idle, so it is refused
    # with a 401 and never recorded.
    import jwt
    now = datetime.now(timezone.utc)
    claims = {
        "sub": SUBJECT, "email": "staff@example.org", "aud": "authenticated", "iss": ISSUER,
        "iat": int(now.timestamp()), "exp": int((now + timedelta(hours=1)).timestamp()), "aal": "aal2",
        "amr": [{"method": "password", "timestamp": int(now.timestamp())}], "role": "authenticated",
    }
    _refused(db_session, jwt.encode(claims, SECRET, algorithm="HS256"))
    assert _rows(db_session, staff.id) == []


def test_old_rows_are_deleted_on_the_next_recording(db_session, staff, hs256):
    # Ended rows are kept 400 days, not 30, so an ended session never counts as new again; a live row
    # nobody used for 30 days is deleted.
    now = datetime.now(timezone.utc)
    for sid, ended, at in ((S_C, True, now - timedelta(days=401)), (S_B, False, now - timedelta(days=31)),
                           ("dddddddd-kept", True, now - timedelta(days=60))):
        db_session.add(UserSession(session_id=sid, user_id=staff.id, org_id=staff.org_id, device_kind="phone",
                                   signed_in_at=at, first_seen_at=at, last_seen_at=at, ended_at=at if ended else None,
                                   end_reason="signed_in_elsewhere" if ended else None, network="", browser=""))
    db_session.commit()
    _present(db_session, _token(S_A))
    assert sorted(r.session_id for r in _rows(db_session, staff.id)) == [S_A, "dddddddd-kept"]


def test_the_sign_in_that_finished_last_is_the_newer_one(db_session, staff, hs256):
    # The laptop typed its password first (40 min ago) but entered its code last (1 min ago); the
    # desktop finished signing in 20 min ago. The laptop is the newer sign-in.
    now = datetime.now(timezone.utc)
    desktop = _token(S_A, minutes_ago=20)
    laptop = supabase_token(signed_in_at=now - timedelta(minutes=40), issued_at=now - timedelta(minutes=1),
                            totp_at=now - timedelta(minutes=1), session_id=S_B)
    _present(db_session, desktop)
    assert _present(db_session, laptop).id == staff.id
    assert _refused(db_session, desktop)["code"] == "signed_in_elsewhere"


def test_a_refused_ended_session_is_not_counted_as_a_probe(db_session, staff, hs256):
    first = _token(S_A, minutes_ago=30)
    _present(db_session, first)
    _present(db_session, _token(S_B, minutes_ago=1))
    request = _request()
    with pytest.raises(HTTPException):
        auth.get_current_user(request, authorization=f"Bearer {first}", x_dev_user_email=None, x_dev_aal=None,
                              db=db_session)
    assert request.state.signed_in_elsewhere is True


def test_last_seen_is_written_at_most_once_a_minute(db_session, staff, hs256):
    # Once a minute, so the server's 60-minute idle limit can be read.
    _present(db_session, _token(S_A))
    row = _rows(db_session, staff.id)[0]
    first = row.last_seen_at
    _present(db_session, _token(S_A))
    assert _rows(db_session, staff.id)[0].last_seen_at == first
    assert us.SEEN_EVERY == timedelta(minutes=1)


def test_the_route_answers_the_reason_as_json(client, db_session, staff, hs256):
    first = _token(S_A, minutes_ago=30)
    assert client.get("/me", headers={"Authorization": f"Bearer {first}", "User-Agent": WINDOWS_CHROME}).status_code == 200
    second = _token(S_B, minutes_ago=1)
    assert client.get("/me", headers={"Authorization": f"Bearer {second}", "User-Agent": MAC_SAFARI}).status_code == 200
    resp = client.get("/me", headers={"Authorization": f"Bearer {first}", "User-Agent": WINDOWS_CHROME})
    assert resp.status_code == 401
    assert resp.json() == {"detail": {"code": "signed_in_elsewhere", "device": "computer"}}


# --- the switch script ------------------------------------------------------------------------


def test_the_switch_script_dry_runs_switches_and_reruns_quietly(tmp_path):
    import session_limit
    engine = create_engine(f"sqlite:///{tmp_path / 'sw.db'}")
    create_schema(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO organizations (id, name, slug) VALUES ('o1', 'Clinic One', 'clinic-one')")
    engine.dispose()
    url = f"sqlite:///{tmp_path / 'sw.db'}"
    said = []
    assert session_limit.run(["--org", "clinic-one", "--off", "--db-url", url], out=said.append) == 0
    assert "Dry run" in said[-1]
    assert session_limit.run(["--org", "clinic-one", "--off", "--db-url", url, "--execute"], out=said.append) == 0
    assert said[-1].startswith("Switched the session limit off for Clinic One")
    assert session_limit.run(["--org", "clinic-one", "--off", "--db-url", url, "--execute"], out=said.append) == 0
    assert "Nothing to do" in said[-1]
    assert session_limit.run(["--org", "nope", "--on", "--db-url", url], out=said.append) == 1


def test_the_probe_counter_skips_a_signed_in_elsewhere_refusal():
    from app import main
    response = SimpleNamespace(status_code=401)
    marked = SimpleNamespace(state=SimpleNamespace(signed_in_elsewhere=True))
    plain = SimpleNamespace(state=SimpleNamespace())
    assert main._counts_as_auth_failure(marked, response) is False
    assert main._counts_as_auth_failure(plain, response) is True
