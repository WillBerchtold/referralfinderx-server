"""A CORS preflight answer carries the same security headers as every other answer.

`CORSMiddleware` is the outermost of the app's own layers and answers an `OPTIONS` preflight
itself, so without an outer layer the preflight would never reach `security_headers` and would
go out with none of them (no `X-Content-Type-Options: nosniff`, which the OWASP ZAP rule 10021
checks for). The CORS behavior must not change: an allowed origin still
gets its Access-Control-Allow-* headers, a refused origin is still refused, and a 429 or a 500
stays readable cross-origin (tests/test_hardening.py keeps those two).
"""
import pytest

from app import main as api_main
from app.main import ALLOWED_ORIGINS

# The full set `security_headers` puts on a normal answer, at its exact value. A preflight is a
# response like any other, so all of them apply (CSP and no-store included: nothing in a
# preflight may be framed, sniffed or cached as a document either).
EXPECTED = {
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "permissions-policy": "geolocation=(), camera=(), microphone=()",
    "content-security-policy": api_main._CSP,
    "cache-control": "no-cache, no-store, must-revalidate",
    "pragma": "no-cache",
    "expires": "0",
}

ALLOWED = ALLOWED_ORIGINS[0]   # an origin the app booted with (the local dev server in tests)
STRANGER = "https://stranger.example"

# Any path: routed (reads and a write route), unrouted, and the root.
PATHS = ["/me", "/tickets", "/offices", "/saved-filters", "/no-such-address-here", "/"]


def _preflight(client, path, origin, method="GET", headers="authorization"):
    return client.options(path, headers={
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": headers,
    })


def _raw_names(resp):
    return [k.lower() for k, _ in resp.headers.multi_items()]


@pytest.mark.parametrize("path", PATHS)
def test_an_allowed_preflight_carries_every_security_header(client, seeded, path):
    resp = _preflight(client, path, ALLOWED)
    assert resp.status_code == 200, (path, resp.status_code)
    for name, value in EXPECTED.items():
        assert resp.headers.get(name) == value, (path, name, resp.headers.get(name))
        assert _raw_names(resp).count(name) == 1, (path, name)


@pytest.mark.parametrize("path", PATHS)
def test_a_refused_preflight_carries_every_security_header(client, seeded, path):
    resp = _preflight(client, path, STRANGER)
    for name, value in EXPECTED.items():
        assert resp.headers.get(name) == value, (path, name, resp.headers.get(name))
        assert _raw_names(resp).count(name) == 1, (path, name)


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
def test_an_allowed_preflight_is_still_approved(client, seeded, method):
    resp = _preflight(client, "/tickets", ALLOWED, method=method, headers="authorization, content-type")
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == ALLOWED
    assert method in resp.headers.get("access-control-allow-methods", "")
    allowed_headers = resp.headers.get("access-control-allow-headers", "").lower()
    assert "authorization" in allowed_headers and "content-type" in allowed_headers


def test_a_refused_preflight_is_still_refused(client, seeded):
    resp = _preflight(client, "/me", STRANGER)
    assert resp.status_code == 400
    assert "access-control-allow-origin" not in resp.headers
    assert "disallowed cors origin" in resp.text.lower()


def test_a_normal_answer_keeps_each_security_header_exactly_once(client, seeded):
    """The outer layer only fills in what is missing; it never doubles a header the inner
    `security_headers` already set."""
    for resp in (client.get("/health", headers={"Origin": ALLOWED}),
                 client.get("/no-such-address-here", headers={"Origin": STRANGER})):
        for name, value in EXPECTED.items():
            assert resp.headers.get(name) == value, name
            assert _raw_names(resp).count(name) == 1, name
    ok = client.get("/health", headers={"Origin": ALLOWED})
    assert ok.headers.get("access-control-allow-origin") == ALLOWED
    assert ok.headers.get("access-control-expose-headers")


def test_the_header_values_have_one_source():
    """`security_headers` and the outer preflight layer read one mapping."""
    assert dict((k.lower(), v) for k, v in api_main.SECURITY_HEADERS.items()) == EXPECTED
