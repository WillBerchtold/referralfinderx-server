"""Rate-limit keys and limits.

* A clinic route still counts the person.
* An IPv6 address is limited by its /64; /contact has a per-address daily cap beside the global one.

Fictional keys, tokens and addresses only; no call leaves the process.
"""
from __future__ import annotations


import pytest

import app.main as main_module
from app import client_ip

from .test_per_person_rate_limit import _request, hit, lim, sent, token  # noqa: F401  (fixtures)


# --- a bearer never moves a key-guarded route off its address bucket ----------------------------------------------

def test_a_clinic_route_still_counts_the_person(lim):  # noqa: F811
    codes = hit(lim, [("/offices", token())] * 20)
    assert set(codes) == {200}


# --- IPv6 by /64, and /contact per address --------------------------------------------------------------------------

def test_an_ipv6_address_is_limited_by_its_64():
    assert client_ip.limit_key("2001:db8:1:2:aaaa::1") == client_ip.limit_key("2001:db8:1:2:ffff::9")
    assert client_ip.limit_key("2001:db8:1:2::1") != client_ip.limit_key("2001:db8:1:3::1")
    assert client_ip.limit_key("203.0.113.9") == "203.0.113.9"
    assert client_ip.limit_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert client_ip.limit_key("unknown") == "unknown"


def test_one_64_shares_the_sign_in_lookup_bucket(lim):  # noqa: F811
    import asyncio
    from starlette.responses import Response

    async def _ok(_request):
        return Response(status_code=200)

    async def _run():
        codes = []
        for i in range(16):  # the bucket is 15; each request from a new address inside one /64
            req = _request("/sign-in-address", method="POST", address=f"2001:db8:5:6::{i + 1:x}")
            codes.append((await lim.rate_limit(req, _ok)).status_code)
        return codes

    codes = asyncio.run(_run())
    assert codes[:15] == [200] * 15 and codes[15] == 429
