"""The per-person request budget.

The limiter used to count every request by address alone, so a clinic of a
hundred staff behind one office address shared one person's 120 a minute. It
now counts a signed-in person by their verified account, keeps an outer
ceiling per address that is charged BEFORE any token work, keeps the four
public forms on one shared per-address bucket whatever bearer they carry, and
caps the three heavy routes per office as well as per person.

Most tests here drive the `rate_limit` middleware function directly, with a
stub downstream that answers 200, so they test the limiter's decision alone:
no routes, no database. The few that need the real app say why.

Tokens are minted with a shared secret the test controls (the HS256 branch of
app/auth.py, as tests/test_auth_hardening.py does); the JWKS test patches the
signing-key fetch instead.
"""
import asyncio
import importlib.util
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app import alerts, auth, auth_provider
from app.auth_provider.supabase import SigningKeyCache
from app.db import get_db
from app.models import Organization, Role, User

from ._app_main import reloaded_app_main
from ._auth_providers import token_sign_in

SECRET = "clinic-ready-test-secret-not-used-anywhere-real"
ISSUER = "https://your-project-ref.supabase.co/auth/v1"
OFFICE = "203.0.113.9"


# --- fixtures and helpers ------------------------------------------------------

def _hs256(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


@pytest.fixture()
def sent(monkeypatch):
    """Every probe alert the middleware tries to write, without writing one."""
    calls = []
    monkeypatch.setattr(alerts, "alert_owners_out_of_band",
                        lambda *args: calls.append(args) or 1)
    return calls


def _reloaded(monkeypatch, **env):
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return reloaded_app_main()


@pytest.fixture()
def lim(monkeypatch, sent):
    """app.main reloaded with the limiter on, auth in shared-secret mode."""
    _hs256(monkeypatch)
    with _reloaded(monkeypatch) as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        getattr(module, "_verified_tokens", {}).clear()
        yield module
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.fixture()
def lim30(monkeypatch, sent):
    """As `lim`, with the address ceiling set to 30 through its env variable."""
    _hs256(monkeypatch)
    with _reloaded(monkeypatch, RATE_LIMIT_ADDRESS_CEILING="30") as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        getattr(module, "_verified_tokens", {}).clear()
        yield module
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.fixture()
def spy(monkeypatch):
    """Counts every call to the one token verifier, whoever makes it."""
    calls = []
    provider = auth_provider.current()
    real = provider.verify_token

    def _counting(token, *args, **kwargs):
        calls.append(kwargs)
        return real(token, *args, **kwargs)

    monkeypatch.setattr(provider, "verify_token", _counting)
    return calls


def token(sub="person-1", **overrides) -> str:
    claims = {
        "sub": sub,
        "email": f"{sub}@example.org",
        "aud": "authenticated",
        "iss": ISSUER,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        # As every Supabase user token carries (a clinic token without them is refused).
        "session_id": f"session-{sub}",
        "amr": [{"method": "password", "timestamp": int(datetime.now(timezone.utc).timestamp())}],
    }
    claims.update(overrides)
    return jwt.encode(claims, SECRET, algorithm="HS256")


def forged(sub="person-1") -> str:
    claims = {"sub": sub, "aud": "authenticated", "iss": ISSUER,
              "iat": datetime.now(timezone.utc),
              "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return jwt.encode(claims, "somebody-elses-secret-of-a-decent-length", algorithm="HS256")


def expired(sub="person-1") -> str:
    return token(sub, exp=datetime.now(timezone.utc) - timedelta(minutes=5),
                 iat=datetime.now(timezone.utc) - timedelta(hours=2))


def _request(path, bearer=None, method="GET", address=OFFICE):
    headers = []
    if bearer is not None:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    return Request({
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": headers, "client": (address, 50000), "server": ("testserver", 80),
    })


def hit(module, calls, downstream=200):
    """Run each (path, bearer[, method]) through the middleware in order and
    return the status codes. One event loop for the lot."""
    async def _ok(_request):
        return Response(status_code=downstream)

    async def _run():
        codes = []
        for call in calls:
            path, bearer, *rest = call
            req = _request(path, bearer, method=rest[0] if rest else "GET")
            codes.append((await module.rate_limit(req, _ok)).status_code)
        return codes

    return asyncio.run(_run())


# --- configuration ---------------------------------------------------------------

def test_the_ceiling_and_office_caps_default_to_the_approved_numbers(lim):
    """Set from a load test: the address ceiling is 5,500 a minute (3x the
    measured peak of ~1,800, rounded); the export's office cap is 2 (5 a
    minute overloaded the server); similar stays 30."""
    assert lim._RATE_LIMIT_ADDRESS_CEILING == 5500
    assert lim._HEAVY_ROUTE_OFFICE_CAPS == {"/offices/similar": 30, "/logs/export": 2, "/list-export": 2}
    assert lim._PUBLIC_ROUTES == {"/sign-in-address", "/auth/forgot-password"}


def test_the_ceiling_and_office_caps_are_set_from_the_environment(monkeypatch, sent):
    with _reloaded(monkeypatch, RATE_LIMIT_ADDRESS_CEILING="900",
                   RATE_LIMIT_OFFICE_CAP_SIMILAR="25",
                   RATE_LIMIT_OFFICE_CAP_LOGS_EXPORT="12") as module:
        assert module._RATE_LIMIT_ADDRESS_CEILING == 900
        assert module._HEAVY_ROUTE_OFFICE_CAPS == {"/offices/similar": 25, "/logs/export": 12, "/list-export": 2}
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


# --- bad bearers: 401 or 429, never 500 ---------------------------------------------

@pytest.fixture()
def app_client(monkeypatch, sent, db_session):
    """The real app with the limiter on and auth in shared-secret mode. Needed
    where the route's own 401 answer and its log line are the point."""
    from fastapi.testclient import TestClient

    _hs256(monkeypatch)
    with _reloaded(monkeypatch) as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        getattr(module, "_verified_tokens", {}).clear()

        def override_get_db():
            yield db_session

        module.app.dependency_overrides[get_db] = override_get_db
        with TestClient(module.app) as c:
            yield module, c
        module.app.dependency_overrides.clear()
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


def test_forged_and_expired_bearers_get_401_or_429_never_500(app_client):
    """The verifier raises HTTPException, and one raised inside this
    middleware would reach Starlette's server-error layer as a 500.
    Staff with an expired hour-old token are the ordinary case."""
    _, c = app_client
    codes = []
    for i in range(125):
        bad = forged(f"p{i}") if i % 2 else expired(f"p{i}")
        codes.append(c.get("/me", headers={"Authorization": f"Bearer {bad}"}).status_code)
    assert set(codes) <= {401, 429}, codes
    assert codes[0] == 401 and codes[1] == 401
    assert codes[-1] == 429


# --- the outer ceiling is charged before any token work --------------------------------

def test_a_spent_ceiling_refuses_without_calling_the_verifier(lim30, spy):
    calls = [("/offices", token(f"person-{i % 3}", jti=f"t{i}")) for i in range(30)]
    assert hit(lim30, calls) == [200] * 30
    assert len(spy) == 30  # 30 different token strings: each one checked once

    assert hit(lim30, [("/offices", token("person-0", jti="new"))]) == [429]
    assert len(spy) == 30  # refused before the token was looked at
    # A token the limiter already knows is refused by the spent ceiling too,
    # without a check.
    assert hit(lim30, [calls[0]]) == [429]
    assert len(spy) == 30


def test_the_ceiling_refuses_the_next_request_once_spent(lim30):
    """Each of 30 people is far under their own 120; the address ceiling is not."""
    calls = [("/offices", token(f"person-{i}")) for i in range(30)]
    assert hit(lim30, calls) == [200] * 30
    assert hit(lim30, [("/offices", token("person-30"))]) == [429]
    # The ceiling counts bearer-carrying requests only: a visitor with no
    # bearer still has the address's own 120.
    assert hit(lim30, [("/offices", None)]) == [200]


def test_a_flood_of_bad_bearers_spends_the_ceiling_too(lim30):
    """The ceiling is also the per-address attempt key: a bad bearer pays into
    it before it is checked, so a flood buys at most the ceiling in checks."""
    assert hit(lim30, [("/offices", forged(f"x{i}")) for i in range(30)]) == [200] * 30
    assert hit(lim30, [("/offices", token("a-real-person"))]) == [429]


# --- checking the token safely ------------------------------------------------------

def test_the_verifier_can_refuse_without_logging(monkeypatch, caplog):
    _hs256(monkeypatch)
    caplog.set_level(logging.WARNING, logger="app.auth")
    with pytest.raises(HTTPException) as exc:
        auth_provider.current().verify_token(forged(), log_refusal=False)
    assert exc.value.status_code == 401
    assert "Refused a token" not in caplog.text

    with pytest.raises(HTTPException):
        auth_provider.current().verify_token(forged())
    assert caplog.text.count("Refused a token") == 1


def test_a_refused_token_logs_once_from_the_route_not_from_the_limiter(app_client, spy, caplog):
    """The limiter's check is silent; the route checks again and logs as today,
    so one refusal is one log line."""
    _, c = app_client
    caplog.set_level(logging.WARNING, logger="app.auth")
    response = c.get("/me", headers={"Authorization": f"Bearer {forged()}"})
    assert response.status_code == 401
    assert len(spy) == 2  # once in the limiter, once in the route
    assert spy[0].get("log_refusal") is False
    assert caplog.text.count("Refused a token") == 1


def test_a_blocked_signing_key_fetch_does_not_stall_other_requests(lim, monkeypatch):
    """The JWKS cache holds its lock across a fetch of up to 10 s. Checked on
    the event loop, one cold cache would stall every request on the worker;
    checked in the thread pool, a second request still finishes."""
    import httpx

    started, release = threading.Event(), threading.Event()
    state = {"fetch_returned": False}

    def _blocking_fetch():
        started.set()
        release.wait(5)
        state["fetch_returned"] = True
        return {"keys": []}

    monkeypatch.setattr(auth_provider.current(), "jwks", SigningKeyCache(fetch=_blocking_fetch))
    keyed = jwt.encode({"sub": "s"}, "irrelevant-secret-of-a-decent-length",
                       algorithm="HS256", headers={"kid": "key-1"})

    async def _run():
        transport = httpx.ASGITransport(app=lim.app, client=(OFFICE, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver.test") as c:
            first = asyncio.create_task(
                c.get("/no-such-route", headers={"Authorization": f"Bearer {keyed}"}))
            loop = asyncio.get_running_loop()
            assert await loop.run_in_executor(None, started.wait, 5), "fetch never started"
            second = await asyncio.wait_for(c.get("/no-such-route"), timeout=3)
            finished_while_blocked = not state["fetch_returned"]
            release.set()
            first_response = await first
            return second.status_code, finished_while_blocked, first_response.status_code

    second_status, finished_while_blocked, first_status = asyncio.run(_run())
    assert second_status == 404
    assert finished_while_blocked
    assert first_status == 404  # the failed check fell back to the address key


# --- the three keys ---------------------------------------------------------------

def test_the_121st_anonymous_request_from_one_address_is_429(lim):
    codes = hit(lim, [("/offices", None)] * 121)
    assert codes == [200] * 120 + [429]


def test_two_signed_in_people_at_one_address_each_get_120(lim):
    a, b = token("person-a"), token("person-b")
    assert hit(lim, [("/offices", t) for _ in range(120) for t in (a, b)]) == [200] * 240
    assert hit(lim, [("/offices", a), ("/offices", b)]) == [429, 429]


def test_signed_in_traffic_does_not_spend_the_address_budget(lim):
    a, b = token("person-a"), token("person-b")
    assert hit(lim, [("/offices", t) for _ in range(100) for t in (a, b)]) == [200] * 200
    assert hit(lim, [("/offices", None)]) == [200]


def test_a_failed_check_falls_back_to_the_address_budget(lim):
    """Never key on an unverified claim: forged tokens naming 121 different
    subjects are one address's 120."""
    codes = hit(lim, [("/offices", forged(f"sub-{i}")) for i in range(121)])
    assert codes == [200] * 120 + [429]


# --- the public routes -----------------------------------------------------------

@pytest.mark.parametrize("path", [
    "/sign-in-address", "/auth/forgot-password"])
def test_public_routes_share_one_bucket_whatever_the_bearer(lim, spy, path):
    allowed = lim._EXPENSIVE_ROUTES[path]
    a, b = token("person-a"), token("person-b")
    bearers = [a, b, None]
    calls = [(path, bearers[i % 3], "POST") for i in range(allowed + 1)]
    assert hit(lim, calls) == [200] * allowed + [429]
    assert spy == []  # no token check on a public route
    assert not any(k.startswith(("ceil:", "user:")) for k in lim._request_log)


def test_the_sign_in_lookup_is_15_a_minute_for_the_whole_office(lim):
    bearers = [token("person-a"), token("person-b")]
    calls = [("/sign-in-address", bearers[i % 2], "POST") for i in range(16)]
    assert hit(lim, calls)[-1] == 429


# --- the heavy routes ----------------------------------------------------------------

HEAVY = [("/offices/similar", 10, 30), ("/logs/export", 5, 2), ("/list-export", 5, 2)]


@pytest.mark.parametrize("path,per_person,office_cap", HEAVY)
def test_one_person_keeps_todays_allowance_on_a_heavy_route(lim, path, per_person, office_cap):
    """The person's own allowance, or the office cap where that is smaller
    (the export: 2 for the office against 5 for the person)."""
    assert lim._EXPENSIVE_ROUTES[path] == per_person
    allowed = min(per_person, office_cap)
    me = token("person-a")
    assert hit(lim, [(path, me)] * (allowed + 1)) == [200] * allowed + [429]


@pytest.mark.parametrize("path,per_person,office_cap", HEAVY)
def test_the_office_cap_refuses_even_when_each_person_is_under_their_own(
        lim, path, per_person, office_cap):
    people = office_cap // (per_person - 1) + 1
    bearers = [token(f"person-{i}") for i in range(people)]
    calls = [(path, bearers[i % people]) for i in range(office_cap + 1)]
    codes = hit(lim, calls)
    assert codes == [200] * office_cap + [429]
    # The refused caller was under their own allowance.
    refused_person_calls = sum(1 for i in range(office_cap + 1) if i % people == office_cap % people)
    assert refused_person_calls <= per_person


def test_an_unverified_bearer_on_a_heavy_route_uses_the_address_ten(lim):
    codes = hit(lim, [("/offices/similar", forged(f"sub-{i}")) for i in range(11)])
    assert codes == [200] * 10 + [429]
    assert not any(k.startswith(("user:", "office:")) for k in lim._request_log)


# --- verify once per request ---------------------------------------------------------

@pytest.fixture()
def bound_user(db_session):
    org = Organization(name="Synthetic Clinic", slug="synthetic-clinic")
    db_session.add(org)
    db_session.flush()
    user = User(org_id=org.id, username="bound", email="bound@example.org",
                auth_email="bound@example.org", auth_subject="bound-subject",
                role=Role.staff)
    db_session.add(user)
    db_session.commit()
    return user


def test_a_verified_request_is_checked_once(app_client, bound_user, spy):
    _, c = app_client
    response = c.get("/me", headers={"Authorization": f"Bearer {token('bound-subject')}"})
    assert response.status_code == 200, response.text
    assert len(spy) == 1


def test_auth_uses_the_limiters_claims_only_for_the_same_token(monkeypatch, db_session, bound_user):
    _hs256(monkeypatch)
    good = token("bound-subject")
    claims = jwt.decode(good, SECRET, algorithms=["HS256"], audience="authenticated")
    monkeypatch.setattr(auth_provider.current(), "jwt_secret", "rotated-so-a-fresh-check-would-fail")

    request = SimpleNamespace(state=SimpleNamespace(verified_token=(good, claims)))
    user = auth.get_current_user(request, authorization=f"Bearer {good}",
                                 x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert user.id == bound_user.id

    other = SimpleNamespace(state=SimpleNamespace(verified_token=("another-token", claims)))
    with pytest.raises(HTTPException) as exc:
        auth.get_current_user(other, authorization=f"Bearer {good}",
                              x_dev_user_email=None, x_dev_aal=None, db=db_session)
    assert exc.value.status_code == 401


# --- the probe and the table ceiling behave as today -------------------------------------

def test_refusals_are_still_counted_by_address(lim):
    hit(lim, [("/offices", forged()), ("/offices", token("person-a"))], downstream=401)
    assert set(lim._auth_failures) == {OFFICE}
    assert len(lim._auth_failures[OFFICE]) == 2


def test_the_table_ceiling_counts_every_key_kind(lim, sent):
    now = time.monotonic()
    for i in range(lim._MAX_TRACKED_CLIENTS):
        lim._request_log[f"user:person-{i}"] = deque([now])
    assert hit(lim, [("/offices", None)]) == [429]
    assert [c[0] for c in sent] == [lim._PROBE_LIMITER_SATURATED]


# --- the database pool is a written choice --------------------------------------------

def test_the_postgres_pool_settings_are_explicit(monkeypatch):
    """The pool size, overflow and wait are written in app/db.py rather than
    left to SQLAlchemy's QueuePool defaults (5 + 10): 15 connections per
    process, and a 10 s wait (tests/test_inflight_cap_and_thread_pool.py)."""
    for name in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    import sqlalchemy

    captured = {}

    def _fake_create_engine(url, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(url=url)

    monkeypatch.setattr(sqlalchemy, "create_engine", _fake_create_engine)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@db.example.com:5432/never_connected")
    path = Path(__file__).resolve().parent.parent / "app" / "db.py"
    spec = importlib.util.spec_from_file_location("app._db_pool_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert captured["pool_size"] == 5
    assert captured["max_overflow"] == 10
    assert captured["pool_timeout"] == 10
    assert captured["pool_pre_ping"] is True


# --- the order of the checks and the settings' bounds ---------------------------------------

def test_one_persons_refused_heavy_calls_do_not_spend_the_office_cap(lim):
    """The person's own allowance is checked before the office cap, so the five
    calls refused to one person past their 10 leave the office's 30 untouched:
    two colleagues still get the remaining 20, and only then is it 429."""
    a, b, c, d = (token(f"person-{x}") for x in "abcd")
    assert hit(lim, [("/offices/similar", a)] * 15) == [200] * 10 + [429] * 5
    assert hit(lim, [("/offices/similar", t) for _ in range(10) for t in (b, c)]) == [200] * 20
    assert hit(lim, [("/offices/similar", d)]) == [429]


@pytest.mark.parametrize("raw,expected", [
    ("", 5500), ("   ", 5500), ("not-a-number", 5500), ("0", 1), ("-5", 1), ("700", 700)])
def test_the_ceiling_env_has_a_floor_and_a_fallback(monkeypatch, sent, raw, expected):
    with _reloaded(monkeypatch, RATE_LIMIT_ADDRESS_CEILING=raw) as module:
        assert module._RATE_LIMIT_ADDRESS_CEILING == expected
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.mark.parametrize("name,path,default", [
    ("RATE_LIMIT_OFFICE_CAP_SIMILAR", "/offices/similar", 30),
    ("RATE_LIMIT_OFFICE_CAP_LOGS_EXPORT", "/logs/export", 2)])
def test_the_office_cap_envs_have_a_floor_and_a_fallback(monkeypatch, sent, name, path, default):
    with _reloaded(monkeypatch, **{name: "junk"}) as module:
        assert module._HEAVY_ROUTE_OFFICE_CAPS[path] == default
    with _reloaded(monkeypatch, **{name: "0"}) as module:
        assert module._HEAVY_ROUTE_OFFICE_CAPS[path] == 1
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


# --- under load: runaway tabs, the token cache and failed bearers ----------------------------

@pytest.fixture()
def lim1000(monkeypatch, sent):
    """As `lim`, with the address ceiling at 1,000."""
    _hs256(monkeypatch)
    with _reloaded(monkeypatch, RATE_LIMIT_ADDRESS_CEILING="1000") as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        getattr(module, "_verified_tokens", {}).clear()
        yield module
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


def test_a_runaway_tab_is_refused_on_its_own_and_the_office_keeps_working(lim1000):
    """One tab looping /notifications with no pause can send about 16,000
    requests a minute. Its own 120 refuses the rest, but if every refused
    request still spent ceil:, all 100 staff would be locked out. A token the
    limiter has already verified spends ceil: only when its own budget admits it."""
    runaway = token("runaway")
    codes = hit(lim1000, [("/notifications", runaway)] * 1100)
    assert codes == [200] * 120 + [429] * 980

    colleagues = [token(f"colleague-{i}") for i in range(99)]
    calls = [("/offices", t) for _ in range(5) for t in colleagues]
    assert hit(lim1000, calls) == [200] * len(calls)
    # The runaway is still refused on its own.
    assert hit(lim1000, [("/notifications", runaway)]) == [429]


def test_a_known_token_is_not_checked_again(lim, spy):
    """The first request with a token is checked; repeats come from the
    limiter's own cache of verified tokens and are not checked again by it."""
    me = token("person-a")
    assert hit(lim, [("/offices", me)] * 5) == [200] * 5
    assert len(spy) == 1


def test_an_expired_token_is_not_served_from_the_cache(lim, spy, monkeypatch):
    """A token is remembered only until its own expiry; after that it is a
    stranger again, and its failed check falls back to an address bucket."""
    me = token("person-a")
    assert hit(lim, [("/offices", me)]) == [200]
    assert hit(lim, [("/offices", me)]) == [200]
    assert len(spy) == 1  # served from the cache

    later = time.time() + 2 * 3600  # past the token's one-hour life
    monkeypatch.setattr(lim._limiter, "wall_clock", lambda: later)
    hit(lim, [("/offices", me)])
    assert len(spy) == 2  # a stranger again: checked


def test_the_token_cache_is_bounded(monkeypatch, sent):
    _hs256(monkeypatch)
    with _reloaded(monkeypatch, RATE_LIMIT_TOKEN_CACHE_SIZE="5") as module:
        module._request_log.clear()
        tokens = [token(f"person-{i}") for i in range(12)]
        assert hit(module, [("/offices", t) for t in tokens]) == [200] * 12
        assert len(module._verified_tokens) == 5
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


def test_the_cache_never_keys_on_an_unverified_token(lim):
    hit(lim, [("/offices", forged("x")), ("/offices", expired("y"))], downstream=401)
    assert len(lim._verified_tokens) == 0


def hit_with_detail(module, calls, downstream=200):
    """As `hit`, returning (status, detail) pairs."""
    import json

    async def _ok(_request):
        return Response(status_code=downstream)

    async def _run():
        out = []
        for path, bearer, *rest in calls:
            req = _request(path, bearer, method=rest[0] if rest else "GET")
            response = await module.rate_limit(req, _ok)
            detail = json.loads(response.body)["detail"] if response.status_code == 429 else None
            out.append((response.status_code, detail))
        return out

    return asyncio.run(_run())


def test_expired_tokens_on_wake_do_not_starve_the_sign_in_lookup(lim):
    """60 laptops wake with expired tokens and send 120 requests. If those
    fell back to addr:, the bucket the public sign-in lookup also spends, most
    of the lookups that follow would be refused. Failed bearers have a bucket
    of their own, so the lookups see only their own 15 a minute."""
    wake = [(path, expired(f"laptop-{i}"))
            for i in range(60) for path in ("/notifications", "/tickets/summary")]
    assert [code for code, _ in hit_with_detail(lim, wake, downstream=401)] == [401] * 120

    lookups = hit_with_detail(lim, [("/sign-in-address", None, "POST")] * 30)
    assert lookups[:15] == [(200, None)] * 15
    # The only refusals are the lookup's own small bucket, never the general one.
    assert lookups[15:] == [(429, "Too many requests for this endpoint")] * 15


def test_failed_bearers_are_still_bounded_per_address(lim):
    """The anti-abuse bound stays: failed bearers get 120 a minute per address,
    and anonymous callers keep their own 120."""
    assert hit(lim, [("/offices", forged(f"s{i}")) for i in range(121)]) == [200] * 120 + [429]
    assert hit(lim, [("/offices", None)] * 121) == [200] * 120 + [429]


def test_a_cached_token_signed_out_afterwards_is_refused_by_the_route(app_client, bound_user, spy, db_session):
    """The cache only picks whose budget a request spends. The route still
    checks every token, so signing an account out ends a cached token on its
    very next request."""
    _, c = app_client
    issued = datetime.now(timezone.utc) - timedelta(minutes=10)  # outside the revocation leeway
    me = token("bound-subject", iat=issued)
    headers = {"Authorization": f"Bearer {me}"}
    assert c.get("/me", headers=headers).status_code == 200
    assert len(spy) == 1  # the limiter's check, reused by the route

    bound_user.sessions_valid_from = datetime.now(timezone.utc)
    db_session.commit()

    response = c.get("/me", headers=headers)
    assert response.status_code == 401
    assert len(spy) == 2  # cached in the limiter, checked again by the route
