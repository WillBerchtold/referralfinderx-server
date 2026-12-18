"""A bare postgresql:// URL keeps using psycopg2 (the only Postgres driver in
requirements.lock) under SQLAlchemy 2.1, whose own default for it is psycopg 3.
Each entry point is checked in a fresh interpreter so no earlier import helps."""
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent

PROBE = (
    "from sqlalchemy import create_engine;"
    "print(create_engine('postgresql://u:p@127.0.0.1:1/x').dialect.driver)"
)


def _driver_after(import_line: str) -> str:
    out = subprocess.run(
        [sys.executable, "-c", f"{import_line};{PROBE}"],
        cwd=BACKEND, capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_app_package_keeps_bare_postgresql_on_psycopg2():
    assert _driver_after("import app") == "psycopg2"


def test_db_url_guard_keeps_bare_postgresql_on_psycopg2():
    assert _driver_after("import sys; sys.path.insert(0, 'tools'); import db_url_guard") == "psycopg2"


def test_explicit_driver_names_still_win():
    out = subprocess.run(
        [sys.executable, "-c",
         "import app;from sqlalchemy import create_engine;"
         "print(create_engine('postgresql+psycopg2://u:p@127.0.0.1:1/x').dialect.driver)"],
        cwd=BACKEND, capture_output=True, text=True, timeout=60,
    )
    assert out.stdout.strip() == "psycopg2", out.stderr
