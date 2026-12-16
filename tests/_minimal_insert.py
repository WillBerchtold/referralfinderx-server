"""`minimal_insert`: one row of any table, every required column filled with fictional filler."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import MetaData, Table, insert


def minimal_insert(conn, table_name, **values):
    """One row of `table_name` with every required column filled from its reflected type (fictional filler),
    `values` winning; works on SQLite and Postgres whatever columns a table has."""
    table = Table(table_name, MetaData(), autoload_with=conn)
    row = dict(values)
    for col in table.columns:
        if col.name in row or col.nullable or col.server_default is not None or col.default is not None:
            continue
        if col.primary_key and col.autoincrement is True:
            continue
        kind = col.type
        py = getattr(kind, "python_type", str)
        if getattr(kind, "enums", None):
            row[col.name] = kind.enums[0]
        elif py is bool:
            row[col.name] = False
        elif py is int:
            row[col.name] = 1
        elif py is datetime:
            row[col.name] = datetime.now(timezone.utc)
        elif py in (dict, list):
            row[col.name] = {} if py is dict else []
        elif py is str:
            row[col.name] = "x"
        else:
            row[col.name] = None
    conn.execute(insert(table).values(**row))
