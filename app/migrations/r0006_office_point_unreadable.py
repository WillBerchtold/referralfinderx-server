"""Revision 0006_office_point_unreadable: an office whose street line cannot be read as a street is not placed, with
the reason `unreadable` ("We could not read this as a street address"; app/street_line.py, docs/map.md).

On PostgreSQL the reason check is replaced; SQLite cannot change a check in place, so the table is rebuilt with its
rows and indexes. Every existing row and point is kept.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0006_office_point_unreadable"


def upgrade(conn: Connection) -> None:
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
