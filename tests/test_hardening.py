"""Resource and input limits.

Each limit here bounds something any authenticated account can reach. None of
them is an authorization check -- the access model holds throughout. They share
one shape: something that would otherwise have no ceiling on it.

The rate-limiter tests build the app's middleware behavior directly rather than
going through TestClient, because conftest sets RATE_LIMIT_DISABLED for the rest
of the suite (one process means every test would otherwise share one budget).
"""
import json
import logging

import pytest

from ._app_main import reloaded_app_main
from .conftest import auth_headers


# --- Rate limiter: X-Forwarded-For handling -----------------------------------

@pytest.fixture()
def limiter(monkeypatch):
    """A fresh copy of app.main with the limiter switched on."""
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    # Restores the original app.main afterwards, not a second reload (tests/_app_main.py).
    with reloaded_app_main() as module:
        yield module
    # Restore the suite-wide default for everything that follows.
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.fixture()
def one_proxy(monkeypatch):
    """The setting for an API behind one reverse proxy of its own (the default, 0, never reads the header)."""
    from app import client_ip

    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_PEERS", client_ip._parse_ranges("10.0.0.1"))


class _Request:
    """The two attributes _client_key actually reads."""
    def __init__(self, forwarded=None, peer="10.0.0.1"):
        self.headers = {"x-forwarded-for": forwarded} if forwarded else {}
        self.client = type("C", (), {"host": peer})()


def test_client_key_ignores_the_client_supplied_end_of_the_header(limiter, one_proxy):
    """Proxies append, so the leftmost entry is the one a client writes for
    itself. Reading it would let a new X-Forwarded-For buy a new bucket."""
    request = _Request(forwarded="203.0.113.9, 198.51.100.7")
    assert limiter._client_key(request) == "198.51.100.7"


def test_client_key_survives_a_header_with_one_entry(limiter, one_proxy):
    assert limiter._client_key(_Request(forwarded="198.51.100.7")) == "198.51.100.7"


def test_client_key_falls_back_to_the_peer_address(limiter, one_proxy):
    assert limiter._client_key(_Request(forwarded=None, peer="10.0.0.5")) == "10.0.0.5"


def test_spoofing_the_header_no_longer_moves_the_bucket(limiter, one_proxy):
    """The whole point: two requests claiming different origins, arriving over
    the same connection, must land in the same bucket."""
    first = limiter._client_key(_Request(forwarded="1.1.1.1, 198.51.100.7"))
    second = limiter._client_key(_Request(forwarded="2.2.2.2, 198.51.100.7"))
    assert first == second == "198.51.100.7"


def test_sweep_evicts_buckets_that_fell_out_of_the_window(limiter):
    """Emptied keys go too: pruning only expired timestamps from _request_log
    would leave its size tracking every address ever seen."""
    from collections import deque

    limiter._request_log.clear()
    limiter._request_log["stale"] = deque([0.0])
    limiter._request_log["fresh"] = deque([1_000.0])

    limiter._sweep(1_000.0)

    assert "stale" not in limiter._request_log
    assert "fresh" in limiter._request_log


def test_sweep_evicts_emptied_buckets(limiter):
    from collections import deque

    limiter._request_log.clear()
    limiter._request_log["drained"] = deque()
    limiter._sweep(1.0)
    assert limiter._request_log == {}


# --- Rate limiter: budgets ----------------------------------------------------

def test_the_global_budget_is_enforced(limiter):
    limiter._request_log.clear()
    allowed = limiter._RATE_LIMIT_MAX_REQUESTS

    refused = [limiter._over_limit("client", allowed, 100.0) for _ in range(allowed + 1)]

    assert refused[:allowed] == [False] * allowed
    assert refused[-1] is True


def test_a_bucket_recovers_once_the_window_passes(limiter):
    limiter._request_log.clear()
    allowed = limiter._RATE_LIMIT_MAX_REQUESTS
    for _ in range(allowed):
        limiter._over_limit("client", allowed, 100.0)

    assert limiter._over_limit("client", allowed, 100.0) is True
    # One full window later the earlier timestamps have aged out.
    assert limiter._over_limit("client", allowed, 100.0 + limiter._RATE_LIMIT_WINDOW_S + 1) is False


def test_expensive_routes_have_their_own_smaller_budget(limiter):
    """120/minute is unremarkable for a list endpoint and a denial of service
    for one that can occupy a CPU for half a minute."""
    for path, allowed in limiter._EXPENSIVE_ROUTES.items():
        assert allowed < limiter._RATE_LIMIT_MAX_REQUESTS, path


def test_spending_an_expensive_budget_does_not_lock_out_the_rest_of_the_api(limiter):
    """The two budgets are namespaced separately on purpose: exhausting the
    small one must cost that endpoint, not the whole session."""
    limiter._request_log.clear()
    path = "/offices/similar"
    allowed = limiter._EXPENSIVE_ROUTES[path]

    for _ in range(allowed + 5):
        limiter._over_limit(f"client\x00{path}", allowed, 100.0)

    assert limiter._over_limit(f"client\x00{path}", allowed, 100.0) is True
    assert limiter._over_limit("client", limiter._RATE_LIMIT_MAX_REQUESTS, 100.0) is False


def test_the_saturation_ceiling_refuses_rather_than_growing_the_table(limiter):
    from collections import deque

    limiter._request_log.clear()
    for i in range(limiter._MAX_TRACKED_CLIENTS):
        limiter._request_log[f"client-{i}"] = deque([100.0])

    assert limiter._over_limit("one-too-many", 120, 100.0) is True
    assert "one-too-many" not in limiter._request_log


# --- Rate limiter: how a throttled response reaches the browser ---------------

ORIGIN = "http://localhost:5173"


@pytest.fixture()
def throttled_client(limiter):
    from fastapi.testclient import TestClient

    limiter._request_log.clear()
    with TestClient(limiter.app) as c:
        yield c


def _exhaust(client, path="/no-such-route"):
    """Spend the global budget. The path is deliberately unrouted -- the limiter
    runs ahead of routing, so this needs no database and no session."""
    last = None
    for _ in range(200):
        last = client.get(path, headers={"Origin": ORIGIN})
        if last.status_code == 429:
            return last
    raise AssertionError(f"never got a 429, last status {last.status_code}")


def test_a_throttled_response_is_a_readable_429(throttled_client):
    """CORS sits outside the limiter. Registered innermost, it would miss a 429
    that short-circuits before it: the response would arrive without
    Access-Control-Allow-Origin, the browser would throw it away as a CORS
    failure, and the user would see an unexplained network error instead of
    "slow down"."""
    response = _exhaust(throttled_client)

    assert response.status_code == 429
    assert response.headers.get("access-control-allow-origin") == ORIGIN
    assert response.json()["detail"] == "Too many requests"


def test_a_throttled_response_still_carries_the_security_headers(throttled_client):
    response = _exhaust(throttled_client)

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "max-age=31536000" in response.headers["Strict-Transport-Security"]


def test_preflights_do_not_consume_the_budget(throttled_client):
    """Every JSON write forces a preflight, so counting them would halve the real
    ceiling: a documented 120/minute would behave like 60."""
    preflights = 200  # comfortably past the 120 the global budget allows
    for _ in range(preflights):
        throttled_client.options(
            "/offices",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert throttled_client.get("/no-such-route", headers={"Origin": ORIGIN}).status_code != 429


# --- Notes --------------------------------------------------------------------

def test_notes_are_capped_per_user(client, seeded, db_session, monkeypatch):
    from app.models import PersonalNote
    from app.routers import notes as notes_router

    monkeypatch.setattr(notes_router, "MAX_NOTES_PER_USER", 3)
    office_id = seeded["offices"]["cardio_pdvc"].id
    headers = auth_headers("staff@example.org")

    for i in range(3):
        assert client.post(f"/notes/{office_id}", json={"text": f"note {i}"}, headers=headers).status_code == 201

    over = client.post(f"/notes/{office_id}", json={"text": "one too many"}, headers=headers)
    assert over.status_code == 409
    assert db_session.query(PersonalNote).count() == 3


# --- NUL-byte guard ----------------------------------------------------------
#
# PostgreSQL refuses a string parameter carrying a NUL (0x00) byte, so
# without a guard every such probe becomes an unhandled 500 with no security
# headers. `app.main.reject_null_bytes` refuses these before they reach a
# route at all -- three shapes a scanner produces, one in the query string,
# two in the body.

def test_a_null_byte_in_the_query_string_is_refused(client, seeded):
    resp = client.post(
        "/logs/export?event_type=%00", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()


def test_a_percent_encoded_null_byte_in_a_path_segment_is_refused(client, seeded):
    # This sends the literal three ASCII
    # bytes `%`, `0`, `0` in the path -- what a client (or ZAP) actually puts
    # on the wire -- never a raw 0x00 byte. `reject_null_bytes` matches this
    # shape unconditionally against the ASGI scope's own undecoded
    # `raw_path`, before any percent-decoding happens.
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}%00", json={}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()


def test_a_json_escaped_null_in_the_body_is_refused(client, seeded):
    """A JSON encoder always escapes a NUL as the six ASCII bytes `\\u0000` --
    it never puts a raw 0x00 on the wire -- so this is the shape a real
    client (or ZAP's own JSON-body fuzzing) actually sends."""
    resp = client.post(
        "/saved-filters",
        json={"name": "a\u0000b", "filters": {}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()


def test_a_json_escaped_null_in_a_patch_body_is_refused(client, seeded):
    """A JSON-escaped NUL in a PATCH body, not just a POST body."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}",
        json={"provider_name": "a\u0000b"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()


def test_a_raw_null_byte_in_a_body_is_refused(client, seeded):
    """An actual 0x00 byte on the wire (not the JSON-escaped `\\u0000` shape
    above). `reject_null_bytes` runs ahead of JSON parsing, so this is refused
    at the middleware whether or not the bytes would even parse as JSON."""
    resp = client.post(
        "/saved-filters",
        content=b'{"name": "a\x00b", "filters": {}}',
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()


def test_a_chunked_body_with_an_escaped_null_is_refused(client, seeded):
    """`reject_null_bytes` scans a chunked body too: a request with no
    Content-Length header at all is not let through unscanned. httpx (the
    TestClient's transport) sends no Content-Length when given a generator
    for `content`: it streams the body instead, exactly like a real chunked
    request. Nothing is stored: the name never reaches `saved_filters`."""
    def _chunks():
        yield b'{"name": "a\\u0000b", "filters": {}}'

    resp = client.post(
        "/saved-filters",
        content=_chunks(),
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert "content-length" not in {k.lower() for k in resp.request.headers.keys()}
    assert resp.status_code == 400
    assert "null" in resp.json()["detail"].lower()

    listing = client.get("/saved-filters", headers=auth_headers("staff@example.org"))
    assert all("a\x00b" != row.get("name") for row in listing.json())


def test_a_chunked_body_over_the_ceiling_is_a_413(client, seeded, monkeypatch):
    """The bound half: a chunked body (no Content-Length for
    `body_size_limit` to catch either) is still refused once it crosses
    `_MAX_BODY_BYTES`, the same 413 a declared oversized body gets."""
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "_MAX_BODY_BYTES", 100)

    def _chunks():
        yield b'{"name": "' + b"x" * 500 + b'", "filters": {}}'

    resp = client.post(
        "/saved-filters",
        content=_chunks(),
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert "content-length" not in {k.lower() for k in resp.request.headers.keys()}
    assert resp.status_code == 413


def test_a_chunked_body_within_the_ceiling_still_works(client, seeded):
    """The scan must not break an ordinary chunked request that is neither
    oversized nor NUL-carrying -- the route still sees the full body."""
    def _chunks():
        yield b'{"name": "Chunked and clean", "filters": {}}'

    resp = client.post(
        "/saved-filters",
        content=_chunks(),
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert "content-length" not in {k.lower() for k in resp.request.headers.keys()}
    assert resp.status_code == 201
    assert resp.json()["name"] == "Chunked and clean"


def test_a_null_byte_response_still_carries_the_security_headers(client, seeded):
    resp = client.post("/logs/export?event_type=%00", headers=auth_headers("owner@example.org"))
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers.get("access-control-allow-origin") is None  # no Origin sent, none expected
    assert resp.headers["cache-control"] == "no-cache, no-store, must-revalidate"


def test_an_oversized_body_is_left_to_body_size_limit_not_scanned_here(client, seeded, monkeypatch):
    """The NUL guard reads the body itself, so it must never become the
    unbounded read it exists to prevent: a body already over the ceiling is
    `body_size_limit`'s 413 refusal, not a second full buffering here."""
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "_MAX_BODY_BYTES", 100)
    resp = client.post(
        "/saved-filters",
        content=b'{"name": "' + b"x" * 500 + b'", "filters": {}}',
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert resp.status_code == 413


# --- The one top-level exception handler ------------------------------------

@pytest.fixture()
def _forced_exception_route(client):
    """Mounts a route that always raises, so the backstop in
    `security_headers` can be exercised without any real route's own
    behavior getting in the way. Removed afterwards -- this must never leak
    into another test file's route table.

    Mutates `client.app` -- the exact FastAPI instance this test's `client`
    fixture wraps -- rather than `app.main.app` directly: a handful of tests
    earlier in this same file (the `limiter` fixture) reload `app.main`,
    which replaces its module-level `app` attribute with a fresh instance
    while `conftest.py`'s own `from app.main import app` (what the `client`
    fixture actually serves) keeps pointing at the original one. Appending
    to the wrong object's route table is invisible to this test's own
    client, and shows up as an unrelated 404.
    """
    from starlette.routing import Route

    async def _boom(request):
        raise RuntimeError("forced by test_hardening for the exception backstop")

    route = Route("/__test_hardening_boom__", _boom, methods=["GET"])
    client.app.router.routes.append(route)
    try:
        yield "/__test_hardening_boom__"
    finally:
        client.app.router.routes.remove(route)


def test_an_unhandled_exception_is_one_logged_json_500_with_security_headers(
    client, seeded, _forced_exception_route, caplog,
):
    """Without the backstop, an exception nothing else catches reaches
    Starlette's own `ServerErrorMiddleware`, outside every middleware in this
    file -- a bare 500 with no CORS header and no security header, logged again
    by uvicorn's own error logging on top. A NUL byte is one such cause, and the
    NUL-byte guard catches it specifically; this is the backstop for anything
    else."""
    with caplog.at_level(logging.ERROR, logger="app.main"):
        resp = client.get(_forced_exception_route, headers={"Origin": "http://localhost:5173"})

    assert resp.status_code == 500
    assert resp.json() == {"detail": "Something went wrong. Try again."}
    assert resp.headers["content-security-policy"]
    assert "max-age=31536000" in resp.headers["strict-transport-security"]
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"

    traces = [r for r in caplog.records
              if r.name == "app.main" and "forced by test_hardening" in caplog.text]
    assert len(traces) >= 1, "the forced exception was never logged"
    # Logged once, not three times over: one ERROR record naming this
    # exception, from this logger, for this request.
    matching = [r for r in caplog.records if r.name == "app.main" and r.levelno >= logging.ERROR]
    assert len(matching) == 1, [r.message for r in matching]


# --- Cache-Control: no-cache, no-store, must-revalidate on API responses -----

def test_api_responses_carry_cache_control_no_cache_no_store(client, seeded):
    """A JSON API with nothing on it worth a browser or intermediate cache
    storing, and no cookie-based session for a cached copy to leak either."""
    resp = client.get("/health")
    assert resp.headers["cache-control"] == "no-cache, no-store, must-revalidate"

    resp2 = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert resp2.headers["cache-control"] == "no-cache, no-store, must-revalidate"
    assert resp2.headers["pragma"] == "no-cache" and resp2.headers["expires"] == "0"


# --- GZip --------------------------------------------------------------------

def test_a_large_response_is_gzip_compressed(client, seeded):
    """BREACH doesn't apply here (bearer header, not a cookie) -- see the note
    beside `app.add_middleware(GZipMiddleware, ...)` in app/main.py."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def _big(request):
        return JSONResponse({"data": "x" * 5000})

    route = Route("/__test_hardening_big__", _big, methods=["GET"])
    client.app.router.routes.append(route)
    try:
        resp = client.get("/__test_hardening_big__", headers={"Accept-Encoding": "gzip"})
    finally:
        client.app.router.routes.remove(route)

    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert resp.json() == {"data": "x" * 5000}  # httpx decodes it transparently


def test_a_small_response_still_round_trips_correctly_under_gzip(client, seeded):
    """`minimum_size=1024` is meant to skip compressing tiny responses, but it
    cannot here: everything GZip wraps (`security_headers` down through
    `db_error_guard`) is a `BaseHTTPMiddleware`, and Starlette's own
    `call_next` always hands GZip a multi-message streaming response for
    those, which defeats the size check regardless of the real body length
    (see the comment beside `app.add_middleware(GZipMiddleware, ...)`). So a
    fifteen-byte `/health` response is gzip-encoded too -- a few dozen bytes
    of overhead, never a correctness problem. What this test actually
    guards: that overhead never corrupts the body."""
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}  # httpx decodes it transparently either way


def test_note_listing_is_paginated(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    headers = auth_headers("staff@example.org")
    for i in range(5):
        client.post(f"/notes/{office_id}", json={"text": f"note {i}"}, headers=headers)

    page = client.get("/notes?limit=2", headers=headers).json()
    assert len(page) == 2

    second = client.get("/notes?limit=2&offset=2", headers=headers).json()
    assert len(second) == 2
    assert {n["id"] for n in page}.isdisjoint({n["id"] for n in second})

    # The ceiling is enforced, not merely defaulted.
    assert client.get("/notes?limit=99999", headers=headers).status_code == 422


def test_an_overlong_note_is_refused(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post(f"/notes/{office_id}", json={"text": "x" * 5000},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 400


# --- Saved filters ------------------------------------------------------------

def test_oversized_saved_filter_payloads_are_refused(client, seeded):
    """The cap of 10 per user bounds the row count; these bounds cover each payload."""
    huge = {"junk": ["y" * 500 for _ in range(50)]}
    assert len(json.dumps(huge)) > 4_000

    resp = client.post("/saved-filters", json={"name": "Fat", "filters": huge},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422

    saved = client.post("/saved-filters", json={"name": "Normal", "filters": {"pedi_only": True}},
                         headers=auth_headers("staff@example.org")).json()
    assert client.patch(f"/saved-filters/{saved['id']}", json={"filters": huge},
                         headers=auth_headers("staff@example.org")).status_code == 422


def test_saved_filter_names_are_bounded(client, seeded):
    resp = client.post("/saved-filters", json={"name": "n" * 500, "filters": {}},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


def test_a_realistic_saved_filter_still_fits(client, seeded):
    payload = {
        "name": "", "specialty": ["Cardiology"], "subspecialties": [], "insurances": ["Ashcombe Health"],
        "locations": ["Waukesha", "New Berlin"], "adult_only": False, "pedi_only": True,
        "spanish": False, "new_patients": True, "show_unknown": True, "include_closed": False,
    }
    resp = client.post("/saved-filters", json={"name": "Pedi Cardio", "filters": payload},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 201


# --- Office fields ------------------------------------------------------------
#
# Every one of these was a bare `str` into a Text column: no ceiling in the
# schema, none in the database. The ceilings are set well above the longest value
# the real directory holds, so the "still fits" tests below matter as much as the
# refusals -- a limit that rejects a legitimate provider name is a worse bug than
# the one it was added to fix.

STEWARD = "steward@example.org"


def test_an_overlong_provider_name_is_refused(client, seeded):
    resp = client.post("/offices", json={"provider_name": "x" * 5_000},
                       headers=auth_headers(STEWARD))
    assert resp.status_code == 422


def test_overlong_office_text_fields_are_refused(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    for field, size in [("specialty", 1_000), ("subspecialty", 1_000), ("location", 1_000),
                        ("region", 1_000), ("phone", 500), ("fax", 500),
                        ("booking_delay", 1_000), ("notes", 50_000), ("website", 5_000)]:
        resp = client.patch(f"/offices/{office_id}", json={field: "x" * size},
                            headers=auth_headers(STEWARD))
        assert resp.status_code == 422, f"{field} was accepted at {size} characters"


def test_the_longest_real_directory_values_still_fit(client, seeded, monkeypatch):
    """Real directory values run long: a provider_name of 77 characters, a
    subspecialty of 94, a notes field of 601."""
    # This pins the save path's own mechanics for a token off the list (what an office already holding
    # it, or an older request, still meets); the guard that refuses a new one is pinned in
    # tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}",
        json={
            "provider_name": "P" * 77,
            "subspecialty": "S" * 94,
            "notes": "N" * 601,
            "location": "L" * 46,
            "phone": "(262) 555-0123 ext. 4567",
            "website": "https://example.org/find-a-provider?specialty=cardiology&location=waukesha",
        },
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 200


def test_an_overlong_display_name_is_refused(client, seeded):
    resp = client.patch("/me", json={"display_name": "n" * 5_000},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


# --- Change-request payloads --------------------------------------------------

def test_an_oversized_change_request_payload_is_refused(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    body = {
        "change_type": "update",
        "office_id": office_id,
        "payload": {"notes": "x" * 200_000},
        "changes_summary": "Update notes",
    }
    resp = client.post("/change-requests", json=body, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


def test_an_overlong_changes_summary_is_refused(client, seeded):
    body = {
        "change_type": "update",
        "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"phone": "262-555-0123"},
        "changes_summary": "s" * 10_000,
    }
    resp = client.post("/change-requests", json=body, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


def test_a_normal_change_request_still_fits(client, seeded):
    body = {
        "change_type": "update",
        "office_id": seeded["offices"]["cardio_pdvc"].id,
        "payload": {"phone": "262-555-0123", "notes": "Spoke to the front desk on Tuesday."},
        "changes_summary": "Correct the phone number",
    }
    resp = client.post("/change-requests", json=body, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 201


# --- Request body size --------------------------------------------------------

def test_an_oversized_body_is_refused_before_it_is_parsed(client, seeded):
    """Nothing else in the stack caps this: uvicorn imposes no default and the
    API ships with no proxy config, so an uncapped body would be read into
    memory in full."""
    resp = client.post(
        "/saved-filters",
        content=b"x" * 1_500_000,
        headers={**auth_headers("staff@example.org"), "Content-Type": "application/json"},
    )
    assert resp.status_code == 413


def test_a_nonsense_content_length_is_refused(client, seeded):
    resp = client.post(
        "/saved-filters",
        content=b"{}",
        headers={**auth_headers("staff@example.org"),
                 "Content-Type": "application/json", "Content-Length": "not-a-number"},
    )
    assert resp.status_code in (400, 422)


# --- A dropped pooled DB connection answers 503, not 500 ---------------------
#
# A database pooler can close idle client sockets and reopen them a second
# later; a request holding one of those connections would answer a flat 500.
# `db_error_guard` tells a disconnect apart from every other database error
# (SQLAlchemy's own `connection_invalidated`) and answers 503 with
# `Retry-After: 1`, so a 500 from this API means a real defect -- which is
# what a scan's watchdog relies on.

def _disconnect_error(message: str):
    """A DBAPIError shaped like SQLAlchemy's own disconnect: the dialect
    recognized it, threw the connection out of the pool, and set
    `connection_invalidated`."""
    from sqlalchemy.exc import DBAPIError

    orig = Exception(message)
    return DBAPIError("SELECT offices.notes FROM offices", {}, orig, connection_invalidated=True)


def _raising_route(path: str, exc: Exception):
    from starlette.routing import Route

    async def _raise(request):
        raise exc

    return Route(path, _raise, methods=["GET"])


def test_a_dropped_connection_answers_503_with_retry_after(client, seeded):
    """The whole point of the split: a caller whose next attempt would work is
    told to retry, rather than handed this app's generic 500."""
    route = _raising_route("/__test_hardening_disconnect__",
                           _disconnect_error("server closed the connection unexpectedly"))
    client.app.router.routes.append(route)
    try:
        resp = client.get("/__test_hardening_disconnect__")
    finally:
        client.app.router.routes.remove(route)

    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "1"
    # Still a normal response as far as every outer layer is concerned.
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-cache, no-store, must-revalidate"
    assert resp.json() == {"detail": "The database connection dropped. Try again."}


def test_a_database_error_that_is_not_a_disconnect_still_answers_500(client, seeded):
    """The other half of the split, and the reason the watchdog can treat a
    500 as a defect: nothing else is quietly softened to a 503."""
    from sqlalchemy.exc import DBAPIError

    orig = Exception("null value in column \"org_id\" violates not-null constraint")
    orig.pgcode = "23502"
    route = _raising_route("/__test_hardening_dberror__",
                           DBAPIError("INSERT INTO offices (org_id) VALUES (%s)", {}, orig))
    client.app.router.routes.append(route)
    try:
        resp = client.get("/__test_hardening_dberror__")
    finally:
        client.app.router.routes.remove(route)

    assert resp.status_code == 500
    assert "retry-after" not in resp.headers
    assert resp.json() == {"detail": "Something went wrong. Try again."}


def test_a_dropped_connection_never_logs_the_drivers_own_message(client, seeded, caplog):
    """The 503 changes the status code and nothing about the log: the driver's message
    can carry the offending row's text, so the log line still holds only the
    class, the pgcode and the disconnect flag."""
    secret = "MRN-000-11-2222"
    route = _raising_route("/__test_hardening_disconnect_log__",
                           _disconnect_error(f"LINE 1: ...{secret}..."))
    client.app.router.routes.append(route)
    try:
        with caplog.at_level(logging.ERROR):
            resp = client.get("/__test_hardening_disconnect_log__")
    finally:
        client.app.router.routes.remove(route)

    assert resp.status_code == 503
    assert secret not in caplog.text
    assert secret not in resp.text
    assert "disconnect=True" in caplog.text
