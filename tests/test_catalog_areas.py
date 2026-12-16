"""The clinic's own areas: GET/POST/PATCH/DELETE /catalog/areas.

An area is a regions row plus region_towns rows naming the clinic's towns, chosen by typed id ('town:<geoid>'; the
clinic's towns row is found or made by geoid). Steward and above; the master refuses like every catalog write;
a rename, a new town list and a delete take a snapshot first. Names are trimmed, at most 60 characters and unique in
the clinic ignoring case. Answers carry the typed filter value ('area:<id>'). Synthetic clinic.
"""
import pytest

from app.models import Organization, Region, RegionTown, Snapshot, Town

from .conftest import auth_headers
from .geo_rows import BOSTON_MA, CRANSTON_RI, NARRAGANSETT_RI, PROVIDENCE_RI, WARWICK_RI, load_geo

LITE = auth_headers("lite@example.org")
STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")


@pytest.fixture()
def geo(db_session, seeded):
    load_geo(db_session)
    db_session.commit()
    return seeded


def _create(client, name="South Shore", towns=(WARWICK_RI, CRANSTON_RI), headers=STEWARD):
    return client.post("/catalog/areas", json={"name": name, "towns": [f"town:{g}" for g in towns]},
                       headers=headers)


def test_create_lists_and_answers_typed_ids(client, db_session, geo):
    resp = _create(client)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["id"] == f"area:{body['area_id']}"
    assert body["name"] == "South Shore"
    assert [t["id"] for t in body["towns"]] == [f"town:{CRANSTON_RI}", f"town:{WARWICK_RI}"]   # by label
    assert body["towns"][0] == {"id": f"town:{CRANSTON_RI}", "label": "Cranston", "state": "RI",
                                "county_id": "44007"}
    # The clinic's towns rows were made by geoid; the area holds them.
    org_id = geo["org"].id
    held = {db_session.get(Town, rt.town_id).geoid
            for rt in db_session.query(RegionTown).filter_by(org_id=org_id, region_id=body["area_id"])}
    assert held == {WARWICK_RI, CRANSTON_RI}
    listed = client.get("/catalog/areas", headers=STEWARD).json()
    assert [a["id"] for a in listed] == [body["id"]]


def test_an_existing_town_row_is_reused(client, db_session, geo):
    org_id = geo["org"].id
    db_session.add(Town(org_id=org_id, name="Warwick", state="RI", county="Kent County", geoid=WARWICK_RI))
    db_session.commit()
    assert _create(client).status_code == 201
    assert db_session.query(Town).filter_by(org_id=org_id, geoid=WARWICK_RI).count() == 1


@pytest.mark.parametrize("name", ["south shore", "  SOUTH SHORE  "])
def test_names_are_unique_ignoring_case_and_trimmed(client, geo, name):
    assert _create(client).status_code == 201
    resp = _create(client, name=name)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Another area in this clinic already has that name."


def test_a_name_is_trimmed_and_at_most_60_characters(client, geo):
    assert _create(client, name="  Bay Towns  ").json()["name"] == "Bay Towns"
    assert _create(client, name="x" * 60).status_code == 201
    assert _create(client, name="y" * 61).status_code == 422
    assert _create(client, name="   ").status_code == 422


@pytest.mark.parametrize("towns", [["town:9999999999"], ["Warwick"], ["county:44003"]])
def test_an_unknown_town_is_refused_and_writes_nothing(client, db_session, geo, towns):
    resp = client.post("/catalog/areas", json={"name": "Nowhere", "towns": towns}, headers=STEWARD)
    assert resp.status_code == 400
    db_session.rollback()
    assert db_session.query(Region).filter_by(org_id=geo["org"].id).count() == 0
    assert db_session.query(Town).filter_by(org_id=geo["org"].id).count() == 0


def test_rename_and_replace_towns_take_a_snapshot_first(client, db_session, geo):
    area = _create(client).json()
    before = db_session.query(Snapshot).count()
    resp = client.patch(f"/catalog/areas/{area['area_id']}",
                        json={"name": "Bay", "towns": [f"town:{PROVIDENCE_RI}"]}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Bay"
    assert [t["id"] for t in resp.json()["towns"]] == [f"town:{PROVIDENCE_RI}"]
    assert db_session.query(Snapshot).count() == before + 1
    snap = db_session.query(Snapshot).order_by(Snapshot.id.desc()).first()
    assert snap.action == "edit_area"
    assert {r["town_id"] for r in snap.payload["region_towns"]} == {
        t.id for t in db_session.query(Town).filter(Town.geoid.in_([WARWICK_RI, CRANSTON_RI]))}


def test_rename_onto_another_areas_name_is_refused(client, geo):
    _create(client, name="North")
    south = _create(client, name="South", towns=(BOSTON_MA,)).json()
    resp = client.patch(f"/catalog/areas/{south['area_id']}", json={"name": "NORTH"}, headers=STEWARD)
    assert resp.status_code == 409
    # Its own name in another case is fine.
    assert client.patch(f"/catalog/areas/{south['area_id']}", json={"name": "SOUTH"},
                        headers=STEWARD).status_code == 200


def test_delete_removes_the_area_and_its_towns_but_keeps_the_town_rows(client, db_session, geo):
    area = _create(client).json()
    resp = client.delete(f"/catalog/areas/{area['area_id']}", headers=STEWARD)
    assert resp.status_code == 204
    org_id = geo["org"].id
    assert db_session.query(Region).filter_by(org_id=org_id).count() == 0
    assert db_session.query(RegionTown).filter_by(org_id=org_id).count() == 0
    assert db_session.query(Town).filter_by(org_id=org_id).count() == 2
    assert db_session.query(Snapshot).filter_by(action="delete_area").count() == 1
    assert client.get("/catalog/areas", headers=STEWARD).json() == []


def test_a_name_used_by_a_deleted_area_can_be_used_again(client, geo):
    area = _create(client).json()
    client.delete(f"/catalog/areas/{area['area_id']}", headers=STEWARD)
    assert _create(client, towns=(NARRAGANSETT_RI,)).status_code == 201


@pytest.mark.parametrize("headers", [LITE, STAFF])
def test_below_steward_is_refused_every_route(client, geo, headers):
    area = _create(client).json()
    assert client.get("/catalog/areas", headers=headers).status_code == 403
    assert _create(client, name="Mine", headers=headers).status_code == 403
    assert client.patch(f"/catalog/areas/{area['area_id']}", json={"name": "X"}, headers=headers).status_code == 403
    assert client.delete(f"/catalog/areas/{area['area_id']}", headers=headers).status_code == 403


def test_owner_may_write(client, geo):
    assert _create(client, headers=OWNER).status_code == 201


def test_another_clinics_area_is_not_found(client, db_session, geo):
    other = Organization(name="Synthetic Other", slug="synthetic-other")
    db_session.add(other)
    db_session.flush()
    region = Region(org_id=other.id, name="Theirs")
    db_session.add(region)
    db_session.commit()
    assert client.patch(f"/catalog/areas/{region.id}", json={"name": "Mine"}, headers=STEWARD).status_code == 404
    assert client.delete(f"/catalog/areas/{region.id}", headers=STEWARD).status_code == 404
    assert client.get("/catalog/areas", headers=STEWARD).json() == []


def test_the_master_refuses_area_writes(client, db_session, geo):
    org = db_session.get(Organization, geo["org"].id)
    org.kind = "core"
    db_session.commit()
    resp = _create(client)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "The shared catalog is not edited here."


def test_a_legacy_town_grouping_is_not_listed_as_an_area(client, db_session, geo):
    org_id = geo["org"].id
    legacy = Region(org_id=org_id, name="Kent County")
    db_session.add(legacy)
    db_session.flush()
    db_session.add(Town(org_id=org_id, name="Coventry", state="RI", region_id=legacy.id))
    db_session.commit()
    assert client.get("/catalog/areas", headers=STEWARD).json() == []


# ─── The fuzz seed's shape (tools/api_fuzz_seed.py area_rows): an area at id 0 ─

@pytest.fixture()
def fuzz_area(db_session, seeded):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "tools" / "api_fuzz_seed.py"
    spec = importlib.util.spec_from_file_location("api_fuzz_seed_areas", path)
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    seed.area_rows(db_session, seeded["org"], region_id=0)
    db_session.commit()
    return seeded


def test_the_fuzz_seeds_area_at_id_0_lists_without_a_500(client, fuzz_area):
    resp = client.get("/catalog/areas", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    [area] = resp.json()
    assert area["area_id"] == 0 and len(area["towns"]) == 1


def test_a_patch_with_a_null_name_and_no_towns_keeps_the_name_and_empties_the_area(client, fuzz_area):
    resp = client.patch("/catalog/areas/0", json={"name": None, "towns": []}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Synthetic Reach Area"
    assert resp.json()["towns"] == []


def test_the_fuzz_seeds_area_at_id_0_deletes_without_a_500(client, fuzz_area):
    assert client.delete("/catalog/areas/0", headers=STEWARD).status_code == 204
