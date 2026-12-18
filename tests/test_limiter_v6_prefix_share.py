"""One IPv6 /48 cannot fill the rate limiter's table.

The limiter keys an IPv6 address by its /64, and refuses every new key once its table is full. One source holding a
/48 (65,536 /64s) could keep the table full and have every new visitor, clinic user and machine refused with 429.
The keys inside one /48 may hold only a share of the table; past it, only that prefix's new keys are refused.

Documentation addresses only (2001:db8::/32, 192.0.2.0/24); nothing leaves the process.
"""
from __future__ import annotations

import asyncio

from starlette.responses import Response

from .test_per_person_rate_limit import _request, lim, sent  # noqa: F401  (fixtures)


def _from(module, address: str, path: str = "/offices") -> int:
    async def _ok(_request):
        return Response(status_code=200)

    return asyncio.run(module.rate_limit(_request(path, address=address), _ok)).status_code


def test_one_v6_prefix_cannot_fill_the_table(lim, monkeypatch):
    monkeypatch.setattr(lim._limiter, "max_tracked_clients", 40)
    monkeypatch.setattr(lim._limiter, "max_keys_per_v6_group", 10)
    codes = [_from(lim, f"2001:db8:1:{n:x}::1") for n in range(1, 31)]
    assert codes[0] == 200
    assert len(lim._request_log) < 40  # the /48 never took the whole table
    assert _from(lim, "192.0.2.10") == 200  # a new IPv4 visitor is still admitted
    assert _from(lim, "2001:db8:2:1::1") == 200  # so is another /48
    assert codes[-1] == 429  # past its share, only the busy /48's new keys are refused


def test_a_tracked_v6_client_keeps_working_at_its_share(lim, monkeypatch):
    monkeypatch.setattr(lim._limiter, "max_keys_per_v6_group", 4)
    first = "2001:db8:5:1::1"
    assert _from(lim, first) == 200
    for n in range(2, 8):
        _from(lim, f"2001:db8:5:{n:x}::1")
    assert _from(lim, first) == 200  # its keys are already tracked


def test_ipv4_and_subject_keys_are_not_grouped(lim):
    assert lim._v6_group("addr:192.0.2.10") is None
    assert lim._v6_group("user:person-1") is None
    assert lim._v6_group("addr:2001:db8:1:2::/64\x00/sign-in-address") == "2001:db8:1::/48"
    assert lim._v6_group("ceil:2001:db8:1:2::/64") == "2001:db8:1::/48"
