"""Speed of `GET /teams`, `GET /me` and the signing-key cache.

Statement counts are pinned as numbers; the `/teams` count must not grow with
the number of teams. Every request here runs on a FRESH session (as production
does), so the identity map of the seeding session can never hide a query.

The ~70 ms-per-statement test predicts the cost of an API and a database in
different regions; the real speed number is the host's response time after a
deploy.
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from fastapi import HTTPException

from app import auth_provider
from app.auth_provider import supabase as supabase_provider
from app.db import get_db
from app.main import app
from app.models import SupportTicket

from ._auth_providers import token_sign_in
from ._teams_helpers import add_member, make_org, make_team, make_user, set_route, triage

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "teams_golden.json"
FIXED = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)

# Fresh session per request, statements only (no pre-ping, BEGIN or ROLLBACK).
# A per-team query shape grows fast (GET /teams with 1 / 5 / 20 teams: 12 / 42 /
# 152 statements for a Master); the pinned shape is flat at every size.
TEAMS_CAP_MASTER = 6
TEAMS_CAP_MEMBER = 4
# `_me_payload` asks `specialty_links.release1_search_applies`, whose switch
# (`save_paths_write_links`) reads the organization row (kind, purpose,
# specialty_links) with one `db.get`. Nothing else on /me loads that row, so it
# cannot be reused without copying the switch's logic here; the read is flat
# (one statement at any team count).
ME_CAP_ONE_TEAM = 5
ME_CAP_THREE_TEAMS = 6


# --- harness ------------------------------------------------------------------------


@contextmanager
def _counting(engine, delay: float = 0.0):
    """Counts every statement SQLAlchemy sends to the database; with `delay`
    it also sleeps that long before each one (the injected round trip)."""
    n = [0]

    def _on(conn, cursor, statement, params, context, executemany):
        n[0] += 1
        if delay:
            time.sleep(delay)

    event.listen(engine, "before_cursor_execute", _on)
    try:
        yield n
    finally:
        event.remove(engine, "before_cursor_execute", _on)


@pytest.fixture()
def fresh(db_session):
    """A test client whose every request gets its own new Session on the test
    engine, like `app.db.get_db` in production."""
    engine = db_session.get_bind()
    Fresh = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def override():
        s = Fresh()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c, engine
    app.dependency_overrides.clear()


def _get(client, engine, path, user, delay: float = 0.0):
    headers = {"X-Dev-User-Email": user.email}  # read before counting: the seeding session reloads it
    with _counting(engine, delay) as n:
        t0 = time.perf_counter()
        resp = client.get(path, headers=headers)
        ms = (time.perf_counter() - t0) * 1000
    assert resp.status_code == 200, resp.text
    return resp, n[0], ms


def _ticket(db, org, team, who, status="open"):
    db.add(SupportTicket(org_id=org.id, user_id=who.id, category="question", subject="Speed check",
                         status=status, team_id=team.id))


def _fix_times(db, org):
    from app.models import Team
    for t in db.query(Team).filter(Team.org_id == org.id).all():
        t.updated_at = FIXED
        t.created_at = FIXED
        if t.archived_at is not None:
            t.archived_at = FIXED


def _clinic_with(db, n_teams: int) -> dict:
    """A clinic with `n_teams` working teams of three people each (a lead at
    Advanced, a Basic, a Lite), one open ticket per team, plus a Master.
    Everyone has signed in before: the one-time first-sign-in stamp is not
    part of a pinned request."""
    org = make_org(db)
    tri = triage(db, org)
    master = make_user(db, org, "owner", display_name="Master", first_signed_in_at=FIXED)
    ceilings = ("staff", "steward", "lite")
    first_lite = None
    teams = []
    for i in range(n_teams):
        team = make_team(db, org, f"Team {i:02d}", ceilings[i % 3])
        lead = make_user(db, org, "steward", display_name=f"Lead {i:02d}", first_signed_in_at=FIXED)
        basic = make_user(db, org, "staff", display_name=f"Basic {i:02d}", first_signed_in_at=FIXED)
        lite = make_user(db, org, "lite", display_name=f"Lite {i:02d}", first_signed_in_at=FIXED)
        add_member(db, team, lead, lead=True)
        add_member(db, team, basic)
        add_member(db, team, lite)
        _ticket(db, org, team, lite)
        first_lite = first_lite or lite
        teams.append(team)
    set_route(db, org, "data_problem", teams[0])
    _ticket(db, org, tri, master)
    db.commit()
    return {"org": org, "master": master, "lite": first_lite, "teams": teams}


# --- statement counts, pinned -------------------------------------------------------------


@pytest.mark.parametrize("n_teams", [1, 5, 20])
def test_teams_statements_do_not_grow_with_team_count(fresh, db_session, n_teams):
    client, engine = fresh
    c = _clinic_with(db_session, n_teams)
    resp, n_master, _ = _get(client, engine, "/teams", c["master"])
    assert len(resp.json()) == n_teams + 1
    resp, n_member, _ = _get(client, engine, "/teams", c["lite"])
    assert n_master == TEAMS_CAP_MASTER, f"/teams (Master, {n_teams} teams) ran {n_master} statements"
    assert n_member == TEAMS_CAP_MEMBER, f"/teams (member, {n_teams} teams) ran {n_member} statements"


def test_me_statements_pinned(fresh, db_session):
    client, engine = fresh
    c = _clinic_with(db_session, 3)
    _, n_one, _ = _get(client, engine, "/me", c["lite"])
    person = make_user(db_session, c["org"], "steward", display_name="Three teams", first_signed_in_at=FIXED)
    for team in c["teams"]:
        add_member(db_session, team, person)
    db_session.commit()
    resp, n_three, _ = _get(client, engine, "/me", person)
    assert len(resp.json()["teams"]) == 3
    assert n_one == ME_CAP_ONE_TEAM, f"/me (one team) ran {n_one} statements"
    assert n_three == ME_CAP_THREE_TEAMS, f"/me (three teams) ran {n_three} statements"


# --- output byte-identical ---------------------------------------------------------------


def _mixed_clinic(db) -> dict:
    """Every case `_team_out` and `_members_out` branch on: a Master member,
    a disabled Master, disabled members, the support identity as a member
    row, an archived team, a Lite-ceiling team, a team with no members, a
    team whose only worker is disabled, an unnamed team, All staff, a person
    on two teams, a person on none, open / in-progress / resolved tickets
    and routes, one of them to the archived team."""
    org = make_org(db, "Speed Mixed Clinic")
    tri = triage(db, org)
    p = {
        "maureen": make_user(db, org, "owner", display_name="Maureen"),
        "mia": make_user(db, org, "owner", display_name="Mia", disabled_at=FIXED),
        "priya": make_user(db, org, "steward", display_name="Priya"),
        "dev": make_user(db, org, "staff", display_name="Dev"),
        "luis": make_user(db, org, "staff", display_name="Luis"),
        "rosa": make_user(db, org, "lite", display_name="Rosa"),
        "ben": make_user(db, org, "steward", display_name="Ben"),
        "ana": make_user(db, org, "steward", display_name="ana"),
        "dora": make_user(db, org, "staff", display_name="Dora", disabled_at=FIXED),
        "nobody": make_user(db, org, "staff", display_name="Nobody"),
        "zed": make_user(db, org, "staff", username="zed-speed", display_name=""),
    }
    all_staff = make_team(db, org, "All staff", "staff", kind="all_staff")
    referrals = make_team(db, org, "Referrals", "steward")
    prior = make_team(db, org, "Prior auth", "staff")
    front = make_team(db, org, "Front desk", "lite")
    old = make_team(db, org, "Old team", "staff")
    empty = make_team(db, org, "Empty", "staff")
    only_disabled = make_team(db, org, "Only disabled", "steward")
    unnamed = make_team(db, org, "", "staff")
    for team, who, lead in [
        (all_staff, "rosa", False), (all_staff, "dora", False), (all_staff, "zed", False),
        (referrals, "priya", True), (referrals, "dev", False), (referrals, "ana", False),
        (referrals, "maureen", False),
        (prior, "luis", True), (prior, "dora", False),
        (front, "rosa", False), (front, "ben", True),
        (old, "dev", False), (old, "maureen", True), (old, "mia", False),
        (only_disabled, "dora", True),
        (unnamed, "ana", False),
    ]:
        add_member(db, team, p[who], lead=lead)
    old.archived_at = FIXED
    set_route(db, org, "data_problem", referrals)
    set_route(db, org, "question", referrals)
    set_route(db, org, "prior_auth", old)
    for team, status in [(referrals, "open"), (referrals, "open"), (referrals, "resolved"),
                         (prior, "in_progress"), (tri, "open"), (old, "open"), (unnamed, "resolved")]:
        _ticket(db, org, team, p["rosa"], status)
    _fix_times(db, org)
    db.commit()
    teams = {"triage": tri, "all_staff": all_staff, "referrals": referrals, "prior": prior,
             "front": front, "old": old, "empty": empty, "only_disabled": only_disabled,
             "unnamed": unnamed}
    return {"org": org, "people": p, "teams": teams}


def _normalised(text: str, c: dict) -> str:
    """Ids differ run to run; everything else must match byte for byte."""
    for key, team in c["teams"].items():
        text = text.replace(team.id, f"team:{key}")
    for key, person in c["people"].items():
        text = text.replace(person.id, f"user:{key}")
    return text


def test_teams_json_identical_for_a_mixed_clinic(fresh, db_session):
    client, engine = fresh
    c = _mixed_clinic(db_session)
    got = {}
    for viewer in ("maureen", "priya", "rosa"):
        resp, _, _ = _get(client, engine, "/teams", c["people"][viewer])
        got[viewer] = _normalised(resp.text, c)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for viewer in got:
        assert got[viewer] == golden[viewer], f"/teams for {viewer} changed"


# --- the injected-delay speed check ------------------------------------------------------

ROUND_TRIP = 0.07


def test_speed_with_injected_round_trips(fresh, db_session):
    """~70 ms per statement, the cost of an API and a database in different
    regions. Prints the times (run with -s to see them)."""
    client, engine = fresh
    c = _clinic_with(db_session, 20)
    _, n_teams, ms_teams = _get(client, engine, "/teams", c["master"], delay=ROUND_TRIP)
    _, n_me, ms_me = _get(client, engine, "/me", c["lite"], delay=ROUND_TRIP)
    print(f"\n[zero-speed] /teams Master 20 teams: {n_teams} statements, {ms_teams:.0f} ms; "
          f"/me: {n_me} statements, {ms_me:.0f} ms")
    assert ms_teams < (TEAMS_CAP_MASTER * ROUND_TRIP + 1.5) * 1000
    assert ms_me < (ME_CAP_ONE_TEAM * ROUND_TRIP + 1.5) * 1000


# --- signing keys, cached for hours -------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _JwksServer:
    """A fake JWKS endpoint: counts fetches, can publish keys and fail."""

    def __init__(self, *kids):
        self.private = {}
        self.published = []
        self.calls = 0
        self.fail = False
        self.delay = 0.0
        for kid in kids:
            self.publish(kid)

    def publish(self, kid):
        key = ec.generate_private_key(ec.SECP256R1())
        jwk = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
        jwk.update({"kid": kid, "use": "sig", "alg": "ES256"})
        self.private[kid] = key
        self.published.append(jwk)

    def __call__(self):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise jwt.PyJWKClientConnectionError("endpoint down")
        return {"keys": list(self.published)}

    def token(self, kid, sub="user-1", key_of=None):
        now = int(time.time())
        claims = {"sub": sub, "aud": "authenticated", "iss": "https://example.test/auth/v1",
                  "iat": now, "exp": now + 3600}
        return jwt.encode(claims, self.private[key_of or kid], algorithm="ES256", headers={"kid": kid})


def _cache(server, clock):
    return supabase_provider.SigningKeyCache(fetch=server, clock=clock)


def test_many_tokens_one_fetch():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    for i in range(50):
        token = server.token("k1", sub=f"user-{i}")
        key = cache.get_signing_key_from_jwt(token)
        jwt.decode(token, key.key, algorithms=["ES256"], audience="authenticated")
        clock.now += 60  # 50 minutes of traffic: PyJWKClient refetched every 5
    assert server.calls == 1


def test_the_set_lives_for_an_hour_then_refetches_once():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    cache.get_signing_key("k1")
    clock.now += supabase_provider.JWKS_TTL_SECONDS - 1
    cache.get_signing_key("k1")
    assert server.calls == 1
    assert supabase_provider.JWKS_TTL_SECONDS == 3600
    clock.now += 2
    for _ in range(20):
        cache.get_signing_key("k1")
    assert server.calls == 2


def test_a_new_kid_refetches_once():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    cache.get_signing_key("k1")
    server.publish("k2")  # Supabase rotates
    clock.now += supabase_provider.JWKS_MIN_REFETCH_SECONDS
    for _ in range(20):
        token = server.token("k2")
        jwt.decode(token, cache.get_signing_key_from_jwt(token).key, algorithms=["ES256"],
                   audience="authenticated")
    assert server.calls == 2


def test_an_unknown_kid_repeated_is_no_fetch_storm():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    cache.get_signing_key("k1")
    clock.now += 120
    for _ in range(200):
        with pytest.raises(jwt.PyJWKClientError):
            cache.get_signing_key_from_jwt(server.token("forged", key_of="k1"))
    assert server.calls == 2, "one refetch for the unknown kid, then none"
    clock.now += 120  # past the global window, inside the per-kid one
    for _ in range(200):
        with pytest.raises(jwt.PyJWKClientError):
            cache.get_signing_key("forged")
    assert server.calls == 2
    # A different forged kid on every request: at most one fetch a minute.
    for i in range(200):
        with pytest.raises(jwt.PyJWKClientError):
            cache.get_signing_key(f"forged-{i}")
        clock.now += 0.1  # 20 seconds of requests
    assert server.calls == 3


def test_a_real_new_kid_is_not_shut_out_by_a_forged_one():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    cache.get_signing_key("k1")
    clock.now += 120
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key("forged")  # spends this minute's fetch
    server.publish("k2")
    clock.now += 1
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key("k2")  # rate-limited, not remembered as unknown
    clock.now += supabase_provider.JWKS_MIN_REFETCH_SECONDS
    assert cache.get_signing_key("k2").key_id == "k2"
    assert server.calls == 3


def test_a_failed_refresh_keeps_the_old_set_and_does_not_hammer():
    server, clock = _JwksServer("k1"), _Clock()
    cache = _cache(server, clock)
    cache.get_signing_key("k1")
    server.fail = True
    clock.now += supabase_provider.JWKS_TTL_SECONDS + 1
    for _ in range(50):
        assert cache.get_signing_key("k1").key_id == "k1"
    assert server.calls == 2
    server.fail = False
    clock.now += supabase_provider.JWKS_MIN_REFETCH_SECONDS
    cache.get_signing_key("k1")
    assert server.calls == 3


def test_no_keys_at_all_is_a_refusal_not_a_crash():
    server, clock = _JwksServer("k1"), _Clock()
    server.fail = True
    with pytest.raises(jwt.PyJWKClientError):
        _cache(server, clock).get_signing_key("k1")


def test_a_failed_first_fetch_is_not_retried_within_the_minute():
    # While no key set has ever loaded (Supabase unreachable at a cold start),
    # fetching again on each request inside the lock would queue requests
    # behind 10-second fetches. The refetch limit holds here too: the refusal
    # inside the minute is immediate.
    server, clock = _JwksServer("k1"), _Clock()
    server.fail = True
    cache = _cache(server, clock)
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key("k1")
    assert server.calls == 1
    for _ in range(100):
        with pytest.raises(jwt.PyJWKClientError):
            cache.get_signing_key("k1")
        clock.now += 0.5  # 50 seconds of requests
    assert server.calls == 1, "no fetch until the minute is up"
    server.fail = False
    clock.now += supabase_provider.JWKS_MIN_REFETCH_SECONDS
    assert cache.get_signing_key("k1").key_id == "k1"
    assert server.calls == 2


def test_a_failed_first_fetch_refuses_concurrent_requests_without_queueing():
    server, clock = _JwksServer("k1"), _Clock()
    server.fail = True
    server.delay = 0.05
    cache = _cache(server, clock)
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key("k1")
    refused = []

    def worker():
        try:
            cache.get_signing_key("k1")
        except jwt.PyJWKClientError:
            refused.append(True)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(refused) == 16
    assert server.calls == 1


def test_a_failed_first_fetch_is_an_ordinary_401(monkeypatch):
    server, clock = _JwksServer("k1"), _Clock()
    server.fail = True
    token_sign_in(monkeypatch, jwks=_cache(server, clock), issuer="https://example.test/auth/v1")
    for _ in range(10):
        with pytest.raises(HTTPException) as refused:
            auth_provider.current().verify_token(server.token("k1"))
        assert refused.value.status_code == 401
    assert server.calls == 1


def test_concurrent_first_requests_fetch_once():
    server, clock = _JwksServer("k1"), _Clock()
    server.delay = 0.05
    cache = _cache(server, clock)
    errors = []

    def worker():
        try:
            cache.get_signing_key("k1")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert server.calls == 1


def test_verification_uses_the_cache(monkeypatch):
    server, clock = _JwksServer("k1"), _Clock()
    token_sign_in(monkeypatch, jwks=_cache(server, clock), issuer="https://example.test/auth/v1")
    for i in range(20):
        assert auth_provider.current().verify_token(server.token("k1", sub=f"user-{i}"))["sub"] == f"user-{i}"
    with pytest.raises(HTTPException) as refused:
        auth_provider.current().verify_token(server.token("forged", key_of="k1"))
    assert refused.value.status_code == 401
    assert server.calls == 1, "the forged kid came inside the first fetch's minute: no fetch"


def test_building_the_cache_fetches_nothing():
    cache = supabase_provider.SigningKeyCache("https://example.test/auth/v1/.well-known/jwks.json")
    assert cache.fetches == 0
