"""tests/test_no_machine_paths.py: no test or app file names a path on one machine.

The suite runs on a Linux CI runner as well as on a developer's Mac. A path
that exists only on one machine (a virtualenv under a home directory, say)
passes locally and fails in CI. Use sys.executable, Path(__file__)
or tmp_path instead.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# A string literal that starts with a home directory or a Windows user or
# program folder. Attack payloads such as "c:\\Windows\\system.ini" in the
# ZAP tests are data, not paths the suite opens, and stay allowed.
# Case matters for /Users/ (the API has a /users/ route); not for Windows.
MACHINE_PATH = re.compile(r"""["'](/Users/|/home/[a-z]|[A-Za-z]:\\+(?i:users|program files)\\)""")


def test_no_file_names_a_machine_path():
    hits = []
    for folder in ("tests", "app"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if path.name == Path(__file__).name:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if MACHINE_PATH.search(line):
                    hits.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not hits, "paths that exist on one machine only:\n" + "\n".join(hits)


def test_the_pattern_catches_the_line_that_broke_ci():
    assert MACHINE_PATH.search('PY = "/Users/example/.venvs/app/bin/python"')
    assert MACHINE_PATH.search(r'SRC = Path(r"C:\\users\\someone\\data")')
    assert MACHINE_PATH.search(r'PG_BIN = Path(r"C:\Program Files\PostgreSQL\17\bin")')
    assert not MACHINE_PATH.search("PY = sys.executable")
    assert not MACHINE_PATH.search('client.patch(f"/users/{uid}")')
    assert not MACHINE_PATH.search('payloads = ["c:\\\\Windows\\\\system.ini"]')
