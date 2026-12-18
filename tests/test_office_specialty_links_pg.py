"""Specialty links on real Postgres: the link search, the catalog
writers with links present and their Undo, office aliases (`ilike`), the
person page, and the composite keys and CASCADE the SQLite suite cannot show.

Fenced like `tests/test_directory_tags_pg.py`: skipped unless
`RFX_TEST_PG_URL` is set; runs only when `db_url_guard.classify_url` answers
`LOCAL_POSTGRES` and fails loudly on `MASTER` or `PRODUCTION`; everything is
built in a throwaway schema (`rfx_hl2b_<hex>`), dropped in a `finally`. It
is not part of the ordinary SQLite suite.
"""
from __future__ import annotations

import os
import secrets

import pytest

from ._schema_template import create_schema

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")

pytestmark = pytest.mark.skipif(
    not RFX_TEST_PG_URL,
    reason="set RFX_TEST_PG_URL to a local Postgres instance to run the specialty-link Postgres checks",
)


@pytest.fixture()
def pg():
    import db_url_guard

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused(
            "RFX_TEST_PG_URL names the master or production; this test refuses to run against either.")
    assert role == db_url_guard.LOCAL_POSTGRES, "RFX_TEST_PG_URL must classify as a local Postgres instance."

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from app.db import Base, get_db
    from app.main import app

    from .test_office_specialty_links import build_data

    schema = f"rfx_hl2b_{secrets.token_hex(4)}"
    base_engine = create_engine(RFX_TEST_PG_URL)
    with base_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = base_engine.execution_options(schema_translate_map={None: schema})
    session = None
    try:
        create_schema(engine)
        session = sessionmaker(bind=engine)()
        data = build_data(session, strays=False)

        def _get_db():
            yield session

        app.dependency_overrides[get_db] = _get_db
        with TestClient(app) as client:
            yield session, data, client
    finally:
        app.dependency_overrides.clear()
        if session is not None:
            session.close()
        engine.dispose()
        with base_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        base_engine.dispose()


def test_composite_keys_refuse_a_cross_organization_link(pg):
    from sqlalchemy.exc import IntegrityError

    from app.models import OfficeSpecialty

    db, data, _ = pg
    db.add(OfficeSpecialty(org_id=data["org_b"].id, office_id=data["offices"]["plain"].id,
                           specialty_id=data["spec_b"]["Oncology"].id))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_one_main_link_per_office_is_enforced(pg):
    from sqlalchemy.exc import IntegrityError

    from app.models import OfficeSpecialty

    db, data, _ = pg
    db.add(OfficeSpecialty(org_id=data["org_a"].id, office_id=data["offices"]["heart_lung"].id,
                           specialty_id=data["ids_a"]["Oncology"], is_main=True, position=2))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_search_reads_the_links_with_org_scoping(pg):
    from .test_office_specialty_links import _search_offices

    _, data, api = pg
    node = _search_offices(api, data, "a_staff", specialty="Oncology")["Fixture Link Only Office"]
    assert (node["match"]["tier"], node["match"]["reason"], node["match"]["label"]) == (0, "main", "Oncology")
    assert set(_search_offices(api, data, "a_staff", specialty="Pulmonology")) == {
        "Fixture Heart and Lung Office", "Fixture Sleep Office"}
    assert set(_search_offices(api, data, "b_staff", specialty="Oncology")) == {"Fixture Org B Office"}
    counts = {r["value"]: r["count"] for r in api.get("/specialties", headers=_h(data, "a_staff")).json()}
    assert counts["Pulmonology"] == 2 and counts["Oncology"] == 1


def _h(data, who):
    from .conftest import auth_headers

    return auth_headers(data["users"][who].email)


def test_catalog_delete_merge_rename_with_links_and_undo(pg):
    from .test_office_specialty_links import _link_names, _search_offices

    db, data, api = pg
    a = data["org_a"].id
    hl, sleep = data["offices"]["heart_lung"].id, data["offices"]["sleep"].id

    resp = api.delete("/specialties/Cardiology", headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, a, hl) == [("Pulmonology", True)]
    assert api.post(f"/snapshots/{resp.json()['change_id']}/restore", headers=_h(data, "a_owner")).status_code == 200
    db.expire_all()
    assert _link_names(db, a, hl) == [("Cardiology", True), ("Pulmonology", False)]

    resp = api.post("/specialties/merge", json={"source_values": ["Sleep Medicine"], "target_value": "Pulmonology"},
                    headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _link_names(db, a, sleep) == [("Pulmonology", True)]
    assert api.post(f"/snapshots/{resp.json()['change_id']}/restore", headers=_h(data, "a_owner")).status_code == 200
    db.expire_all()
    assert _link_names(db, a, sleep) == [("Sleep Medicine", True), ("Pulmonology", False)]

    # A rename takes a standard name only, and
    # "Medical Oncology" is not one (409 "Ask us to add it.") -> "Radiation Oncology".
    resp = api.patch("/specialties/rename", json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(data, "a_steward"))
    assert resp.status_code == 200, resp.text
    assert set(_search_offices(api, data, "a_staff", specialty="Radiation Oncology")) == {"Fixture Link Only Office"}
    assert api.post(f"/snapshots/{resp.json()['change_id']}/restore", headers=_h(data, "a_owner")).status_code == 200
    db.expire_all()
    assert set(_search_offices(api, data, "a_staff", specialty="Oncology")) == {"Fixture Link Only Office"}


def test_old_api_catalog_delete_still_works_through_the_cascade(pg):
    """After a code rollback the old route deletes the catalog row with
    no link handling; the specialty key's CASCADE drops the links."""
    from sqlalchemy import delete

    from app.models import OfficeSpecialty, Specialty

    db, data, _ = pg
    table = Specialty.__table__
    db.execute(delete(table).where(table.c.id == data["ids_a"]["Pulmonology"]))
    db.commit()
    assert db.query(OfficeSpecialty).filter(OfficeSpecialty.specialty_id == data["ids_a"]["Pulmonology"]).count() == 0


def test_alias_found_and_reported_on_postgres(pg):
    from app.models import OfficeAlias

    from .test_office_specialty_links import _search_offices

    db, data, api = pg
    db.add(OfficeAlias(org_id=data["org_a"].id, office_id=data["offices"]["link_only"].id,
                       alias="Fixture Old Clinic Name", kind="clinic_name"))
    db.commit()
    found = _search_offices(api, data, "a_staff", name="old clinic")
    assert found["Fixture Link Only Office"]["matched_alias"] == "Fixture Old Clinic Name"
    assert _search_offices(api, data, "b_staff", name="old clinic") == {}


def test_person_with_two_specialties_on_postgres(pg):
    from app.models import DirectorySource, Provider

    db, data, api = pg
    person = Provider(org_id=data["org_a"].id, full_name="Fixture Lee Two, MD", specialty_id=None)
    db.add(person)
    db.flush()
    for value in ("Pulmonology", "cardiology"):
        db.add(DirectorySource(org_id=data["org_a"].id, provider_id=person.id, field="specialty", value=value,
                               source_url="https://fixture.example/lee", source_class="health-system"))
    db.commit()
    assert api.get(f"/directory/people/{person.id}", headers=_h(data, "a_staff")).json()["specialty"] == \
        "Cardiology, Pulmonology"
