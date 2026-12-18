"""The two-tenant seed: one full parallel set of rows per organization, every text value marked.

It lives apart from tests/conftest.py so tools/api_fuzz_seed.py can build the CI fuzz database from the same rows
without importing conftest, which sets AUTH_DEV_MODE (app/auth.py refuses that beside Postgres). conftest.py
re-exports every name, so existing imports are unchanged."""
from datetime import datetime, timezone

from sqlalchemy import insert

from app.models import (
    ChangeRequest,
    CustomColumn,
    InsurancePlan,
    LocationMapping,
    Notification,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    OfficeInsuranceStatus,
    PersonalNote,
    SavedFilter,
    Specialty,
    Status,
    Subspecialty,
    SupportTicket,
    TicketMessage,
    UsageEvent,
)
from app.snapshots import create_snapshot

MARKER_A = "ORGA-MARKER"
MARKER_B = "ORGB-MARKER"


def _core_insert(db, model, **values):
    """Insert one row through SQLAlchemy Core, bypassing the ORM `before_flush`
    event -- and therefore the patient-information flush guard registered in
    app/phi_guard.py (every Session in the process carries it, this one
    included).

    Used only here, for the handful of fixture rows this suite seeds *on
    purpose* with synthetic patient-shaped text, so /phi-review and the tenant
    isolation walk have something to find. Column defaults (e.g. a UUID
    primary key) still apply -- they live on the Column, not on the ORM
    mapping -- and the row is loaded back through the ORM so the caller gets
    an ordinary mapped object, not a Core row.

    Works for a composite primary key too (e.g. OfficeCustomValue's
    office_id + column_id): `inserted_primary_key` is always a tuple in
    declaration order, and `Session.get` takes that tuple whole for a
    composite key or its single value otherwise.
    """
    result = db.execute(insert(model.__table__).values(**values))
    db.flush()
    pk = result.inserted_primary_key
    return db.get(model, pk[0] if len(pk) == 1 else tuple(pk))


def _seed_tenant(db, org, users, marker: str) -> dict:
    """Add one full parallel set of rows to `org`, every text value marked.

    Deliberately covers one row of every kind a route can return: directory
    content, catalog entries, the private per-user tables (notes, saved
    filters, notifications), the decision trail, tickets, snapshots and the
    activity log. A kind of row missing here is a kind of row the isolation
    walk cannot prove anything about.
    """
    owner, steward, staff = users["owner"], users["steward"], users["staff"]
    # Marked here rather than at creation so both tenants are marked the same
    # way -- organization A's accounts come from `seeded`, which knows nothing
    # about markers, and /users would otherwise be scannable in one direction only.
    for role, account in users.items():
        account.display_name = f"{marker} {role}"
    db.flush()

    office = Office(
        org_id=org.id, provider_name=f"{marker} Family Practice",
        specialty=f"{marker} Cardiology", subspecialty=f"{marker} Echo",
        # Deliberately not the town in location_mappings below: /quality-report
        # reports locations nothing maps, and with every town mapped it answers
        # an empty page that no scan can learn anything from.
        location=f"{marker}ville", region=f"{marker} County",
        phone="262-555-0100", website=f"https://{marker.lower()}.example",
    )
    closed = Office(
        org_id=org.id, provider_name=f"{marker} Closed Clinic",
        specialty=f"{marker} Cardiology", is_closed=True,
    )
    db.add_all([office, closed])
    db.flush()
    db.add(OfficeClosure(office_id=closed.id, reason=f"{marker} closed for good",
                         recorded_by_id=steward.id))

    specialty = Specialty(org_id=org.id, name=f"{marker} Cardiology")
    db.add(specialty)
    db.flush()
    subspecialty = Subspecialty(org_id=org.id, name=f"{marker} Echo", specialty_id=specialty.id)
    plan = InsurancePlan(org_id=org.id, name=f"{marker} Health Plan")
    column = CustomColumn(org_id=org.id, name=f"{marker} Procedures")
    location = LocationMapping(org_id=org.id, town=f"{marker}town", region=f"{marker} County")
    db.add_all([subspecialty, plan, column, location])
    db.flush()
    db.add(OfficeInsuranceStatus(office_id=office.id, plan_id=plan.id, status=Status.accepted))
    db.add(OfficeCustomValue(office_id=office.id, column_id=column.id, value=f"{marker} value"))

    # The three tables with no org_id of their own. They are scoped by their
    # owner's account row, which is what makes them worth probing: if the
    # boundary here is real, it is real because the account row carries it.
    note = PersonalNote(user_id=owner.id, office_id=office.id, text=f"{marker} private note")
    saved_filter = SavedFilter(user_id=owner.id, name=f"{marker} filter",
                               filters={"specialty": f"{marker} Cardiology"})
    notification = Notification(user_id=owner.id, type="change_request.approved",
                                payload={"summary": f"{marker} notification"})
    db.add_all([note, saved_filter, notification])
    # Synthetic text that trips the PHI heuristic (app/phi.py, the `mrn` rule),
    # so /phi-review has a marked row to return. Without one it answers an empty
    # page for both tenants and the isolation walk learns nothing from it.
    # Seeded through Core, not the ORM -- personal_notes.text is a guarded
    # column (app/phi_guard.py), and this row is deliberately synthetic PHI.
    phi_note = _core_insert(
        db, PersonalNote, user_id=steward.id, office_id=office.id,
        text=f"{marker} chart number 44821, call back",
    )

    pending_request = ChangeRequest(
        org_id=org.id, submitted_by=staff.id, change_type="update", office_id=office.id,
        payload={"phone": "262-555-0199", "notes": f"{marker} pending change"},
        changes_summary=f"{marker} pending", status="Pending",
    )
    decided_request = ChangeRequest(
        org_id=org.id, submitted_by=owner.id, change_type="update", office_id=office.id,
        payload={"notes": f"{marker} decided change"},
        changes_summary=f"{marker} decided", status="Approved",
        processed_by=steward.id, processed_at=datetime.now(timezone.utc),
    )
    shared_ticket = SupportTicket(org_id=org.id, user_id=staff.id, category="data_problem",
                                  subject=f"{marker} wrong fax number", status="open")
    db.add_all([pending_request, decided_request, shared_ticket])
    db.flush()
    # Both seeded through Core (support_tickets.subject and ticket_messages.body
    # are guarded columns): a synthetic member-id match and a synthetic chart
    # number, so /phi-review's ticket sources and the isolation walk both have
    # a marked row to find.
    master_ticket = _core_insert(
        db, SupportTicket, org_id=org.id, user_id=owner.id, category="bug",
        subject=f"{marker} member id: 99120 rejected", status="open",
    )
    _core_insert(
        db, TicketMessage, ticket_id=shared_ticket.id, author_id=staff.id,
        body=f"{marker} the fax bounces, chart number 44821",
    )

    # The event type carries the marker as well as the details, because
    # /logs/event-types returns nothing but the distinct types.
    db.add(UsageEvent(org_id=org.id, user_id=staff.id, event_type=f"{marker}.search",
                      details={"term": f"{marker} query"}))

    # Last, so the payload it captures reflects everything above it.
    snapshot = create_snapshot(db, org.id, "remove_insurance_plan",
                               f"{marker} snapshot", owner.id)
    db.commit()

    return {
        "org": org, "users": users, "marker": marker,
        # The account the user-object routes are probed against. Not the owner:
        # deleting the caller's own account is refused before the tenant check,
        # which would hide whatever the tenant check does.
        "user_staff": staff,
        "office": office, "closed_office": closed,
        "specialty": specialty, "subspecialty": subspecialty,
        "plan": plan, "column": column, "location": location,
        "note": note, "phi_note": phi_note, "saved_filter": saved_filter,
        "notification": notification,
        "pending_request": pending_request, "decided_request": decided_request,
        "shared_ticket": shared_ticket, "master_ticket": master_ticket,
        "snapshot": snapshot,
    }
