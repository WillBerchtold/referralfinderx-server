"""A blank new_patients / pedi / spanish (a database NULL) reads as "unknown" on every response.

A re-filing tool once inserted offices without those three columns, so the master held NULLs and `GET /offices`
answered 500 (the response model declares them required). Writes are unchanged: only the read
side is pinned here. Fictional fixture data only.
"""
import pytest
from sqlalchemy import text

from app.directory_schemas import OfficeNode, PlaceOfficeOut
from app.models import Office
from app.schemas import OfficeOut

from .conftest import auth_headers

STAFF = "staff@example.org"


def _blank_office(db_session, seeded, name="Blanks Cardiology"):
    """An office whose three status columns hold a literal NULL, the way the
    a raw INSERT left them (the ORM and the column default would fill
    them, so the NULLs are forced with SQL)."""
    office = Office(org_id=seeded["org"].id, provider_name=name, specialty="Cardiology",
                    location="Waukesha", region="Waukesha County")
    db_session.add(office)
    db_session.commit()
    db_session.execute(text("UPDATE offices SET new_patients = NULL, pedi = NULL, spanish = NULL "
                            "WHERE id = :i"), {"i": office.id})
    db_session.commit()
    row = db_session.execute(text("SELECT new_patients, pedi, spanish FROM offices WHERE id = :i"),
                             {"i": office.id}).one()
    assert tuple(row) == (None, None, None)
    db_session.expire_all()
    return office.id


def _tree_nodes(entries):
    nodes = []
    for e in entries:
        for place in e["places"]:
            nodes += place["offices"]
        nodes += e.get("offices", [])
        if e["office"]:
            nodes.append(e["office"])
    return nodes


def test_get_offices_list_answers_200_with_unknown(client, db_session, seeded):
    oid = _blank_office(db_session, seeded)
    resp = client.get("/offices", headers=auth_headers(STAFF))
    assert resp.status_code == 200, resp.text
    row = next(o for o in resp.json() if o["id"] == oid)
    assert (row["new_patients"], row["pedi"], row["spanish"]) == ("unknown", "unknown", "unknown")
    # The other offices in the same list are untouched.
    others = [o for o in resp.json() if o["id"] != oid]
    assert others and all(o["pedi"] in ("accepted", "declined") for o in others)


def test_get_one_office_answers_200_with_unknown(client, db_session, seeded):
    oid = _blank_office(db_session, seeded)
    resp = client.get(f"/offices/{oid}", headers=auth_headers(STAFF))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["new_patients"], body["pedi"], body["spanish"]) == ("unknown", "unknown", "unknown")


def test_closed_list_answers_200_with_unknown(client, db_session, seeded):
    oid = _blank_office(db_session, seeded, name="Blanks Closed")
    db_session.execute(text("UPDATE offices SET is_closed = 1 WHERE id = :i"), {"i": oid})
    db_session.commit()
    resp = client.get("/offices/closed", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200, resp.text
    row = next(o for o in resp.json() if o["id"] == oid)
    assert (row["new_patients"], row["pedi"], row["spanish"]) == ("unknown", "unknown", "unknown")


def test_group_row_answers_200_and_sites_say_unknown(client, db_session, seeded):
    oid = _blank_office(db_session, seeded, name="Blanks Group")
    resp = client.get("/offices/groups", params={"name": "Blanks Group"}, headers=auth_headers(STAFF))
    assert resp.status_code == 200, resp.text
    group = resp.json()[0]
    assert (group["new_patients"], group["pedi"], group["spanish"]) == ("unknown", "unknown", "unknown")
    site = next(s for s in group["sites"] if s["id"] == oid)
    assert (site["new_patients"], site["pedi"], site["spanish"]) == ("unknown", "unknown", "unknown")


def test_directory_search_answers_200_with_unknown(client, db_session, seeded):
    oid = _blank_office(db_session, seeded, name="Blanks Directory")
    resp = client.get("/directory/search", params={"name": "Blanks Directory", "limit": 200},
                      headers=auth_headers(STAFF))
    assert resp.status_code == 200, resp.text
    node = next(n for n in _tree_nodes(resp.json()) if n["id"] == oid)
    assert node["new_patients"] == "unknown"


def test_the_shared_type_reads_null_as_unknown_everywhere():
    base = dict(id=1, provider_name="X", specialty="", subspecialty="", location="", region="",
                phone="", fax="", booking_delay="", notes="", is_closed=False)
    out = OfficeOut(**base, new_patients=None, pedi=None, spanish=None,
                    insurance={"Ashcombe Health": None, "Tarnwell Health": "accepted"})
    assert (out.new_patients.value, out.pedi.value, out.spanish.value) == ("unknown",) * 3
    assert {k: v.value for k, v in out.insurance.items()} == {"Ashcombe Health": "unknown", "Tarnwell Health": "accepted"}
    # The optional response nodes: NULL reads unknown; an absent key keeps null.
    assert OfficeNode(id=1, name="X", new_patients=None).new_patients.value == "unknown"
    assert PlaceOfficeOut(id=1, name="X", new_patients=None).new_patients.value == "unknown"
    assert OfficeNode(id=1, name="X").new_patients is None
    assert PlaceOfficeOut(id=1, name="X").new_patients is None


def test_requests_are_unchanged_null_still_means_leave_as_is():
    from app.schemas import OfficeUpdate

    update = OfficeUpdate(new_patients=None)
    assert update.new_patients is None
    assert OfficeUpdate().model_dump(exclude_unset=True) == {}
    assert OfficeUpdate(pedi="accepted").pedi.value == "accepted"
    with pytest.raises(Exception):
        OfficeUpdate(pedi="maybe")


def _blank_fixture_office(db_session, office):
    db_session.execute(text("UPDATE offices SET new_patients = NULL, pedi = NULL, spanish = NULL "
                            "WHERE id = :i"), {"i": office.id})
    db_session.commit()
    db_session.expire_all()


def test_place_and_group_records_answer_200_with_unknown(db_session, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth import require_verified_user
    from app.db import get_db
    from app.routers import directory as directory_router

    from . import directory_fixture

    data = directory_fixture.build(db_session)
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(directory_router.router)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[require_verified_user] = lambda: data["user_a"]
    client = TestClient(app)
    facility_id = data["facilities_a"]["building"].id
    group_id = data["group_a"].id
    placed = db_session.query(Office).filter(Office.facility_id == facility_id).all()
    assert placed
    for office in placed:
        _blank_fixture_office(db_session, office)
    resp = client.get(f"/directory/places/{facility_id}")
    assert resp.status_code == 200, resp.text
    offices = resp.json()["offices"]
    assert {o["id"] for o in offices} == {o.id for o in placed}
    assert all(o["new_patients"] == "unknown" for o in offices)
    resp = client.get(f"/directory/groups/{group_id}")
    assert resp.status_code == 200, resp.text
