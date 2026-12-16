"""Revision 0001_baseline: the whole schema, on an empty database.

Runs the frozen statements in `sql/0001_baseline.<dialect>.sql` (see the
package docstring). They create `schema_migrations` too, so the runner's own
row for this revision lands in the table this revision built.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0001_baseline"


def upgrade(conn: Connection) -> None:
    # Each statement goes to the driver's cursor with no parameters, so a
    # literal `%` (the modulo in a check) is read as written.
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
