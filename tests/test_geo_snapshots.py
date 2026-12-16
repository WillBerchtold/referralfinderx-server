"""Snapshots carry the clinic's areas; a pre-change snapshot is handled.

A new snapshot payload has `payload_version` 2, the clinic's `regions` and `region_towns`, and no
`location_mappings` (nothing writes or reads them any more). Restoring it puts the areas back as they were (names,
towns; areas added since go, areas deleted since return). A snapshot in the older format (no version, with
`location_mappings` rows) restores everything else, ignores its mapping rows and keeps the current areas -- except one
taken before a town mapping was removed, whose only purpose was that mapping: that one is refused in one plain
sentence and nothing changes. Synthetic clinic.
"""
import pytest

from app.models import InsurancePlan, LocationMapping, Region, RegionTown, Snapshot, Town
from app.snapshots import OLD_MAPPING_SNAPSHOT, PAYLOAD_VERSION, create_snapshot

from .conftest import auth_headers
from .geo_rows import BOSTON_MA, CRANSTON_RI, PROVIDENCE_RI, WARWICK_RI, load_geo

OWNER = auth_headers("owner@example.org")
STEWARD = auth_headers("steward@example.org")


@pytest.fixture()
def geo(db_session, seeded):
    load_geo(db_session)
    db_session.commit()
    return seeded


def _area(client, name, towns):
    resp = client.post("/catalog/areas", json={"name": name, "towns": [f"town:{g}" for g in towns]},
                       headers=STEWARD)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _state(db_session, org_id):
    towns = {t.id: t.geoid for t in db_session.query(Town).filter_by(org_id=org_id)}
    out = {}
    for region in db_session.query(Region).filter_by(org_id=org_id, is_active=True):
        out[region.name] = sorted(towns[rt.town_id] for rt in
                                  db_session.query(RegionTown).filter_by(org_id=org_id, region_id=region.id))
    return out


def test_a_new_snapshot_carries_the_areas_and_its_version(client, db_session, geo):
    area = _area(client, "South Shore", (WARWICK_RI, CRANSTON_RI))
    snap = create_snapshot(db_session, geo["org"].id, "test", "")
    assert snap.payload["payload_version"] == PAYLOAD_VERSION == 2
    assert [r["name"] for r in snap.payload["regions"]] == ["South Shore"]
    assert {r["region_id"] for r in snap.payload["region_towns"]} == {area["area_id"]}
    assert len(snap.payload["region_towns"]) == 2
    assert "location_mappings" not in snap.payload


def test_restore_puts_the_areas_back(client, db_session, geo):
    org_id = geo["org"].id
    south = _area(client, "South Shore", (WARWICK_RI, CRANSTON_RI))
    gone = _area(client, "Old Area", (PROVIDENCE_RI,))
    snap = create_snapshot(db_session, org_id, "test", "")
    db_session.commit()
    want = _state(db_session, org_id)

    client.patch(f"/catalog/areas/{south['area_id']}", json={"name": "Renamed", "towns": [f"town:{BOSTON_MA}"]},
                 headers=STEWARD)
    client.delete(f"/catalog/areas/{gone['area_id']}", headers=STEWARD)
    _area(client, "Added Later", (CRANSTON_RI,))
    assert _state(db_session, org_id) != want

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _state(db_session, org_id) == want
    assert db_session.get(Region, gone["area_id"]).name == "Old Area"   # the same id came back


def _old_payload(payload: dict) -> dict:
    old = {k: v for k, v in payload.items() if k not in ("payload_version", "regions", "region_towns")}
    old["location_mappings"] = [{"id": 999001, "town": "Synthetic Hamlet", "region": "Synthetic Shire"}]
    return old


def test_a_pre_change_snapshot_restores_and_ignores_its_mapping_rows(client, db_session, geo):
    org_id = geo["org"].id
    plan = geo["plans"]["Ashcombe Health"]
    snap = create_snapshot(db_session, org_id, "rename_insurance_plan", "")
    snap.payload = _old_payload(snap.payload)
    db_session.commit()
    _area(client, "Kept Area", (WARWICK_RI,))
    plan.name = "Ashcombe Health Renamed"
    db_session.commit()
    mappings_before = sorted(m.town for m in db_session.query(LocationMapping).filter_by(org_id=org_id))
    areas_before = _state(db_session, org_id)

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan.id).name == "Ashcombe Health"
    assert sorted(m.town for m in db_session.query(LocationMapping).filter_by(org_id=org_id)) == mappings_before
    assert _state(db_session, org_id) == areas_before


def test_a_pre_change_mapping_snapshot_is_refused_in_one_plain_sentence(client, db_session, geo):
    org_id = geo["org"].id
    snap = create_snapshot(db_session, org_id, "remove_location_mapping", "")
    snap.payload = _old_payload(snap.payload)
    db_session.commit()
    _area(client, "Kept Area", (WARWICK_RI,))
    before = db_session.query(Snapshot).count()

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409
    assert resp.json()["detail"] == OLD_MAPPING_SNAPSHOT
    assert OLD_MAPPING_SNAPSHOT.count(".") == 1
    db_session.expire_all()
    assert db_session.query(Snapshot).count() == before        # not even the safety snapshot is kept
    assert _state(db_session, org_id) == {"Kept Area": [WARWICK_RI]}


def _prod_name_index(db_session):
    """A deployed Postgres schema's regions carry uq_regions_org_name, which the models do not."""
    from sqlalchemy import text
    db_session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_regions_org_name ON regions (org_id, lower(name))"))
    db_session.commit()


def test_restore_after_two_areas_swapped_names_answers_200(client, db_session, geo):
    _prod_name_index(db_session)
    org_id = geo["org"].id
    a = _area(client, "North", (WARWICK_RI,))
    b = _area(client, "South", (CRANSTON_RI,))
    snap = create_snapshot(db_session, org_id, "test", "")
    db_session.commit()
    want = _state(db_session, org_id)
    for area, name in ((a, "Tmp"), (b, "North"), (a, "South")):
        r = client.patch(f"/catalog/areas/{area['area_id']}", json={"name": name}, headers=STEWARD)
        assert r.status_code == 200, r.text
    assert _state(db_session, org_id) != want

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _state(db_session, org_id) == want
    assert db_session.get(Region, a["area_id"]).name == "North"


def test_restore_refuses_plainly_when_an_old_town_list_keeps_the_name(client, db_session, geo):
    _prod_name_index(db_session)
    org_id = geo["org"].id
    gone = _area(client, "Valley", (WARWICK_RI,))
    _area(client, "Filler", (PROVIDENCE_RI,))    # so the re-added area cannot take the deleted one's id
    snap = create_snapshot(db_session, org_id, "test", "")
    db_session.commit()
    client.delete(f"/catalog/areas/{gone['area_id']}", headers=STEWARD)
    again = _area(client, "Valley", (CRANSTON_RI,))
    town = db_session.query(Town).filter_by(org_id=org_id).first()
    assert again["area_id"] != gone["area_id"]
    town.region_id = again["area_id"]            # a legacy towns.region_id keeps the new row (switched off)
    db_session.commit()

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409, resp.text
    from app.snapshots import AREA_NAME_CLASH
    assert resp.json()["detail"] == AREA_NAME_CLASH
    db_session.expire_all()
    assert db_session.get(Region, again["area_id"]).name == "Valley"   # nothing changed


def test_the_area_swap_never_writes_a_nul_postgres_would_refuse(client, db_session, geo):
    """Postgres refuses a NUL in a text value (psycopg2: ValueError) where SQLite stores it, so the swap's placeholder
    names are checked at the driver: no parameter of the restore carries one."""
    from sqlalchemy import event

    _prod_name_index(db_session)
    org_id = geo["org"].id
    a = _area(client, "North", (WARWICK_RI,))
    b = _area(client, "South", (CRANSTON_RI,))
    snap = create_snapshot(db_session, org_id, "test", "")
    db_session.commit()
    for area, name in ((a, "Tmp"), (b, "North"), (a, "South")):
        assert client.patch(f"/catalog/areas/{area['area_id']}", json={"name": name}, headers=STEWARD).status_code == 200

    sent = []

    def _params(conn, cursor, statement, parameters, context, executemany):
        rows = parameters if executemany else [parameters]
        for row in rows:
            values = row.values() if isinstance(row, dict) else (row or ())
            sent.extend(v for v in values if isinstance(v, str))

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _params)
    try:
        resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    finally:
        event.remove(engine, "before_cursor_execute", _params)
    assert resp.status_code == 200, resp.text
    assert any(v.startswith("restore ") for v in sent)
    assert not [v for v in sent if "\x00" in v]
