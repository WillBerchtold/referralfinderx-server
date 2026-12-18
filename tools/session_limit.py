"""Switch one clinic's session limit off or back on.

The limit (one computer and one phone per person, app/user_sessions.py) is on for every organization. An
administrator runs this only when a clinic must be let off it, for instance during onboarding; sessions are still
recorded either way. No route or screen writes it.

    python3 tools/session_limit.py --org <org-id-or-slug> --off --db-url URL              # dry run: says what it would set
    python3 tools/session_limit.py --org <org-id-or-slug> --off --db-url URL --execute
    python3 tools/session_limit.py --org <org-id-or-slug> --on --target-db-var DATABASE_URL --target-production --execute

The database is named by `resolve_database_url` below: a local URL, or a
remote one only through `--target-db-var`; the master is refused; production needs `--target-production`. Nothing
here prints a URL. A run that would change nothing says so. Undo: the same command with the other switch.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from sqlalchemy import create_engine, text  # noqa: E402

import db_url_guard as _guard  # noqa: E402


class Refused(Exception):
    """A guard said no. Nothing was written."""


# ------------------------------------------------------- database resolution

def _label_for_role(role: str) -> str:
    return {
        _guard.SQLITE: "a sqlite file",
        _guard.LOCAL_POSTGRES: "a local Postgres",
        _guard.MASTER: "the master project",
        _guard.PRODUCTION: "PRODUCTION, the live database",
    }.get(role, "unknown")


def resolve_database_url(*, db_url: str | None, target_db_var: str | None,
                         target_production: bool) -> tuple[str, str]:
    """(resolved url, role label). Raises Refused before any connection."""
    if target_db_var:
        raw = os.environ.get(target_db_var, "")
        if not raw:
            raise Refused(f"Refusing: env var {target_db_var} is not set in this process.")
        try:
            role = _guard.classify_url(raw)
        except _guard.DbUrlRefused as exc:
            raise Refused(str(exc) if str(exc).startswith("Refusing") else f"Refusing: {exc}") from None
        if role == _guard.MASTER:
            raise Refused("Refusing: the master is never a target of this script.")
        if role == _guard.PRODUCTION and not target_production:
            raise Refused("Refusing: the target is production. Pass --target-production to confirm.")
        if target_production and role != _guard.PRODUCTION:
            raise Refused("Refusing: --target-production was given but the target is not production.")
        return raw, _label_for_role(role)
    raw = db_url or os.environ.get("DATABASE_URL", "")
    if not raw:
        raise Refused("Refusing: no database named (pass --db-url or export DATABASE_URL).")
    try:
        role = _guard.classify_url(raw)
    except _guard.DbUrlRefused as exc:
        raise Refused(str(exc) if str(exc).startswith("Refusing") else f"Refusing: {exc}") from None
    if role not in (_guard.SQLITE, _guard.LOCAL_POSTGRES):
        raise Refused(
            "Refusing: without --target-db-var this script only writes to "
            f"127.0.0.1/localhost or sqlite (got {_label_for_role(role)}).")
    return raw, _label_for_role(role)


def run(argv=None, out=print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", required=True)
    switch = parser.add_mutually_exclusive_group(required=True)
    switch.add_argument("--off", action="store_true")
    switch.add_argument("--on", action="store_true")
    parser.add_argument("--db-url")
    parser.add_argument("--target-db-var")
    parser.add_argument("--target-production", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    want = bool(args.on)
    try:
        url, label = resolve_database_url(db_url=args.db_url, target_db_var=args.target_db_var,
                                          target_production=args.target_production)
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                row = conn.execute(text("SELECT id, name, session_limit FROM organizations WHERE id = :o OR slug = :o"),
                                   {"o": args.org}).first()
                if row is None:
                    raise Refused("Refusing: no organization with that id or slug.")
                words = "on" if want else "off"
                if bool(row.session_limit) == want:
                    out(f"{row.name}: the session limit is already {words}. Nothing to do.")
                    return 0
                if not args.execute:
                    out(f"Dry run on {label}: would switch the session limit {words} for {row.name}. Nothing changed.")
                    return 0
                conn.execute(text("UPDATE organizations SET session_limit = :v WHERE id = :id"),
                             {"v": want, "id": row.id})
                out(f"Switched the session limit {words} for {row.name} on {label}.")
        finally:
            engine.dispose()
    except Refused as refusal:
        out(str(refusal))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
