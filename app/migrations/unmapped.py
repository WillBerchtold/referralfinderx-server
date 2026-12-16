"""Tables in the schema that no model maps, on purpose.

`geocode_cache` holds points by normalized address for the geocoding job
only: `key` (the normalized address), the point, and how the match went. No
route reads it, and having no model keeps it off every ORM read path. The
baseline creates it with the rest of the schema; `tests/test_migrations.py`
checks it against this definition.
"""
from __future__ import annotations

from sqlalchemy import CheckConstraint, Column, DateTime, Float, MetaData, Table, Text, func, text

metadata = MetaData()

GEOCODE_STATUSES = ("matched", "no_match", "rejected")

geocode_cache = Table(
    "geocode_cache",
    metadata,
    Column("key", Text, primary_key=True),
    Column("lat", Float),
    Column("lon", Float),
    Column("match_status", Text, nullable=False),
    Column("match_reason", Text, nullable=False, server_default=text("''")),
    Column("matched_line", Text, nullable=False, server_default=text("''")),
    Column("checked_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("match_status IN (" + ", ".join(f"'{s}'" for s in GEOCODE_STATUSES) + ")",
                    name="ck_geocode_cache_status"),
    CheckConstraint("(lat IS NULL) = (lon IS NULL) "
                    "AND (lat IS NULL OR (lat >= -90 AND lat <= 90 AND lon >= -180 AND lon <= 180))",
                    name="ck_geocode_cache_point"),
    CheckConstraint("match_status <> 'matched' OR lat IS NOT NULL", name="ck_geocode_cache_matched_has_point"),
)
