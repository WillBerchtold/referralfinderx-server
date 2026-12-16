"""Every function the API's scripts create pins its search_path.

A trigger function without `SET search_path` resolves names through the caller's path, so a schema placed ahead of
`public` could swap the table or function it reads (the database host's advisor lists it as "function search path
mutable"). Every CREATE FUNCTION in the API's own scripts must carry `SET search_path = ...` in its header, before
the body. Scans the scripts as text: a new script is covered without being listed here.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {".venv", "tests", "node_modules", ".git", "__pycache__"}
CREATE = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([\w.{}]+)\s*\(", re.I)
BODY = re.compile(r"\bAS\s+\$\w*\$", re.I)
PINNED = re.compile(r"\bSET\s+search_path\s*(?:=|TO)\s*(?:public\s*,\s*pg_temp|'')", re.I)


def _scripts():
    for path in [*ROOT.rglob("*.py"), *ROOT.rglob("*.sql")]:
        rel = path.relative_to(ROOT)
        if SKIP & set(rel.parts):
            continue
        yield rel, path.read_text(encoding="utf-8")


def _functions():
    for rel, text in _scripts():
        for m in CREATE.finditer(text):
            body = BODY.search(text, m.end())
            if body is None:  # a docstring mention ("CREATE OR REPLACE FUNCTION) and"), not SQL
                continue
            yield f"{rel}:{text.count(chr(10), 0, m.start()) + 1} {m.group(1)}", text[m.start():body.start()]


def test_the_scan_reads_the_schema_revisions_and_catches_a_loose_function():
    """The scan covers the frozen revision files (app/migrations/sql), and a function without a pinned
    search_path in one is caught."""
    rels = {str(rel) for rel, _ in _scripts()}
    assert "app/migrations/sql/0001_baseline.postgresql.sql" in rels
    loose = "CREATE OR REPLACE FUNCTION public.f() RETURNS trigger LANGUAGE plpgsql AS $fn$ BEGIN END $fn$;"
    pinned = ("CREATE OR REPLACE FUNCTION public.g() RETURNS trigger LANGUAGE plpgsql "
              "SET search_path = public, pg_temp AS $fn$ BEGIN END $fn$;")
    text = loose + "\n" + pinned
    found = []
    for m in CREATE.finditer(text):
        body = BODY.search(text, m.end())
        found.append((m.group(1), bool(PINNED.search(text[m.start():body.start()]))))
    assert found == [("public.f", False), ("public.g", True)]


def test_every_function_pins_search_path():
    loose = [name for name, header in _functions() if not PINNED.search(header)]
    assert loose == [], f"CREATE FUNCTION without SET search_path = public, pg_temp: {loose}"


