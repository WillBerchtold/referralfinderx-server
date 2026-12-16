"""Which address a request is counted and recorded under, when the caller writes its own X-Forwarded-For.

With TRUSTED_PROXY_HOPS unset (0) the API reads the connection's own peer address and never the header, so a
caller that reaches it directly cannot buy a fresh rate-limit bucket, or put a made-up address into a session row
or an alert, by changing the header on every request. With proxies configured, the hop the outermost of our own
proxies recorded is read, counted from the right, and entries to its left change nothing.

The limiter tests drive the `rate_limit` middleware directly with a stub downstream (as
tests/test_per_person_rate_limit.py does). The session check also verifies the stored network.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest
from starlette.requests import Request
from starlette.responses import Response

from app import alerts, client_ip, user_sessions

from ._app_main import reloaded_app_main

PEER = "203.0.113.9"
PROXY = "10.0.0.2"


def _request(path, *, peer=PEER, forwarded=None, bearer=None, method="POST"):
    headers = []
    if forwarded is not None:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    if bearer is not None:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    return Request({
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": headers, "client": (peer, 50000), "server": ("testserver", 80),
    })


def _run(module, requests, downstream=200):
    async def _ok(_request):
        return Response(status_code=downstream)

    async def _all():
        return [(await module.rate_limit(req, _ok)).status_code for req in requests]

    return asyncio.run(_all())


@pytest.fixture()
def lim(monkeypatch):
    """app.main reloaded with the limiter on and its tables empty."""
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    with reloaded_app_main() as module:
        module._request_log.clear()
        module._auth_failures.clear()
        module._probe_alerted_at.clear()
        yield module
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")


@pytest.fixture()
def no_proxy(monkeypatch):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 0)


@pytest.fixture()
def one_proxy(monkeypatch):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_PEERS", client_ip._parse_ranges("10.0.0.2"))


def _forged(i: int) -> str:
    return f"198.18.{i // 250}.{i % 250 + 1}"


# --- the setting --------------------------------------------------------------------------------------------------

def test_unset_means_no_proxy_and_the_header_is_never_read(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    try:
        importlib.reload(client_ip)
        assert client_ip.TRUSTED_PROXY_HOPS == 0
        req = _request("/sign-in-address", forwarded="198.51.100.7")
        assert client_ip.client_address(req) == PEER
    finally:
        importlib.reload(client_ip)


@pytest.mark.parametrize("text,hops", [("", 0), ("0", 0), (" 1 ", 1), ("2", 2), ("99", 99)])
def test_the_setting_reads_whole_numbers(text, hops):
    assert client_ip._parse_hops(text) == hops


@pytest.mark.parametrize("bad", ["-1", "one", "1.5", "²", "100", "1 2", "0x1"])
def test_an_unreadable_setting_stops_the_start(monkeypatch, bad):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", bad)
    try:
        with pytest.raises(RuntimeError, match="TRUSTED_PROXY_HOPS"):
            importlib.reload(client_ip)
    finally:
        monkeypatch.delenv("TRUSTED_PROXY_HOPS")
        importlib.reload(client_ip)


# --- no proxy: the header is text the caller wrote -----------------------------------------------------------------

def test_a_forged_header_buys_no_new_bucket_on_the_sign_in_lookup(lim, no_proxy):
    codes = _run(lim, [_request("/sign-in-address", forwarded=_forged(i)) for i in range(30)])
    assert codes == [200] * 15 + [429] * 15


def test_a_forged_header_buys_no_new_bucket_on_forgot_password(lim, no_proxy):
    codes = _run(lim, [_request("/auth/forgot-password", forwarded=_forged(i)) for i in range(10)])
    assert codes == [200] * 5 + [429] * 5


def test_a_forged_header_is_not_the_address_of_a_session_row(no_proxy):
    req = _request("/me", forwarded="198.51.100.7", method="GET")
    assert user_sessions._address(req) == PEER
    assert user_sessions.network_prefix(user_sessions._address(req)) == "203.0.0.0/16"


def test_a_forged_header_is_not_the_address_in_a_sign_in_alert(lim, no_proxy, monkeypatch):
    """Refused bearers from one connection, each with a new made-up header: they are counted together, and the
    alert names the connection's address, never a header value."""
    sent = []
    monkeypatch.setattr(alerts, "alert_owners_out_of_band", lambda *args: sent.append(args) or 1)
    requests = [_request("/offices", forwarded=_forged(i), bearer=f"not-a-token-{i}", method="GET")
                for i in range(lim._PROBE_AUTH_FAILURE_THRESHOLD)]
    assert set(_run(lim, requests, downstream=401)) == {401}
    failures = [details for event, _summary, details in sent if event == "probe.auth_failures"]
    assert len(failures) == 1
    assert failures[0]["client"] == PEER


# --- one proxy of our own: the hop it recorded ---------------------------------------------------------------------

def test_behind_one_proxy_the_recorded_hop_is_counted(lim, one_proxy):
    visitor = "198.51.100.7"
    codes = _run(lim, [_request("/sign-in-address", peer=PROXY, forwarded=f"{_forged(i)}, {visitor}")
                       for i in range(16)])
    assert codes == [200] * 15 + [429]
    # Another visitor through the same proxy has a bucket of its own.
    assert _run(lim, [_request("/sign-in-address", peer=PROXY, forwarded="198.51.100.8")]) == [200]


def test_behind_one_proxy_the_session_row_and_the_limiter_read_the_recorded_hop(lim, one_proxy, monkeypatch):
    visitor = "198.51.100.7"
    req = _request("/me", peer=PROXY, forwarded=f"192.0.2.1, {visitor}", method="GET")
    assert user_sessions._address(req) == visitor
    assert lim._client_key(req) == visitor


def test_unlisted_peer_cannot_rotate_buckets_or_change_stored_network(lim, one_proxy, db_session, seeded):
    from app.models import UserSession

    requests = [_request("/sign-in-address", forwarded=_forged(i)) for i in range(16)]
    assert _run(lim, requests) == [200] * 15 + [429]
    user_sessions.check(db_session, requests[0], seeded["users"]["staff"], "synthetic-session", None, lambda: True)
    assert db_session.get(UserSession, "synthetic-session").network == "203.0.0.0/16"


@pytest.mark.parametrize("chain", ["198.51.100.7", "198.51.100.7, 203.0.113.9", "bad, 10.0.0.2",
                                    "198.51.100.7, ", "fe80::1%interface, 10.0.0.2"])
def test_incomplete_or_untrusted_chain_uses_socket(one_proxy, monkeypatch, chain):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 2)
    assert client_ip.client_address(_request("/me", peer=PROXY, forwarded=chain)) == PROXY


def test_duplicate_forwarded_headers_use_socket(one_proxy):
    req = _request("/me", peer=PROXY, forwarded="198.51.100.7")
    req.scope["headers"].append((b"x-forwarded-for", b"203.0.113.9"))
    assert client_ip.client_address(req) == PROXY


def test_hop_count_alone_does_not_enable_forwarding(one_proxy, monkeypatch):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_PEERS", client_ip._parse_ranges(""))
    req = _request("/me", peer=PROXY, forwarded="198.51.100.7")
    assert client_ip.client_address(req) == PROXY
