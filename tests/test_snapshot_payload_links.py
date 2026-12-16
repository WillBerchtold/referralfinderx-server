"""A held clinic's snapshot payload has no new key.
"""
from __future__ import annotations


import pytest

from ._specialty_links import turn_on_specialty_links

# ─── The held clinic's payload ───────────────────────────────────────────────

def test_a_held_clinics_snapshot_payload_has_no_new_key(db_session, seeded):
    from app.snapshots import build_snapshot_payload

    payload = build_snapshot_payload(db_session, seeded["org"].id)
    assert "office_specialties" not in payload


def test_a_granted_or_linked_organizations_snapshot_carries_its_links(db_session, seeded):
    from app.models import Office, OfficeSpecialty, Organization, Specialty
    from app.snapshots import build_snapshot_payload

    granted = Organization(name="Synthetic Granted Clinic", slug="synthetic-granted")
    turn_on_specialty_links(granted)
    db_session.add(granted)
    db_session.flush()
    assert build_snapshot_payload(db_session, granted.id)["office_specialties"] == []
    # A held clinic that somehow holds links (none can today) still snapshots them.
    org = seeded["org"]
    spec = Specialty(org_id=org.id, name="Cardiology")
    db_session.add(spec)
    db_session.flush()
    office = db_session.query(Office).filter(Office.org_id == org.id).first()
    db_session.add(OfficeSpecialty(org_id=org.id, office_id=office.id, specialty_id=spec.id, is_main=True))
    db_session.flush()
    assert len(build_snapshot_payload(db_session, org.id)["office_specialties"]) == 1
