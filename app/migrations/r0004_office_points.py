"""Revision 0004_office_points: where each office's map point came from and how its address lookup stands
(`office_points`), and each organization's map switch as a Master turned it in the app (`map_lookups`)
(app/map_places.py, docs/map.md).

Two new tables and their indexes, from the frozen statements in `sql/0004_office_points.<dialect>.sql`. On
PostgreSQL each gets row-level security with no policy and no access for the `anon` and `authenticated` roles, like
every table the baseline builds. Nothing existing changes: every office keeps its point, and no address is looked up
until a Master turns the map on.
"""
from __future__ import annotations

from sqlalchemy.engine import Connection

from . import baseline_sql

REVISION = "0004_office_points"


def upgrade(conn: Connection) -> None:
    cursor = conn.connection.cursor()
    try:
        for statement in baseline_sql(conn.dialect.name, REVISION):
            cursor.execute(statement)
    finally:
        cursor.close()
