"""An own town (app/geo_filter.py `own_town`) is found by one indexed lookup per spelling, never by comparing a town
row with every Census town: the filter's counts stay quick with thousands of offices in hundreds of own towns.

Invented towns only.
"""
from __future__ import annotations

from sqlalchemy import select, text

from app import geo_filter
from app.models import Town

from .geo_rows import load_geo


def _plan(db, statement) -> str:
    compiled = statement.compile(db.get_bind(), compile_kwargs={"literal_binds": True})
    return " ".join(str(r[-1]) for r in db.execute(text(f"EXPLAIN QUERY PLAN {compiled}")))


def test_own_town_reads_the_census_towns_by_index(db_session, seeded):
    load_geo(db_session, ["4400374300"])  # Warwick, RI
    org = seeded["org"]
    db_session.add_all([Town(org_id=org.id, name="Ownplace Example", state="RI", geoid=None),
                        Town(org_id=org.id, name="warwick", state="RI", geoid=None)])
    db_session.commit()
    query = select(Town.id).where(Town.org_id == org.id, geo_filter.own_town(Town))
    plan = _plan(db_session, query)
    assert "ix_geo_towns_lower_name" in plan and "ix_geo_towns_lower_label" in plan, plan
    own = {db_session.get(Town, i).name for (i,) in db_session.execute(query)}
    # A row a Census town names ("warwick") is a town not placed yet, never an own town.
    assert "Ownplace Example" in own and "warwick" not in own


def test_the_index_is_part_of_the_schema(db_session):
    names = {r[0] for r in db_session.execute(text(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'geo_towns'"))}
    assert {"ix_geo_towns_lower_name", "ix_geo_towns_lower_label"} <= names
