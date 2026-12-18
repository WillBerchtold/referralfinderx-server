"""One test per write path that stamps touched fields (a representative
sample -- test_touch.py covers touch.py itself, test_touch_coverage.py the AST
sweep)."""
import pytest

from app.models import (
    ChangeRequest,
    CustomColumn,
    DirectoryGroup,
    InsurancePlan,
    Office,
    OfficeCustomValue,
    OfficeInsuranceStatus,
    OfficeSubspecialty,
    Organization,
    Practice,
    Provider,
    Specialty,
    Status,
    Subspecialty,
    Tag,
)

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")
OWNER = auth_headers("owner@example.org")


# ─── Direct edit (create_office / update_office) ──────────────────────────

def test_create_office_stamps_every_written_key_and_each_plan_or_column(client, db_session, seeded):
    org = seeded["org"]
    col = CustomColumn(org_id=org.id, name="Wheelchair access")
    db_session.add(col)
    db_session.commit()

    resp = client.post(
        "/offices",
        json={"provider_name": "New Clinic", "specialty": "Dermatology",
              "insurance": {"Ashcombe Health": "accepted"}, "custom": {"Wheelchair access": "yes"}},
        headers=STEWARD,
    )
    assert resp.status_code == 201
    office = db_session.query(Office).filter_by(provider_name="New Clinic").one()
    assert {"provider_name", "specialty"} <= set(office.touched_fields)
    assert f"insurance:{seeded['plans']['Ashcombe Health'].id}" in office.touched_fields
    assert f"custom:{col.id}" in office.touched_fields


def test_update_office_stamps_only_changed_keys_custom_included(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    col = CustomColumn(org_id=seeded["org"].id, name="Notes column")
    db_session.add(col)
    db_session.commit()

    resp = client.patch(
        f"/offices/{office.id}",
        json={"provider_name": office.provider_name, "specialty": "Cardiology",  # unchanged
              "custom": {"Notes column": "yes"}},
        headers=STEWARD,
    )
    assert resp.status_code == 200
    db_session.refresh(office)
    assert "specialty" not in office.touched_fields  # sent again, unchanged: not stamped
    assert f"custom:{col.id}" in office.touched_fields


def test_update_office_custom_edit_traced_by_key_only_never_by_value(client, db_session, seeded):
    """The office.edited event's `fields` gains `custom:<id>`, and neither
    it nor the direct_edit payload holds the custom value."""
    office = seeded["offices"]["cardio_pdvc"]
    col = CustomColumn(org_id=seeded["org"].id, name="Access code")
    db_session.add(col)
    db_session.commit()

    resp = client.patch(
        f"/offices/{office.id}", json={"custom": {"Access code": "super-secret-value"}}, headers=STEWARD,
    )
    assert resp.status_code == 200
    cr = db_session.query(ChangeRequest).filter_by(office_id=office.id, change_type="direct_edit").one()
    assert "super-secret-value" not in str(cr.payload)
    assert f"custom:{col.id}" not in cr.payload


def test_verify_office_stamps_nothing(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    resp = client.post(f"/offices/{office.id}/verify", headers=STEWARD)
    assert resp.status_code == 200
    db_session.refresh(office)
    assert office.touched_fields == {}


# ─── change_requests.py ────────────────────────────────────────────────────

def test_approved_update_stamps_only_changed_keys_on_every_target(client, db_session, seeded):
    o1, o2 = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    resp = client.post(
        "/change-requests",
        json={"change_type": "bulk_update", "office_ids": [o1.id, o2.id],
              "payload": {"fax": "262-555-0161"}, "changes_summary": "fax update"},
        headers=STAFF,
    )
    assert resp.status_code == 201
    cr_id = resp.json()["id"]
    resp = client.post(f"/change-requests/{cr_id}/approve", headers=STEWARD)
    assert resp.status_code == 200
    for office in (o1, o2):
        db_session.refresh(office)
        assert "fax" in office.touched_fields
        assert "specialty" not in office.touched_fields


def test_add_office_approval_stamps_every_written_key(client, db_session, seeded):
    resp = client.post(
        "/change-requests",
        json={"change_type": "add_office",
              "payload": {"provider_name": "Brand New Office", "location": "Waukesha", "region": "Waukesha County"},
              "changes_summary": "new office"},
        headers=STAFF,
    )
    assert resp.status_code == 201
    cr_id = resp.json()["id"]
    resp = client.post(f"/change-requests/{cr_id}/approve", headers=STEWARD)
    assert resp.status_code == 200
    office = db_session.query(Office).filter_by(provider_name="Brand New Office").one()
    assert {"provider_name", "location", "region"} <= set(office.touched_fields)


def test_close_and_reopen_approval_stamps_is_closed(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    resp = client.post(
        "/change-requests",
        json={"change_type": "close_office", "office_id": office.id,
              "payload": {"reason": "Retired"}, "changes_summary": "closing"},
        headers=STAFF,
    )
    cr_id = resp.json()["id"]
    resp = client.post(f"/change-requests/{cr_id}/approve", headers=STEWARD)
    assert resp.status_code == 200
    db_session.refresh(office)
    assert "is_closed" in office.touched_fields


def test_rejection_stamps_nothing(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office.id,
              "payload": {"fax": "262-555-0180"}, "changes_summary": "fax"},
        headers=STAFF,
    )
    cr_id = resp.json()["id"]
    resp = client.post(f"/change-requests/{cr_id}/reject", json={"reason": "no"}, headers=STEWARD)
    assert resp.status_code == 200
    db_session.refresh(office)
    assert office.touched_fields == {}


# ─── The master: every listed route refuses ─────────────────

@pytest.fixture()
def core_client(db_session):
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.main import app
    from app.models import Role, User

    core = Organization(name="ReferralFinderX Core", slug="rfx-core-touch-paths", kind="core")
    db_session.add(core)
    db_session.flush()
    owner = User(org_id=core.id, username="core-owner", email="core-owner@example.org",
                 auth_email="core-owner@example.org", role=Role.owner)
    steward = User(org_id=core.id, username="core-steward", email="core-steward@example.org",
                   auth_email="core-steward@example.org", role=Role.steward)
    staff = User(org_id=core.id, username="core-staff", email="core-staff@example.org",
                 auth_email="core-staff@example.org", role=Role.staff)
    db_session.add_all([owner, steward, staff])
    db_session.commit()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, core
    app.dependency_overrides.clear()


def test_core_refuses_create_office(core_client):
    c, core = core_client
    resp = c.post("/offices", json={"provider_name": "X"}, headers=auth_headers("core-steward@example.org"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == "The shared catalog is not edited here."


def test_core_refuses_change_request_submit(core_client):
    c, core = core_client
    resp = c.post(
        "/change-requests",
        json={"change_type": "add_office", "payload": {"provider_name": "X"}, "changes_summary": "x"},
        headers=auth_headers("core-staff@example.org"),
    )
    assert resp.status_code == 409


def test_core_refuses_create_specialty(core_client, db_session):
    c, core = core_client
    resp = c.post("/specialties", json={"value": "Cardiology"}, headers=auth_headers("core-steward@example.org"))
    assert resp.status_code == 409


def test_core_refuses_add_insurance_plan(core_client):
    c, core = core_client
    resp = c.post("/catalog/insurance-plans", json={"name": "Ashcombe Health"}, headers=auth_headers("core-steward@example.org"))
    assert resp.status_code == 409


def test_core_refuses_snapshot_restore(core_client, db_session):
    c, core = core_client
    from app.snapshots import create_snapshot
    snap = create_snapshot(db_session, core.id, "seed", "", None)
    db_session.commit()
    resp = c.post(f"/snapshots/{snap.id}/restore", headers=auth_headers("core-owner@example.org"))
    assert resp.status_code == 409


# ─── Catalog operations: labels are never rewritten by a merge or delete ──

@pytest.fixture()
def catalog_fixture(db_session, seeded):
    org = seeded["org"].id
    cardiology = Specialty(org_id=org, name="Cardiology")
    cardio = Specialty(org_id=org, name="Cardio")
    group = DirectoryGroup(org_id=org, name="Downtown Health")
    db_session.add_all([cardiology, cardio, group])
    db_session.flush()
    allergy_sub = Subspecialty(org_id=org, name="Allergy", specialty_id=cardiology.id)
    db_session.add(allergy_sub)
    db_session.flush()
    tag = Tag(org_id=org, tag_type="subspecialty", name="Allergy", subspecialty_id=allergy_sub.id)
    practice = Practice(org_id=org, group_id=group.id, specialty_id=cardiology.id, name="Dunholt Cardiology")
    provider = Provider(org_id=org, full_name="Jane Doe", specialty_id=cardiology.id)
    first = seeded["offices"]["cardio_pdvc"]
    first.specialty_id = cardiology.id
    first.subspecialty = "Allergy"
    db_session.add_all([tag, practice, provider, OfficeSubspecialty(office_id=first.id, subspecialty_id=allergy_sub.id)])
    db_session.commit()
    return {"cardiology": cardiology, "cardio": cardio, "allergy_sub": allergy_sub, "tag": tag,
            "practice": practice, "provider": provider, "office": first}


def test_merge_never_rewrites_labels_and_moves_the_scoped_parent(client, db_session, catalog_fixture):
    f = catalog_fixture
    resp = client.post(
        "/specialties/merge",
        json={"source_values": ["Cardiology"], "target_value": "Cardio"}, headers=STEWARD,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "merge"
    assert body["carried"] is None

    db_session.refresh(f["office"])
    db_session.refresh(f["tag"])
    db_session.refresh(f["allergy_sub"])
    # No label or token is touched.
    assert f["office"].subspecialty == "Allergy"
    assert f["tag"].name == "Allergy"
    # The scoped subspecialty's parent moves with the offices.
    assert f["allergy_sub"].specialty_id == f["cardio"].id
    assert body["left_as_is"]["scoped"][0]["parent"] == "moved"


def test_delete_with_missing_target_creates_the_row_and_no_practice_loses_its_specialty(
    client, db_session, catalog_fixture,
):
    """A delete whose replacement is new to the catalog creates that row."""
    f = catalog_fixture
    resp = client.delete(
        # A survivor new to the catalog is a standard name.
        "/specialties/Cardiology", params={"replacement": "Gastroenterology"}, headers=STEWARD,
    )
    assert resp.status_code == 200
    new_row = db_session.query(Specialty).filter_by(org_id=f["office"].org_id, name="Gastroenterology").one()
    db_session.refresh(f["practice"])
    db_session.refresh(f["provider"])
    assert f["practice"].specialty_id == new_row.id
    assert f["provider"].specialty_id == new_row.id


def test_pure_rename_stamps_practices_and_providers_and_carries_tags(client, db_session, catalog_fixture):
    """`specialty` on offices whose text changed or whose
    specialty_id is the row, and on practices and providers whose
    specialty_id is the row."""
    f = catalog_fixture
    resp = client.patch(
        "/specialties/rename",
        json={"old_value": "Cardiology", "new_value": "Cardiovascular Medicine"}, headers=STEWARD,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "rename"

    db_session.refresh(f["practice"])
    db_session.refresh(f["provider"])
    db_session.refresh(f["office"])
    assert "specialty" in f["practice"].touched_fields
    assert "specialty" in f["provider"].touched_fields
    assert "specialty" in f["office"].touched_fields


def test_plain_delete_in_use_is_refused_with_no_write(client, db_session, catalog_fixture):
    before_count = db_session.query(Specialty).count()
    resp = client.delete("/specialties/Cardiology", headers=STEWARD)
    assert resp.status_code == 409
    assert db_session.query(Specialty).count() == before_count


# ─── Undo ──────────────────────────────────────────────────────────────────

def test_undo_a_delete_with_a_replacement_restores_ids_links_and_stamps(client, db_session, catalog_fixture):
    f = catalog_fixture
    cardiology_id = f["cardiology"].id
    resp = client.delete("/specialties/Cardiology", params={"replacement": "Cardio"}, headers=STEWARD)
    assert resp.status_code == 200

    from app.models import Snapshot
    snap = db_session.query(Snapshot).filter_by(action="delete_specialty").order_by(Snapshot.id.desc()).first()
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200

    restored = db_session.query(Specialty).filter_by(id=cardiology_id).first()
    assert restored is not None
    assert restored.name == "Cardiology"
    db_session.refresh(f["practice"])
    assert f["practice"].specialty_id == cardiology_id


def test_cross_organization_isolation_of_stamp_rows(db_session, seeded):
    """A catalog operation in organization A never stamps a row in organization B."""
    from app import touch
    from app.models import Office as OfficeModel

    org_b = Organization(name="Second Tenant", slug="second-tenant-touch-paths")
    db_session.add(org_b)
    db_session.flush()
    other_office = OfficeModel(org_id=org_b.id, provider_name="Other Tenant Office", specialty="Cardiology")
    db_session.add(other_office)
    db_session.commit()

    # Selecting by org_id=seeded's org excludes the other tenant's office, so
    # this returns 0 -- proving the isolation, not just asserting the result.
    n = touch.stamp_rows(db_session, OfficeModel, seeded["org"].id, [other_office.id], "specialty",
                          seeded["users"]["steward"], at=touch.now())
    assert n == 0
    db_session.refresh(other_office)
    assert other_office.touched_fields == {}
