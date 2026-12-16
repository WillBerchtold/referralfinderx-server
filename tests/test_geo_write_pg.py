"""Two writers filing offices in one new town at once make one towns row (real Postgres).

geo_write.find_or_make_town inserts in a savepoint; when a concurrent writer made the same (org_id, geoid) row
first, uq_towns_org_geoid refuses the second, its savepoint is undone and it answers the first writer's row.
Skipped unless RFX_TEST_PG_DSN names a scratch local Postgres (each test builds and drops its own schema).
"""
import pytest

from .geo_rows import WARWICK_RI, load_geo
from .test_unique_clash_races_pg import SKIP, _behind_a_held_row, pg  # noqa: F401  (the fixture, reused)

pytestmark = pytest.mark.pg


@SKIP
def test_a_town_made_at_once_is_made_once_not_500(pg):  # noqa: F811
    from app import geo_write
    from app.models import Organization, Town

    with pg.make() as db:
        load_geo(db)
        org = Organization(name="Synthetic Geo Race", slug="synthetic-geo-race")
        db.add(org)
        db.commit()
        org_id = org.id

    def hold(a):
        a.add(Town(org_id=org_id, name="Warwick", state="RI", county="Kent County", geoid=WARWICK_RI))

    found = _behind_a_held_row(pg, hold, lambda b: geo_write.find_or_make_town(b, org_id, WARWICK_RI).id)
    with pg.make() as db:
        assert [t.id for t in db.query(Town).filter(Town.org_id == org_id).all()] == [found]
