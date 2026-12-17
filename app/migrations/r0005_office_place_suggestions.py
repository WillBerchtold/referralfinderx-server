"""Revision 0005_office_place_suggestions: a person may place an office on the map (app/map_places.py, docs/map.md).

`office_points` gains the Census Bureau's closest match kept as a suggestion (`suggest_address`, `suggest_lat`,
`suggest_lon`), `check_place` (a person's point whose office's address changed since) and `undo_state` (the row
before a person's last change), and two more reasons: `zip_differs` and `removed`. On PostgreSQL the columns are
added and the reason check replaced; SQLite cannot change a check in place, so the table is rebuilt with its rows
and indexes. Every existing row and point is kept.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0005_office_place_suggestions"


def upgrade(conn: Connection) -> None:
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
