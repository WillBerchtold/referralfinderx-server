"""Which address a request came from: one answer for the limiter, the session
rows and the sign-in alerts.

TRUSTED_PROXY_HOPS is how many reverse proxies of your own sit in front of the
app, default 0. With 0 the address is the connection's own peer address, and
X-Forwarded-For is never read: a caller that reaches the app directly writes
that header itself. With N above 0, each proxy must be in TRUSTED_PROXY_PEERS and append the address it saw, so
the Nth entry from the right is the hop the outermost of your own proxies
recorded; anything to the left of it is text the caller wrote. A value that is
not a whole number of 0 or more stops the app from starting.

TRUSTED_PROXY_RANGES is a comma-separated list of CIDRs (IPv4 and IPv6), empty
by default. A CDN or proxy that sets CF-Connecting-IP is believed on that
header exactly when the recorded hop is inside one of those ranges; with the
setting empty the header is ignored and the address is the recorded hop. An
entry that does not parse stops the app from starting.
"""
from __future__ import annotations

import ipaddress
import os
import re


_HOPS_RE = re.compile(r"[0-9]{1,2}")


def _parse_hops(text: str) -> int:
    """The number a TRUSTED_PROXY_HOPS value names; unset or empty is 0, anything else unreadable raises.

    Refused rather than read as a default: a typo would otherwise key every visitor on the proxy's own address."""
    text = (text or "").strip()
    if not text:
        return 0
    if not _HOPS_RE.fullmatch(text):
        raise RuntimeError(
            f"TRUSTED_PROXY_HOPS: {text[:16]!r} is not a whole number from 0 to 99 "
            "(the number of reverse proxies of your own in front of the API; 0 when there is none)"
        )
    return int(text)


TRUSTED_PROXY_HOPS = _parse_hops(os.environ.get("TRUSTED_PROXY_HOPS", ""))


def _parse_ranges(text: str, setting: str = "TRUSTED_PROXY_RANGES") -> tuple:
    """The networks named by a TRUSTED_PROXY_RANGES value; a bad entry raises."""
    networks = []
    for entry in text.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry))
        except ValueError:
            raise RuntimeError(
                f"{setting}: {entry[:64]!r} is not a valid CIDR range "
                "(expected a comma-separated list such as 203.0.113.0/24,2001:db8::/32)"
            ) from None
    return tuple(networks)


TRUSTED_PROXY_NETWORKS = _parse_ranges(os.environ.get("TRUSTED_PROXY_RANGES", ""))

TRUSTED_PROXY_PEERS = _parse_ranges(os.environ.get("TRUSTED_PROXY_PEERS", ""), "TRUSTED_PROXY_PEERS")

# Longer than any written IPv6 address; anything longer is not parsed at all.
_MAX_ADDR_CHARS = 64


def _parse(value: str | None):
    if not value or len(value) > _MAX_ADDR_CHARS or "%" in value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _in_networks(addr: str | None, networks: tuple) -> bool:
    ip = _parse(addr)
    if ip is None:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in networks)


def is_trusted_proxy(addr: str | None) -> bool:
    return _in_networks(addr, TRUSTED_PROXY_NETWORKS)


def _recorded_hop(request) -> str:
    """Walk from the socket towards the visitor, validating each sender."""
    peer = request.client.host if request.client else ""
    if not TRUSTED_PROXY_HOPS or not _in_networks(peer, TRUSTED_PROXY_PEERS):
        return peer
    headers = request.headers
    values = (headers.getlist("x-forwarded-for") if hasattr(headers, "getlist")
              else [headers.get("x-forwarded-for", "")])
    if len(values) != 1:
        return peer
    parts = values[0].rsplit(",", TRUSTED_PROXY_HOPS)
    if len(parts) < TRUSTED_PROXY_HOPS:
        return peer
    hop = peer
    for part in reversed(parts[-TRUSTED_PROXY_HOPS:]):
        if not _in_networks(hop, TRUSTED_PROXY_PEERS):
            return peer
        address = _parse(part)
        if address is None:
            return peer
        hop = str(address)
    return hop


def client_address(request) -> str:
    """The visitor's address, or "" when there is nothing to go on."""
    hop = _recorded_hop(request)
    if is_trusted_proxy(hop):
        visitor = _parse(request.headers.get("cf-connecting-ip"))
        if visitor is not None:
            return str(visitor)
    return hop


# One IPv6 subscriber is normally handed a whole /64, so keyed on the full address one source would have 2^64
# buckets on every per-address limit (/sign-in-address, forgot-password). The limiter keys an IPv6 address by its
# /64; IPv4 (and IPv4-mapped IPv6) stays the one address. Session rows, alerts and logs keep the full address
# (`client_address`).
IPV6_LIMIT_PREFIX = 64


def limit_key(address: str) -> str:
    """The rate-limit key of an address from `client_address`: an IPv6 address's /64 network, anything else
    unchanged (an unparsable value too, so nothing is ever merged by accident)."""
    ip = _parse(address)
    if ip is None or ip.version != 6:
        return address
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network(f"{ip}/{IPV6_LIMIT_PREFIX}", strict=False))
