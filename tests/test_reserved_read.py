"""The hidden-categories mechanism, with a filled list (tests/fixtures/reserved-categories.json named in
RESERVED_CATEGORIES_FILE): every specialty an office names is hidden -> the office is hidden, including offices a
clinic added itself. The shipped list is empty (tests/test_hidden_categories_default.py).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import reserved_read
from app.models import ChangeRequest, Office, OfficeSpecialty, Specialty, Status
from app.routers.offices import OfficeQuery  # noqa: F401  (import check: the shared filter lives here)

from .conftest import auth_headers

pytestmark = pytest.mark.usefixtures("filled_reserved_list")

STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")


@pytest.fixture()
def clinic(db_session, seeded):
    """The seeded clinic plus offices it added itself: three reserved by
    specialty (printed text, the main specialty id, a printed name the switch
    file maps to a reserved office kind) and one that names a reserved and a
    shown specialty (stays shown)."""
    org_id = seeded["org"].id
    fam = Specialty(org_id=org_id, name="Family Medicine")
    rad = Specialty(org_id=org_id, name="Radiology")
    db_session.add_all([fam, rad])
    db_session.flush()
    rows = {
        "text": Office(org_id=org_id, provider_name="Harbour Primary Care", specialty="Primary Care",
                       location="Waukesha", region="Waukesha County", new_patients=Status.accepted),
        "main": Office(org_id=org_id, provider_name="Harbour Family Practice", specialty="",
                       specialty_id=fam.id, location="Waukesha", region="Waukesha County"),
        "kind": Office(org_id=org_id, provider_name="Harbour Smiles", specialty="Dentistry",
                       location="New Berlin", region="Waukesha County"),
        "mixed": Office(org_id=org_id, provider_name="Harbour Heart Imaging", specialty="Cardiology",
                        location="Waukesha", region="Waukesha County"),
    }
    db_session.add_all(rows.values())
    db_session.flush()
    db_session.add(OfficeSpecialty(org_id=org_id, office_id=rows["mixed"].id, specialty_id=rad.id,
                                   is_main=False, position=1))
    db_session.commit()
    return {"org_id": org_id, "rows": rows, "normal": seeded["offices"]["cardio_pdvc"]}


HIDDEN = ("text", "main", "kind")


def _ids(rows) -> set:
    return {r["id"] for r in rows}


def test_the_marker_is_the_list_the_setting_names():
    names = reserved_read.reserved_names()
    assert {"primary care", "family medicine", "radiology", "dentistry", "general dentistry"} <= names
    assert "cardiology" not in names


def test_switching_a_category_on_in_the_file_shows_it(tmp_path, filled_reserved_list):
    doc = json.loads(filled_reserved_list.read_text(encoding="utf-8"))
    for e in doc["entries"]:
        if e["name"] in ("Primary Care", "general_dentistry"):
            e["reserved"] = False
    names = reserved_read._parse(doc)
    assert "primary care" not in names and "dentistry" not in names and "family medicine" in names


def test_the_office_list_and_groups_hide_them(client, clinic):
    listed = _ids(client.get("/offices", params={"limit": 500}, headers=STAFF).json())
    rows = clinic["rows"]
    assert not listed & {rows[k].id for k in HIDDEN}
    assert rows["mixed"].id in listed and clinic["normal"].id in listed
    groups = client.get("/offices/groups", params={"search": "Harbour"}, headers=STAFF).json()
    names = {s["provider_name"] for g in groups for s in g.get("sites", [])} | {g["provider_name"] for g in groups}
    assert "Harbour Primary Care" not in names and "Harbour Smiles" not in names
    assert "Harbour Heart Imaging" in names


def test_a_saved_search_run_by_name_finds_nothing(client, clinic):
    for name in ("Harbour Primary Care", "Harbour Smiles", "Harbour Family Practice"):
        assert client.get("/offices", params={"name": name}, headers=STAFF).json() == []
        resp = client.get("/directory/search", params={"name": name}, headers=STAFF)
        assert resp.status_code == 200 and resp.headers["X-Total-Site-Count"] == "0"


def test_the_directory_search_counts_them_out(client, clinic):
    resp = client.get("/directory/search", params={"limit": 200}, headers=STAFF)
    assert resp.status_code == 200
    # The seeded two, plus the mixed office: the three reserved ones are out.
    assert resp.headers["X-Total-Site-Count"] == "3"
    assert "Harbour Primary Care" not in resp.text and "Harbour Smiles" not in resp.text


def test_the_filter_counts_count_them_out(client, db_session, clinic):
    before = client.get("/directory/filter-counts", headers=STAFF).json()
    assert "Primary Care" not in json.dumps(before)  # no option from a hidden office's own text
    office = clinic["rows"]["text"]
    db_session.delete(office)
    db_session.commit()
    assert client.get("/directory/filter-counts", headers=STAFF).json() == before
    options = {o["value"] for o in client.get("/specialties", headers=STAFF).json()}
    assert "Primary Care" not in options


def test_the_export_is_the_list_and_carries_none(client, clinic):
    """The CSV export is built by the app from GET /offices (no server export
    of offices exists); the largest page carries no reserved row."""
    text = client.get("/offices", params={"limit": 1000, "include_closed": "true"}, headers=STAFF).text
    for name in ("Harbour Primary Care", "Harbour Smiles", "Harbour Family Practice"):
        assert name not in text


@pytest.mark.parametrize("key", HIDDEN)
def test_by_id_it_answers_like_a_missing_office(client, clinic, key):
    oid = clinic["rows"][key].id
    for path, headers in ((f"/offices/{oid}", STAFF), (f"/directory/offices/{oid}", STAFF),
                          (f"/offices/{oid}/history", STEWARD), (f"/notes/{oid}", STAFF)):
        resp = client.get(path, headers=headers)
        assert resp.status_code == 404, (path, resp.text)
        assert clinic["rows"][key].provider_name not in resp.text
    missing = client.get("/offices/999999", headers=STAFF)
    assert client.get(f"/offices/{oid}", headers=STAFF).json() == missing.json()
    assert client.post(f"/offices/{oid}/verify", headers=STAFF).status_code == 404
    assert client.patch(f"/offices/{oid}", json={"phone": "262-555-0199"}, headers=STEWARD).status_code == 404
    assert client.post(f"/notes/{oid}", json={"text": "probe"}, headers=STAFF).status_code == 404
    resp = client.post("/change-requests", json={"change_type": "update", "office_id": oid,
                                                  "payload": {"phone": "262-555-0198"}}, headers=STAFF)
    assert resp.status_code == 404


def test_a_normal_office_is_unaffected(client, clinic):
    for key in ("mixed",):
        oid = clinic["rows"][key].id
        assert client.get(f"/offices/{oid}", headers=STAFF).status_code == 200
        assert client.get(f"/directory/offices/{oid}", headers=STAFF).status_code == 200
    normal = clinic["normal"].id
    assert client.get(f"/offices/{normal}", headers=STAFF).status_code == 200
    assert client.get(f"/offices/{normal}/history", headers=STEWARD).status_code == 200


def test_the_worklists_leave_them_out(client, clinic):
    body = client.get("/quality/worklists", headers=STEWARD).json()
    text = json.dumps(body)
    for name in ("Harbour Primary Care", "Harbour Smiles", "Harbour Family Practice"):
        assert name not in text


def test_the_master_engine_path_does_not_use_it():
    root = Path(__file__).resolve().parent.parent
    for name in ("backfill_specialty_links.py",):
        src = (root / "tools" / name).read_text(encoding="utf-8")
        assert "reserved_read" not in src, name


def test_the_rows_are_still_there(db_session, clinic):
    """Hidden, not deleted: the rows stay."""
    for key in HIDDEN:
        assert db_session.get(Office, clinic["rows"][key].id) is not None
    assert db_session.query(ChangeRequest).count() == 0


def test_the_quality_report_leaves_them_out(client, clinic):
    text = client.get("/quality-report", headers=STEWARD).text
    for name in ("Harbour Primary Care", "Harbour Smiles", "Harbour Family Practice", "Primary Care", "Dentistry"):
        assert name not in text


# ---------------------------------------------------------------------------
# The catalog reads.
# ---------------------------------------------------------------------------


def test_a_reserved_name_the_clinic_keeps_is_no_pick_and_no_count(client, clinic):
    """Family Medicine and Radiology are in the clinic's own catalog
    (the fixture's Specialty rows): neither is offered, with or without a
    count; the shown Cardiology option still is."""
    options = {o["value"]: o for o in client.get("/specialties", headers=STAFF).json()}
    assert "Family Medicine" not in options and "Radiology" not in options and "Dentistry" not in options
    assert "Cardiology" in options
    counts = client.get("/directory/filter-counts", headers=STAFF).json()
    assert not {"Family Medicine", "Radiology", "Primary Care", "Dentistry"} & {r["value"] for r in counts["specialties"]}


def test_catalog_upkeep_still_lists_them_marked_reserved(client, clinic):
    """Advanced and up may ask for the reserved names, so one kept by mistake
    can still be found and removed; each is count 0 and reserved."""
    rows = client.get("/specialties", params={"include_reserved": "true"}, headers=STEWARD).json()
    by = {r["value"]: r for r in rows}
    for name in ("Family Medicine", "Radiology", "Primary Care", "Dentistry"):
        assert by[name]["reserved"] is True and by[name]["count"] == 0, name
    assert by["Cardiology"]["reserved"] is False and by["Cardiology"]["count"] >= 1
    refused = client.get("/specialties", params={"include_reserved": "true"}, headers=STAFF)
    assert refused.status_code == 403


def test_the_affected_previews_never_name_a_hidden_office(client, db_session, clinic):
    rows = clinic["rows"]
    rows["text"].subspecialty = "Sleep"
    rows["mixed"].subspecialty = "Sleep"
    db_session.commit()
    body = client.get("/specialties/Primary Care/affected", headers=STEWARD).json()
    assert body["count"] == 0 and body["offices"] == []
    sub = client.get("/subspecialties/Sleep/affected", headers=STEWARD).json()
    assert {o["provider_name"] for o in sub["offices"]} == {"Harbour Heart Imaging"}
    listed = {o["value"]: o["count"] for o in client.get("/subspecialties", headers=STAFF).json()}
    assert listed["Sleep"] == 1
    search = {o["value"]: o["count"] for o in client.get("/subspecialties", params={"scope": "search"},
                                                         headers=STAFF).json()}
    assert search["Sleep"] == 1


# ---------------------------------------------------------------------------
# A name hidden offices carry cannot be removed.
# ---------------------------------------------------------------------------


def _hidden_state(db_session, clinic):
    db_session.expire_all()
    rows = clinic["rows"]
    return {k: (db_session.get(Office, rows[k].id).specialty, db_session.get(Office, rows[k].id).specialty_id,
                reserved_read.is_hidden(db_session, clinic["org_id"], rows[k].id)) for k in HIDDEN}


@pytest.mark.parametrize("method,path,body,name,n", [
    ("DELETE", "/specialties/Primary Care", None, "Primary Care", 1),
    ("DELETE", "/specialties/Family Medicine", None, "Family Medicine", 1),
    ("PATCH", "/specialties/rename", {"old_value": "Family Medicine", "new_value": "Family Care"},
     "Family Medicine", 1),
    ("PATCH", "/specialties/rename", {"old_value": "Dentistry", "new_value": "Dental"}, "Dentistry", 1),
    ("POST", "/specialties/merge", {"source_values": ["Primary Care"], "target_value": "Cardiology"},
     "Primary Care", 1),
])
def test_removing_a_name_hidden_offices_carry_is_refused(client, db_session, clinic, method, path, body, name, n):
    before = _hidden_state(db_session, clinic)
    resp = client.request(method, path, json=body, headers=STEWARD)
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail == (f"{n} office still uses {name!r}, and they are hidden because it is a reserved category. "
                      "The name stays as it is so they stay hidden.")
    for office in clinic["rows"].values():
        assert office.provider_name not in resp.text
    after = _hidden_state(db_session, clinic)
    assert after == before and all(hidden for (_t, _s, hidden) in after.values())


def test_a_name_no_hidden_office_carries_deletes_as_today(client, db_session, clinic):
    """Radiology is reserved, but its only office (the mixed one) is shown:
    deleting it works as before, and no hidden office comes back."""
    before = _hidden_state(db_session, clinic)
    resp = client.delete("/specialties/Radiology", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert client.post("/specialties", json={"value": "Orthopedics"}, headers=STEWARD).status_code == 201
    assert client.delete("/specialties/Orthopedics", headers=STEWARD).status_code == 200
    assert _hidden_state(db_session, clinic) == before
    listed = _ids(client.get("/offices", params={"limit": 500}, headers=STAFF).json())
    assert not listed & {clinic["rows"][k].id for k in HIDDEN}
    assert clinic["rows"]["mixed"].id in listed
