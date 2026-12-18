"""An office save that adds catalog rows never interleaves an Undo.

An office create, a direct edit, a change-request approval and the onboarding list match all resolve the typed
specialty and subspecialty through `normalize_office`, which keys or creates the clinic's catalog rows (and their
tags). A restore deletes and recreates those rows, so a save that had read a row the restore then deleted could
answer 500 (its key UPDATE matched nothing, or its office pointed at a row that was gone). A save naming a specialty
or subspecialty now takes the clinic's list lock (`snapshots.lock_clinic_list`, the restore's) before any office
read or office row lock (`lock_rows`), the order a restore takes them in, so the two run one after the other. A
save naming neither never reaches the catalog and never waits on the lock.

On SQLite the lock is a no-op (one writer): these tests prove the order of the calls. Fictional fixture data only.
"""
from app import snapshots, touch

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")


def _record(monkeypatch, calls, row_lock_module=None):
    real_lock, real_core = snapshots.lock_clinic_list, touch.refuse_core_write
    monkeypatch.setattr(snapshots, "lock_clinic_list",
                        lambda db, org_id: (calls.append(("lock", org_id)), real_lock(db, org_id))[1])
    monkeypatch.setattr(touch, "refuse_core_write",
                        lambda db, org_id: (calls.append(("read", org_id)), real_core(db, org_id))[1])
    if row_lock_module is not None:
        real_rows = row_lock_module.lock_rows
        monkeypatch.setattr(row_lock_module, "lock_rows",
                            lambda db, model, ids: (calls.append(("rows", tuple(ids))), real_rows(db, model, ids))[1])


def test_an_office_create_takes_the_clinic_lock_first(client, seeded, monkeypatch):
    calls = []
    _record(monkeypatch, calls)
    resp = client.post("/offices", json={"provider_name": "Fictional Lock Clinic", "specialty": "Cardiology"},
                       headers=STEWARD)
    assert resp.status_code == 201, resp.text
    org_id = seeded["org"].id
    assert calls[:2] == [("lock", org_id), ("read", org_id)], calls


def test_an_office_edit_takes_the_clinic_lock_before_the_office_row_lock(client, seeded, monkeypatch):
    from app.routers import offices as route

    office_id = seeded["offices"]["cardio_pdvc"].id
    calls = []
    _record(monkeypatch, calls, route)
    resp = client.patch(f"/offices/{office_id}", json={"specialty": "Cardiology"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    org_id = seeded["org"].id
    assert calls[:2] == [("lock", org_id), ("read", org_id)], calls
    assert ("rows", (office_id,)) in calls


def _file(client, office_id, payload):
    filed = client.post("/change-requests", json={"change_type": "update", "office_id": office_id,
                                                   "payload": payload}, headers=STAFF)
    assert filed.status_code == 201, filed.text
    return filed.json()["id"]


def test_an_approval_takes_the_clinic_lock_before_the_office_row_lock(client, seeded, monkeypatch):
    from app.routers import change_requests as route

    office_id = seeded["offices"]["cardio_pdvc"].id
    request_id = _file(client, office_id, {"specialty": "Cardiology"})
    calls = []
    _record(monkeypatch, calls, route)
    resp = client.post(f"/change-requests/{request_id}/approve", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    org_id = seeded["org"].id
    # The request's own row lock comes first (nothing under the clinic lock touches change requests), then the
    # clinic lock, then the office rows -- the restore's order.
    assert calls.index(("lock", org_id)) < calls.index(("rows", (office_id,))), calls


def test_an_edit_or_approval_naming_no_specialty_does_not_wait_on_the_lock(client, seeded, monkeypatch):
    from app.routers import change_requests as route

    office_id = seeded["offices"]["cardio_pdvc"].id
    request_id = _file(client, office_id, {"phone": "262-555-0177"})
    calls = []
    _record(monkeypatch, calls, route)
    assert client.patch(f"/offices/{office_id}", json={"phone": "262-555-0188"}, headers=STEWARD).status_code == 200
    assert client.post(f"/change-requests/{request_id}/approve", headers=STEWARD).status_code == 200
    assert not [c for c in calls if c[0] == "lock"], calls


def test_a_site_or_a_reviewer_choice_naming_a_specialty_counts():
    from app.normalize_office import names_catalog_field

    assert names_catalog_field({"sites": [{"provider_name": "Fictional", "subspecialty": "Mohs Surgery"}]})
    assert names_catalog_field([{}, {"specialty.0": "Cardiology"}, {}])
    assert names_catalog_field({"specialties", "phone"})
    assert not names_catalog_field([{"phone": "262-555-0100", "notes": "specialty clinic"}, {}, {}])
    assert not names_catalog_field({"provider_name", "phone"})
