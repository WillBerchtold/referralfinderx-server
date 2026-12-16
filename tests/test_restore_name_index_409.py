"""The name indexes on the two catalog tables a restore rewrites (present on Postgres) answer the route's own 409
(retry message), not main.py's generic one, when a restore race meets them. Postgres-shaped errors (pgcode + constraint)."""
import pytest
from sqlalchemy.exc import IntegrityError

from app.routers import snapshots as snapshots_router

from .conftest import auth_headers
from .test_restore_and_user_integrity_errors import _snapshot

OWNER = auth_headers("owner@example.org")


class _Diag:
    def __init__(self, name):
        self.constraint_name = name


class _PgUnique(Exception):
    pgcode = "23505"

    def __init__(self, name):
        super().__init__(f'duplicate key value violates unique constraint "{name}"')
        self.diag = _Diag(name)


@pytest.mark.parametrize("name", ["uq_specialties_org_name", "uq_subspecialties_org_name"])
def test_a_restore_meeting_a_production_name_index_is_409(client, db_session, seeded, monkeypatch, name):
    snap = _snapshot(db_session, seeded)

    def clash(*_a, **_k):
        raise IntegrityError("INSERT ...", {}, _PgUnique(name))
    monkeypatch.setattr(snapshots_router, "restore_snapshot", clash)
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409, resp.text
    # the route's own retry message, not main.py's generic 23505 backstop ("That already exists.")
    assert resp.json()["detail"] == snapshots_router.RESTORE_CLASH


def test_a_name_index_of_a_table_the_restore_never_writes_gets_only_the_generic_backstop(client, db_session, seeded, monkeypatch):
    snap = _snapshot(db_session, seeded)

    def clash(*_a, **_k):
        # A restore writes regions (areas), so the example is another
        # Postgres-only index of a table it never writes.
        raise IntegrityError("INSERT ...", {}, _PgUnique("uq_organizations_access_code"))
    monkeypatch.setattr(snapshots_router, "restore_snapshot", clash)
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409 and resp.json()["detail"] == "That already exists."
