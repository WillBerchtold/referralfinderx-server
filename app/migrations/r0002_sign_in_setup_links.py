"""Revision 0002_sign_in_setup_links: the single-use setup links that link an
account to a person's identity at the clinic's own identity system
(`AUTH_PROVIDER=oidc`; app/sign_in_links.py).

One new table and its indexes, from the frozen statements in
`sql/0002_sign_in_setup_links.<dialect>.sql`. On PostgreSQL the table gets
row-level security with no policy and no access for the `anon` and
`authenticated` roles, like every table the baseline builds. Nothing existing
changes, so an installation on Supabase upgrades with no effect on sign-in.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0002_sign_in_setup_links"


def upgrade(conn: Connection) -> None:
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
