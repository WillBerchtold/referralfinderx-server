from app.models import CustomColumn, Notification, OfficeCustomValue, UsageEvent

from .conftest import _core_insert, auth_headers

SYNTHETIC_MRN = "SYNTHETIC MRN TEST0000"


def test_catalog_mutation_creates_a_snapshot(client, seeded):
    client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
        headers=auth_headers("steward@example.org"),
    )
    resp = client.get("/snapshots", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert any(s["action"] == "rename_specialty" for s in resp.json())


def test_snapshot_list_never_reads_the_payloads(client, db_session, seeded):
    # Each rename keeps a ~145 KB copy of the directory, and a list that
    # loaded every payload just to return five small fields would cost
    # megabytes per request. The list reads the listed columns only.
    from sqlalchemy import event
    # "Cardio" spells the Cardiology entry, so renaming to it now writes
    # "Cardiology" (no second rename); two standard names make the two snapshots.
    for name in ("Nephrology", "Cardiology"):
        client.patch("/specialties/rename",
                     json={"old_value": "Cardiology" if name == "Nephrology" else "Nephrology", "new_value": name},
                     headers=auth_headers("steward@example.org"))
    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = client.get("/snapshots", headers=auth_headers("steward@example.org"))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) >= 2
    assert set(rows[0]) == {"id", "action", "description", "created_by", "created_at"}
    snapshot_selects = [s for s in statements if "FROM snapshots" in s]
    assert snapshot_selects, statements
    assert not [s for s in snapshot_selects if "payload" in s], snapshot_selects


def test_staff_cannot_view_or_restore_snapshots(client, seeded):
    assert client.get("/snapshots", headers=auth_headers("staff@example.org")).status_code == 403


def test_steward_can_view_but_not_restore_snapshot(client, seeded):
    client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
        headers=auth_headers("steward@example.org"),
    )
    snap_id = client.get("/snapshots", headers=auth_headers("steward@example.org")).json()[0]["id"]

    assert client.get(f"/snapshots/{snap_id}", headers=auth_headers("steward@example.org")).status_code == 200
    resp = client.post(f"/snapshots/{snap_id}/restore", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 403


def test_owner_restore_reverts_specialty_rename_and_takes_a_safety_snapshot(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id

    # snapshot taken automatically before this rename
    # A standard name ("Cardio" now writes "Cardiology").
    client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Nephrology"},
        headers=auth_headers("steward@example.org"),
    )
    snaps = client.get("/snapshots", headers=auth_headers("owner@example.org")).json()
    pre_rename_snap = next(s for s in snaps if s["action"] == "rename_specialty")

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["specialty"] == "Nephrology"

    resp = client.post(f"/snapshots/{pre_rename_snap['id']}/restore", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["safety_snapshot_id"]

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["specialty"] == "Cardiology"  # reverted

    # the restore itself is undoable via the safety snapshot it took
    snaps_after = client.get("/snapshots", headers=auth_headers("owner@example.org")).json()
    assert any(s["action"] == "pre_restore_safety" for s in snaps_after)


def test_restore_shows_a_hidden_insurance_plan_again_with_its_office_status(client, seeded):
    """A plan cannot be renamed; hiding it is the undoable catalog change."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    plan_id = seeded["plans"]["Ashcombe Health"].id

    client.patch(
        f"/catalog/insurance-plans/{plan_id}", json={"hidden": True},
        headers=auth_headers("steward@example.org"),
    )
    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert "Ashcombe Health" not in office["insurance"]
    snap = next(
        s for s in client.get("/snapshots", headers=auth_headers("owner@example.org")).json()
        if s["action"] == "hide_insurance_plan"
    )
    client.post(f"/snapshots/{snap['id']}/restore", headers=auth_headers("owner@example.org"))

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["insurance"]["Ashcombe Health"] == "accepted"


# --- patient-information handling in snapshots -----------------------
#
# A custom-column value here predates the door check (app/phi_guard.py) by
# construction -- seeded through Core, the same way tests/conftest.py seeds
# its own synthetic PHI rows, since the door check would otherwise refuse it
# outright at the point of entry.

def _seed_matching_custom_value(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    col = CustomColumn(org_id=seeded["org"].id, name="Procedures")
    db_session.add(col)
    db_session.flush()
    _core_insert(db_session, OfficeCustomValue, office_id=office.id, column_id=col.id, value=SYNTHETIC_MRN)
    db_session.commit()
    return office, col


def test_get_snapshot_masks_a_matching_custom_value_without_editing_storage(client, db_session, seeded):
    office, col = _seed_matching_custom_value(db_session, seeded)

    client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
        headers=auth_headers("steward@example.org"),
    )
    snap_id = next(
        s for s in client.get("/snapshots", headers=auth_headers("owner@example.org")).json()
        if s["action"] == "rename_specialty"
    )["id"]

    payload = client.get(f"/snapshots/{snap_id}", headers=auth_headers("owner@example.org")).json()["payload"]
    row = next(r for r in payload["office_custom_values"] if r["office_id"] == office.id and r["column_id"] == col.id)
    assert row["value"] == ""

    # The response is masked; the stored row is not.
    stored = db_session.get(OfficeCustomValue, (office.id, col.id))
    assert stored.value == SYNTHETIC_MRN


def test_restoring_a_snapshot_blanks_a_matching_custom_value_and_notifies_masters(client, db_session, seeded):
    office, col = _seed_matching_custom_value(db_session, seeded)

    client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
        headers=auth_headers("steward@example.org"),
    )
    snap_id = next(
        s for s in client.get("/snapshots", headers=auth_headers("owner@example.org")).json()
        if s["action"] == "rename_specialty"
    )["id"]

    resp = client.post(f"/snapshots/{snap_id}/restore", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200, resp.text

    stored = db_session.get(OfficeCustomValue, (office.id, col.id))
    assert stored.value == ""

    events = db_session.query(UsageEvent).filter(UsageEvent.event_type == "phi.swept").all()
    assert len(events) == 1
    assert SYNTHETIC_MRN not in str(events[0].details)

    notices = (
        db_session.query(Notification)
        .filter(Notification.user_id == seeded["users"]["owner"].id, Notification.type == "phi_removed")
        .all()
    )
    assert len(notices) == 1
    assert SYNTHETIC_MRN not in str(notices[0].payload)
