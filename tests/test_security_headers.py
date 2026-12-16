"""The API's response headers: HSTS, nosniff, DENY framing, Referrer-Policy,
Permissions-Policy, the strict CSP (docs off), no-store, and the CORS allow-list.

Each header is asserted on every kind of response (200, 401, 403, 404, 422), at its exact value, because a header that is missing on an error page is the
finding a scanner raises. The policy is compared with the one the module computes; in production the docs
are off, so it is the strict one (`_CSP_STRICT`, pinned below).

These are guards: they pin the current values, so a later change to a header fails here
and has to be made on purpose.
"""
import pytest

from app import main as api_main
from app.main import ALLOWED_ORIGINS

from .conftest import auth_headers

EXPECTED = {
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "permissions-policy": "geolocation=(), camera=(), microphone=()",
    "content-security-policy": api_main._CSP,  # strict when the docs are off (checked below)
    "cache-control": "no-cache, no-store, must-revalidate",
    "pragma": "no-cache",
    "expires": "0",
}


def _responses(client):
    return {
        "200": client.get("/health"),
        "401": client.get("/offices"),
        "403": client.get("/logs", headers=auth_headers("staff@example.org")),
        "404": client.get("/no-such-address-here"),
        "422": client.get("/logs", params={"days": 0}, headers=auth_headers("owner@example.org")),
    }


@pytest.mark.parametrize("kind", ["200", "401", "403", "404", "422"])
def test_every_response_kind_carries_every_header_at_its_value(client, seeded, kind):
    resp = _responses(client)[kind]
    assert str(resp.status_code) == kind or kind == "401" and resp.status_code in (401, 403)
    for name, value in EXPECTED.items():
        assert resp.headers.get(name) == value, (kind, name, resp.headers.get(name))


def test_the_strict_policy_is_exactly_the_pinned_one():
    assert api_main._CSP_STRICT == "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    assert "unsafe-inline" not in api_main._CSP_STRICT


def test_the_documentation_switch_decides_which_policy_is_served():
    """Production runs with the docs off, so the strict policy is the one served there."""
    assert api_main._CSP in (api_main._CSP_STRICT, api_main._CSP_WITH_DOCS)
    assert (api_main._CSP == api_main._CSP_WITH_DOCS) == bool(api_main.API_DOCS_ENABLED)


def test_the_response_does_not_name_the_server_software(client, seeded):
    resp = client.get("/health")
    assert "x-powered-by" not in resp.headers
    assert "python" not in resp.headers.get("server", "").lower()


def test_an_allowed_origin_is_echoed_and_a_stranger_is_not(client, seeded):
    origin = ALLOWED_ORIGINS[0]
    ok = client.get("/health", headers={"Origin": origin})
    assert ok.headers.get("access-control-allow-origin") == origin
    bad = client.get("/health", headers={"Origin": "https://stranger.example"})
    assert "access-control-allow-origin" not in bad.headers
    assert "*" not in ALLOWED_ORIGINS


def test_a_preflight_from_a_stranger_is_not_approved(client, seeded):
    resp = client.options("/offices", headers={"Origin": "https://stranger.example",
                                               "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in resp.headers


# Five headers; the web map reads X-Unplaced-Count from GET /offices/points.
def test_the_exposed_headers_are_only_the_ones_the_app_reads(client, seeded):
    origin = ALLOWED_ORIGINS[0]
    resp = client.get("/health", headers={"Origin": origin})
    exposed = {h.strip().lower() for h in resp.headers.get("access-control-expose-headers", "").split(",") if h.strip()}
    assert exposed == {"x-total-count", "x-total-site-count", "x-unplaced-count", "x-add-result", "date"}
