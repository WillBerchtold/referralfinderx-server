"""A clinic seed the engine wrote reads as the engine, not a deleted account.

Seed rows (`clinic_seed`, `submitted_by` null, `processed_by` null) must not read
"Submitted by someone no longer listed" in a clinic's Directory history -- the wording for a deleted
account. Only the system writes `clinic_seed` and `harvest_apply`, so such a
row with no submitter is the data hygiene engine's: the engine on both ends
for every reader (as a harvest fill does). The stored row is unchanged, and so is its
summary. A person's request whose account was later deleted
still reads as nobody listed.
"""
from datetime import datetime, timezone

from app.models import ChangeRequest

from .conftest import auth_headers

STEWARD = "steward@example.org"
ENGINE = "ReferralFinderX data hygiene engine"
SEED_SUMMARY = ("Ages corrected from Birth through 18 to All ages. "
                "The Pedi mark meant the office sees children too.")


def _seed_row(db_session, office, submitted_by=None):
    row = ChangeRequest(
        org_id=office.org_id, submitted_by=submitted_by, change_type="clinic_seed",
        office_id=office.id,
        payload={"age_ranges": [{"min_age_months": 0, "under_age_months": None, "tag_id": None}]},
        changes_summary=SEED_SUMMARY, status="Applied", processed_by=None,
        processed_at=datetime.now(timezone.utc),
    )
    db_session.add(row)
    db_session.commit()
    return row


def _event(client, path, row_id, headers):
    r = client.get(path, headers=headers)
    assert r.status_code == 200, r.text
    return next(e for e in r.json()["events"] if e["id"] == row_id)


def test_an_engine_seed_reads_the_engine_on_both_history_routes(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    row = _seed_row(db_session, office)
    for path in (f"/offices/{office.id}/history", "/history"):
        e = _event(client, path, row.id, auth_headers(STEWARD))
        assert e["change_type"] == "clinic_seed"
        assert e["submitted_by"] == ENGINE, path
        assert e["decided_by"] == ENGINE, path
        # The sentence stays; it names no partner or model.
        assert e["summary"] == SEED_SUMMARY
        assert e["provenance"] is None
    # Read-only: the stored row is as it was written.
    db_session.refresh(row)
    assert row.submitted_by is None and row.processed_by is None


def test_a_seed_a_person_submitted_keeps_their_name(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    steward = seeded["users"]["steward"]
    row = _seed_row(db_session, office, submitted_by=steward.id)
    e = _event(client, f"/offices/{office.id}/history", row.id, auth_headers(STEWARD))
    assert e["submitted_by"] not in ("", ENGINE)


def test_a_deleted_accounts_request_still_reads_as_nobody_listed(client, seeded, db_session):
    """Deleting an account nulls `submitted_by` (models.py); an ordinary
    request then sends an empty name, which the app prints as "someone no
    longer listed". Only system-written kinds read as the engine."""
    office = seeded["offices"]["cardio_pdvc"]
    row = ChangeRequest(
        org_id=office.org_id, submitted_by=None, change_type="update", office_id=office.id,
        payload={"phone": "262-555-0199"}, changes_summary="phone", status="Approved",
        processed_by=None, processed_at=datetime.now(timezone.utc),
    )
    db_session.add(row)
    db_session.commit()
    for path in (f"/offices/{office.id}/history", "/history"):
        e = _event(client, path, row.id, auth_headers(STEWARD))
        assert e["submitted_by"] == ""
        assert e["decided_by"] in (None, "")
