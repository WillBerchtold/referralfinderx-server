"""deploy/check_address.py: where the web address leads, against the server's own address, without a network."""
from __future__ import annotations

import importlib.util
import socket
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "check_address", Path(__file__).resolve().parents[1] / "deploy" / "check_address.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

NAME = "referrals.example.org"


def run(monkeypatch, capsys, answers, own):
    def resolve(name, port, **_):
        if not answers:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        # One answer comes back more than once when a system lists it for several protocols.
        return [(None, None, None, "", (address, port)) for address in [*answers, answers[0]]]

    monkeypatch.setattr(check.socket, "getaddrinfo", resolve)
    monkeypatch.setenv("RFX_OWN_ADDRESSES", own)
    return check.main([NAME]), capsys.readouterr().out.strip()


@pytest.mark.parametrize("answers, own, code, said", [
    (["203.0.113.9"], "203.0.113.9", 0, f"{NAME} points to this server (203.0.113.9)"),
    (["203.0.113.9", "2001:db8::9"], "203.0.113.9\n2001:0db8::0009", 0, "to this server (203.0.113.9 and 2001:db8::9)"),
    (["203.0.113.9"], "10.0.0.4", 3, f"{NAME} points to 203.0.113.9, but this server's own address is 10.0.0.4."),
    # An old AAAA record beside a right A record: some visitors would land elsewhere, and the certificate may fail.
    (["203.0.113.9", "2001:db8::77"], "203.0.113.9", 3, f"{NAME} points to 2001:db8::77, but"),
    (["203.0.113.9"], "", 4, "own address could not be read"),
    ([], "203.0.113.9", 5, ""),
])
def test_every_address_in_dns_is_compared(monkeypatch, capsys, answers, own, code, said):
    got, printed = run(monkeypatch, capsys, answers, own)
    assert got == code and said in printed and (printed or code == 5)


def test_the_servers_own_addresses(monkeypatch, capsys, tmp_path):
    table = tmp_path / "if_inet6"
    table.write_text("20010db8000000000000000000000009 02 40 00 80     eth0\n"
                     "fd07b51acc6600000000000000000001 05 40 00 80  docker0\n"
                     "fe800000000000000000000000000001 02 40 20 80     eth0\n"
                     "00000000000000000000000000000001 01 80 10 80       lo\n", encoding="ascii")
    monkeypatch.setattr(check, "IPV6_ADDRESSES", table)

    class Socket:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def connect(self, _): pass
        def getsockname(self): return ("203.0.113.9", 40000)

    monkeypatch.setattr(check.socket, "socket", Socket)
    assert check.main(["own"]) == 0
    assert capsys.readouterr().out.split() == ["203.0.113.9", "2001:db8::9"]


def test_a_server_with_no_way_out_has_no_known_address(monkeypatch, capsys, tmp_path):
    def none(*_):
        raise OSError("Network is unreachable")

    monkeypatch.setattr(check.socket, "socket", none)
    monkeypatch.setattr(check, "IPV6_ADDRESSES", tmp_path / "missing")
    assert check.main(["own"]) == 0 and not capsys.readouterr().out.split()
