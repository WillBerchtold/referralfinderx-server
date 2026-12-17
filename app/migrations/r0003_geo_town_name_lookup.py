"""Revision 0003_geo_town_name_lookup: two indexes on the Census towns, by name and by label in lower case, so
"which Census town carries this name" is one indexed lookup (app/geo_filter.py: an own town, and an office whose
town is not placed yet). From the frozen statements in `sql/0003_geo_town_name_lookup.<dialect>.sql`. Nothing else
changes; the rows stay as they are.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0003_geo_town_name_lookup"


def upgrade(conn: Connection) -> None:
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
