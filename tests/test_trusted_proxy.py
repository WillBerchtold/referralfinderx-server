"""The API behind a trusted proxy.

Two things must hold when the API sits behind a proxy or CDN (here, one proxy of
its own: TRUSTED_PROXY_HOPS=1):

* The limiter keys on the real visitor. The proxy writes CF-Connecting-IP and
  overwrites whatever the caller sent, but only a request that genuinely came
  from the proxy carries its value. So the header is believed only when the hop
  our own proxy recorded is inside TRUSTED_PROXY_RANGES; from anywhere else it
  is a string the caller typed, and with the setting empty it is never believed.
* A direct address cannot be used to go around the proxy. With API_ALLOWED_HOSTS
  set, any other Host is answered 404 before a route runs (/health excepted:
  a platform health check does not send our host name).
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from app import client_ip

from ._app_main import reloaded_app_main


class _Request:
    def __init__(self, forwarded=None, cf=None, peer="10.0.0.1"):
        self.headers = {}
        if forwarded:
            self.headers["x-forwarded-for"] = forwarded
        if cf is not None:
            self.headers["cf-connecting-ip"] = cf
        self.client = type("C", (), {"host": peer})()


CF_V4 = "162.158.1.20"       # inside 162.158.0.0/15
CF_V6 = "2606:4700:10::6816:1"  # inside 2606:4700::/32
VISITOR = "198.51.100.7"
TRUSTED_RANGES = "162.158.0.0/15, 2606:4700::/32"


@pytest.fixture(autouse=True)
def _trusted_ranges(monkeypatch):
    """The settings these tests exercise: one reverse proxy of our own, and the two CDN ranges the cases below
    sit in."""
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_PEERS", client_ip._parse_ranges("10.0.0.1,10.1.1.1"))
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_NETWORKS", client_ip._parse_ranges(TRUSTED_RANGES))


# --- CF-Connecting-IP is believed only from a trusted range ------------------------

def test_trusted_hop_uses_the_visitor_address():
    req = _Request(forwarded=f"{CF_V4}", cf=VISITOR)
    assert client_ip.client_address(req) == VISITOR


def test_trusted_v6_hop_uses_the_visitor_address():
    req = _Request(forwarded=CF_V6, cf="2001:db8::5")
    assert client_ip.client_address(req) == "2001:db8::5"


def test_forged_header_from_outside_the_ranges_is_ignored():
    """A direct caller (one that reaches the host's own address, past the
    proxy) types its own CF-Connecting-IP; each new value must not buy a new
    bucket."""
    first = client_ip.client_address(_Request(forwarded=VISITOR, cf="1.1.1.1"))
    second = client_ip.client_address(_Request(forwarded=VISITOR, cf="2.2.2.2"))
    assert first == second == VISITOR


def test_forged_leftmost_entries_still_do_not_move_the_bucket():
    req = _Request(forwarded=f"9.9.9.9, {CF_V4}", cf=VISITOR)
    assert client_ip.client_address(req) == VISITOR
    req = _Request(forwarded=f"{CF_V4}, {VISITOR}", cf="9.9.9.9")
    assert client_ip.client_address(req) == VISITOR


@pytest.mark.parametrize("bad", ["", "not-an-ip", "1.2.3.4, 5.6.7.8", "x" * 5000, "999.1.1.1"])
def test_unparseable_header_falls_back_to_the_hop(bad):
    """Never a free-text key: the limiter's table is bounded by addresses."""
    assert client_ip.client_address(_Request(forwarded=CF_V4, cf=bad)) == CF_V4


def test_no_forwarded_header_uses_the_peer_and_trusts_listed_peers():
    assert client_ip.client_address(_Request(peer="10.0.0.5")) == "10.0.0.5"
    assert client_ip.client_address(_Request(peer=CF_V4, cf=VISITOR)) == VISITOR
    assert client_ip.client_address(_Request(peer="10.0.0.5", cf=VISITOR)) == "10.0.0.5"


def test_visitor_address_is_normalized():
    req = _Request(forwarded=CF_V4, cf="2001:DB8:0:0::5")
    assert client_ip.client_address(req) == "2001:db8::5"


def test_hop_count_setting_is_still_honored(monkeypatch):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_HOPS", 2)
    req = _Request(forwarded=f"7.7.7.7, {VISITOR}, 10.1.1.1")
    assert client_ip.client_address(req) == VISITOR


# --- One answer everywhere ----------------------------------------------------

_CASES = [
    _Request(forwarded=CF_V4, cf=VISITOR),
    _Request(forwarded=VISITOR, cf="1.1.1.1"),
    _Request(forwarded="203.0.113.9, 198.51.100.7"),
    _Request(peer="10.0.0.5"),
    _Request(forwarded=CF_V6, cf="junk"),
]


def test_limiter_and_oversight_agree():
    """main._client_key keys the limiter, client_ip's reads the session rows
    and the sign-in alerts: they must never disagree."""
    from app import main

    for req in _CASES:
        assert main._client_key(req) == client_ip.client_address(req)


# --- The trusted ranges -----------------------------------------------------

def test_ranges_setting_reads_both_families_and_skips_blank_entries():
    nets = client_ip._parse_ranges(" 162.158.0.0/15 ,, 2606:4700::/32 ,")
    assert {str(n) for n in nets} == {"162.158.0.0/15", "2606:4700::/32"}
    assert client_ip._parse_ranges("") == ()


def test_empty_setting_means_the_header_is_ignored(monkeypatch):
    monkeypatch.setattr(client_ip, "TRUSTED_PROXY_NETWORKS", client_ip._parse_ranges(""))
    assert client_ip.client_address(_Request(forwarded=CF_V4, cf=VISITOR)) == CF_V4
    assert client_ip.client_address(_Request(forwarded=CF_V6, cf="2001:db8::5")) == CF_V6
    assert not client_ip.is_trusted_proxy(CF_V4)


@pytest.mark.parametrize("bad", ["not-a-range", "162.158.0.0/15, nope", "10.0.0.0/33", "2606:4700::/129"])
def test_a_bad_entry_refuses_at_import(monkeypatch, bad):
    monkeypatch.setenv("TRUSTED_PROXY_RANGES", bad)
    try:
        with pytest.raises(RuntimeError, match="TRUSTED_PROXY_RANGES"):
            importlib.reload(client_ip)
    finally:
        monkeypatch.delenv("TRUSTED_PROXY_RANGES")
        importlib.reload(client_ip)


def test_private_and_documentation_addresses_are_not_trusted():
    for addr in ("10.0.0.1", "127.0.0.1", VISITOR, "2001:db8::1", "::1"):
        assert not client_ip.is_trusted_proxy(addr)
    assert client_ip.is_trusted_proxy(CF_V4) and client_ip.is_trusted_proxy(CF_V6)


# --- A direct address is locked -------------------------------------------

@pytest.fixture()
def locked_app(monkeypatch):
    monkeypatch.setenv("API_ALLOWED_HOSTS", "api.example.org, localhost")
    with reloaded_app_main() as module:
        yield module.app


def test_other_host_is_refused(locked_app):
    client = TestClient(locked_app, base_url="https://api-direct.example.net")
    r = client.get("/me")
    assert r.status_code == 404
    assert r.json() == {"detail": "Not Found"}
    # Still carries the security headers (the refusal happens inside security_headers).
    assert r.headers.get("x-content-type-options") == "nosniff"


def test_other_host_is_refused_for_writes_too(locked_app):
    client = TestClient(locked_app, base_url="https://api-direct.example.net")
    assert client.post("/sign-in-address", json={}).status_code == 404


def test_our_host_is_served(locked_app):
    client = TestClient(locked_app, base_url="https://api.example.org")
    assert client.get("/health").status_code == 200
    assert client.get("/me").status_code == 401  # reached the route


def test_host_match_ignores_case_and_port(locked_app):
    client = TestClient(locked_app, base_url="https://API.Example.ORG:443")
    assert client.get("/me").status_code == 401


def test_health_answers_on_any_host(locked_app):
    """The hosting platform's health check calls the instance directly, not by our name."""
    client = TestClient(locked_app, base_url="http://10.214.3.7:10000")
    assert client.get("/health").status_code == 200


def test_unset_means_every_host_is_served():
    """Default off: deploying this changes nothing until the env var is set."""
    from app import main

    assert main._ALLOWED_HOSTS == frozenset()
    client = TestClient(main.app, base_url="https://api-direct.example.net")
    assert client.get("/health").status_code == 200
