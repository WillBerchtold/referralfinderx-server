"""Compare where a web address leads in DNS with this server's own address.

Run by `./setup` inside the pinned Python image, in two parts:

    python deploy/check_address.py own                                  (on the server's own network)
    RFX_OWN_ADDRESSES="..." python deploy/check_address.py HOSTNAME     (on a container's network)

The first prints the addresses this server uses toward the internet, one per line. The second asks DNS for the name
and prints one plain sentence. It runs on a container's network so that a line for the name in the server's
/etc/hosts does not answer in place of DNS.

Exit 0: every address in DNS is this server's. 3: at least one is not. 4: the server's own address is not known.
5: the name is not in DNS. Nothing is sent to any of these addresses.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import sys
from pathlib import Path

IPV6_ADDRESSES = Path("/proc/net/if_inet6")
PRIVATE_IPV6 = ipaddress.ip_network("fc00::/7")  # Docker gives such addresses to its own networks
SAME, DIFFERENT, NOT_KNOWN, NOT_IN_DNS = 0, 3, 4, 5


def own_addresses() -> list[str]:
    found = []
    try:
        # Connecting a UDP socket sends nothing; it only makes the system choose the address it would send from.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 443))
            found.append(s.getsockname()[0])
    except OSError:
        pass  # no IPv4 way out
    try:
        for line in IPV6_ADDRESSES.read_text(encoding="ascii").splitlines():
            address, _index, _prefix, scope, *_ = line.split()
            ipv6 = ipaddress.IPv6Address(int(address, 16))
            if scope == "00" and ipv6 not in PRIVATE_IPV6:  # reachable from other networks, not only this one
                found.append(str(ipv6))
    except (OSError, ValueError):
        pass  # no IPv6
    return found


def in_dns(name: str) -> list[str]:
    try:
        answers = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return list(dict.fromkeys(str(answer[4][0]) for answer in answers))


def compare(name: str, own: list[str]) -> int:
    answers = in_dns(name)
    if not answers:
        return NOT_IN_DNS
    if not own:
        print(f"{name} points to {' and '.join(answers)}. This server's own address could not be read, so check "
              "yourself that it is the same.")
        return NOT_KNOWN
    others = [a for a in answers if ipaddress.ip_address(a) not in {ipaddress.ip_address(o) for o in own}]
    if others:
        print(f"{name} points to {' and '.join(others)}, but this server's own address is {' and '.join(own)}.")
        return DIFFERENT
    print(f"{name} points to this server ({' and '.join(answers)})")
    return SAME


def main(args: list[str]) -> int:
    if args == ["own"]:
        print("\n".join(own_addresses()))
        return 0
    return compare(args[0], os.environ.get("RFX_OWN_ADDRESSES", "").split())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
