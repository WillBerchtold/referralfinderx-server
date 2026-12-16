"""The three tenant tables -- `office_specialties`, `office_aliases`,
`core_matches` -- keep every row inside one organization.

Shape: org_id is NOT NULL, keyed to organizations, and in the primary key or a
unique (org_id, id); every key into another tenant table carries org_id first.

Cross-organization: a link row's organization must equal its office's and its
catalog row's -- the composite foreign keys `(org_id, office_id)` and
`(org_id, specialty_id)` make any other row impossible, on SQLite in the
suite (foreign keys on) and on Postgres as the baseline revision builds them
(skipped unless RFX_TEST_PG_URL is set; a throwaway database, dropped after).
`core_matches.row_id` deliberately has no key: it is never routed
(tests/test_tenant_isolation.py), and no code in this repository writes it
(its writer, the clinic and master merge tool, is no longer here).
"""
from __future__ import annotations

import os

import pytest
from sqlalchemy import ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.exc import IntegrityError

from app.db import Base


NEW_TABLES = ("office_specialties", "office_aliases", "core_matches")


def _table(name):
    return Base.metadata.tables[name]


def _named(table, kind):
    return {c.name: c for c in _table(table).constraints if isinstance(c, kind) and c.name}


@pytest.mark.parametrize("table", NEW_TABLES)
def test_tenant_scoped_shape_org_id_in_every_key(table):
    """org_id NOT NULL, keyed to organizations, in the primary key or a unique
    (org_id, id); every key into another tenant table carries org_id first."""
    mapped = _table(table)
    assert mapped.c.org_id.nullable is False
    fks = _named(table, ForeignKeyConstraint)
    assert any(tuple(fk.column_keys) == ("org_id",) and fk.referred_table.name == "organizations"
               for fk in fks.values()), table
    pk = tuple(c.name for c in mapped.primary_key.columns)
    uniques = [tuple(c.name for c in u.columns) for u in _named(table, UniqueConstraint).values()]
    assert pk[0] == "org_id" or ("org_id", "id") in uniques, table
    for fk in fks.values():
        if fk.referred_table.name != "organizations":
            assert fk.column_keys[0] == "org_id", f"{fk.name} must carry org_id first"
            assert [e.column.name for e in fk.elements][0] == "org_id", fk.name


@pytest.fixture()
def two_orgs(db_session, seeded):
    from app.models import Office, Organization, Specialty

    a = seeded["org"]
    b = Organization(name="Second Synthetic Clinic", slug="second-synthetic")
    db_session.add(b)
    db_session.flush()
    rows = {}
    for key, org in (("a", a), ("b", b)):
        office = Office(org_id=org.id, provider_name=f"{key} office")
        spec = Specialty(org_id=org.id, name=f"{key} Cardiology")
        db_session.add_all([office, spec])
        db_session.flush()
        rows[key] = {"org": org, "office": office, "spec": spec}
    db_session.commit()
    return rows


def _refused(db_session, row):
    db_session.add(row)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_a_link_to_another_orgs_office_is_refused(db_session, two_orgs):
    from app.models import OfficeSpecialty

    a, b = two_orgs["a"], two_orgs["b"]
    _refused(db_session, OfficeSpecialty(org_id=a["org"].id, office_id=b["office"].id,
                                         specialty_id=a["spec"].id))


def test_a_link_to_another_orgs_catalog_row_is_refused(db_session, two_orgs):
    from app.models import OfficeSpecialty

    a, b = two_orgs["a"], two_orgs["b"]
    _refused(db_session, OfficeSpecialty(org_id=a["org"].id, office_id=a["office"].id,
                                         specialty_id=b["spec"].id))


def test_a_link_filed_under_the_other_org_is_refused(db_session, two_orgs):
    from app.models import OfficeSpecialty

    a, b = two_orgs["a"], two_orgs["b"]
    _refused(db_session, OfficeSpecialty(org_id=b["org"].id, office_id=a["office"].id,
                                         specialty_id=a["spec"].id))


def test_an_alias_on_another_orgs_office_is_refused(db_session, two_orgs):
    from app.models import OfficeAlias

    a, b = two_orgs["a"], two_orgs["b"]
    _refused(db_session, OfficeAlias(org_id=a["org"].id, office_id=b["office"].id, alias="Old Name",
                                     kind="clinic_name"))


def test_the_same_org_link_and_alias_are_accepted(db_session, two_orgs):
    from app.models import OfficeAlias, OfficeSpecialty

    a = two_orgs["a"]
    db_session.add(OfficeSpecialty(org_id=a["org"].id, office_id=a["office"].id, specialty_id=a["spec"].id,
                                   is_main=True))
    db_session.add(OfficeAlias(org_id=a["org"].id, office_id=a["office"].id, alias="Old Name",
                               kind="clinic_name"))
    db_session.flush()


# ─── The same on Postgres, on the tables the baseline builds ─────────────────

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")
pg = pytest.mark.skipif(not RFX_TEST_PG_URL, reason="set RFX_TEST_PG_URL to a local Postgres server")


class _Pg:
    """Raw statements and Core inserts on a throwaway database (no Session, so the ORM guard never sees them)."""

    def __init__(self, engine):
        self.engine = engine

    def _raw(self, engine, sql, params=None):
        from sqlalchemy import text
        with engine.begin() as conn:
            return conn.execute(text(sql), params or {})

    def _core_insert(self, engine, table_name, **values):
        from sqlalchemy import insert
        table = Base.metadata.tables[table_name]
        with engine.begin() as conn:
            return conn.execute(insert(table).values(**values).returning(table.c.id)).scalar()


@pytest.fixture()
def migrated():
    """A throwaway database built by the baseline, with two synthetic clinics, each with one office."""
    import secrets

    import db_url_guard
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from app import migrations

    assert db_url_guard.classify_url(RFX_TEST_PG_URL) == db_url_guard.LOCAL_POSTGRES, "local Postgres only"
    admin = create_engine(RFX_TEST_PG_URL, isolation_level="AUTOCOMMIT")
    name = f"rfx_hl_2f_{secrets.token_hex(4)}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(make_url(RFX_TEST_PG_URL).set(database=name))
    try:
        migrations.upgrade(engine)
        ids = {"clinic": "org-clinic", "signed": "org-signed"}
        with engine.begin() as conn:
            for key, label in (("clinic", "Synthetic Health Center"), ("signed", "Synthetic Signed Clinic")):
                conn.execute(text("INSERT INTO organizations (id, name, slug, kind) VALUES (:i, :n, :s, 'tenant')"),
                             {"i": ids[key], "n": label, "s": key})
        helper = _Pg(engine)
        for key in ids:
            helper._core_insert(engine, "offices", org_id=ids[key], provider_name="Synthetic Own Office")
        yield engine, ids, helper
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _pg_refused(t2a, engine, sql, params):
    with pytest.raises(IntegrityError) as info:
        t2a._raw(engine, sql, params)
    assert info.value.orig.pgcode in ("23503", "23514"), info.value.orig.pgcode
    return info.value.orig.pgcode


@pg
def test_postgres_refuses_every_cross_org_link_and_alias(migrated):
    engine, ids, t2a = migrated
    from sqlalchemy import text

    with engine.begin() as conn:
        office = {k: conn.execute(text("SELECT id FROM offices WHERE org_id = :o ORDER BY id LIMIT 1"),
                                  {"o": ids[k]}).scalar_one() for k in ("clinic", "signed")}
    # Core inserts, so the models' column defaults fill the NOT NULL columns.
    spec = {k: t2a._core_insert(engine, "specialties", org_id=ids[k], name="Cardiology")
            for k in ("clinic", "signed")}
    link = ("INSERT INTO office_specialties (org_id, office_id, specialty_id, is_main) "
            "VALUES (:o, :office, :spec, true)")
    alias = ("INSERT INTO office_aliases (org_id, office_id, alias, kind) VALUES (:o, :office, 'Old Name', "
             "'clinic_name')")
    a, b = "clinic", "signed"
    assert _pg_refused(t2a, engine, link, {"o": ids[a], "office": office[b], "spec": spec[a]}) == "23503"
    assert _pg_refused(t2a, engine, link, {"o": ids[a], "office": office[a], "spec": spec[b]}) == "23503"
    assert _pg_refused(t2a, engine, link, {"o": ids[b], "office": office[a], "spec": spec[a]}) == "23503"
    assert _pg_refused(t2a, engine, alias, {"o": ids[a], "office": office[b]}) == "23503"
    # The btrim check exists in Postgres only: a padded or blank alias is refused here.
    assert _pg_refused(t2a, engine, alias.replace("'Old Name'", "' Padded '"),
                       {"o": ids[a], "office": office[a]}) == "23514"
    # Same-organization rows go in.
    t2a._raw(engine, link, {"o": ids[a], "office": office[a], "spec": spec[a]})
    t2a._raw(engine, alias, {"o": ids[a], "office": office[a]})
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM office_specialties")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM office_aliases")).scalar_one() == 1
        rls = dict(conn.execute(text(
            "SELECT relname, relrowsecurity FROM pg_class WHERE relname IN "
            "('office_specialties', 'office_aliases', 'core_matches')")).all())
    assert rls == {"office_specialties": True, "office_aliases": True, "core_matches": True}
