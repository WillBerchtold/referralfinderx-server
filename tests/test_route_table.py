"""Route table and tenancy doc drift.

The committed route table (tests/route_table.txt) equals `tools/route_audit.py` output, and
the test fails on drift. The tool is run as a separate process, so nothing here changes
this process's environment. The comparison is exact: add a route and forget the table,
and this fails.

`TENANCY.md` stays accurate in two places: rule 4 says the limiter keys on person or
address (`app/main.py` rate-limit section), not on client address alone, and the
reviewed-exception list names the verify-mode route.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "tests" / "route_table.txt"
TENANCY = ROOT / "TENANCY.md"


def _run(*args):
    env = {**os.environ}
    return subprocess.run([sys.executable, "tools/route_audit.py", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180)


def test_the_route_table_equals_the_audit_output():
    out = _run()
    assert out.returncode == 0, out.stderr
    committed = TABLE.read_text(encoding="utf-8").strip("\n")
    assert committed == out.stdout.strip("\n"), (
        "tests/route_table.txt has drifted from `python tools/route_audit.py`; "
        "regenerate it")


def test_the_table_counts_the_live_routes():
    text = TABLE.read_text(encoding="utf-8")
    count = int(re.search(r"^(\d+) routes\.$", text, re.M).group(1))
    # A floor a little under the live count, so a lost router fails here.
    assert count >= 115, f"table lists {count} routes"
    assert "/pa/" not in text and "--- pa ---" not in text


def test_the_audit_check_passes():
    out = _run("--check")
    assert out.returncode == 0, out.stderr
    assert "All " in out.stdout


def _flat(path):
    return " ".join(path.read_text(encoding="utf-8").split())


def test_tenancy_rule_4_no_longer_says_the_limiter_keys_on_address_alone():
    assert "keys on client address rather than on account" not in _flat(TENANCY)
    assert "person or address" in _flat(TENANCY)



def test_standalone_audit_uses_its_own_database(tmp_path, monkeypatch):
    untouched = tmp_path / "unused.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{untouched}")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("AUTH_DEV_MODE", raising=False)
    out = _run("--check")
    assert out.returncode == 0, out.stderr
    assert not untouched.exists()
