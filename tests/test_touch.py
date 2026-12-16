"""`app/touch.py`: which fields a user touched and when."""
from datetime import datetime, timezone

import pytest

from app import touch
from app.models import Organization, Practice, Provider, Specialty


def test_first_stamp_sets_touched_at_and_the_key(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    assert office.touched_at is None
    assert office.touched_fields == {}

    added = touch.stamp(office, "specialty")
    assert added is True
    assert office.touched_at is not None
    assert "specialty" in office.touched_fields
    first_at = office.touched_fields["specialty"]

    # A second edit keeps both: the first-edit time is never overwritten.
    added_again = touch.stamp(office, "specialty")
    assert added_again is False
    assert office.touched_fields["specialty"] == first_at


def test_stamp_survives_commit_expire_and_reload(db_session, seeded):
    """Proves the reassignment: `touched_fields` has no mutation tracking, so
    an in-place write would be silently lost."""
    office = seeded["offices"]["cardio_pdvc"]
    touch.stamp(office, "specialty")
    touch.stamp(office, "notes")
    db_session.commit()
    db_session.expire_all()

    reloaded = db_session.get(type(office), office.id)
    assert set(reloaded.touched_fields) == {"specialty", "notes"}
    assert reloaded.touched_at is not None


def test_unknown_key_raises(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    with pytest.raises(ValueError):
        touch.stamp(office, "not_a_real_key")


def test_insurance_and_custom_keys_are_accepted(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    assert touch.stamp(office, "insurance:1") is True
    assert touch.stamp(office, "custom:9") is True


def test_age_keys_are_accepted(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    assert touch.stamp(office, "age_ranges") is True
    assert touch.stamp(office, "age_ranges_office_wide") is True


def test_canonically_equal_phones_do_not_stamp(db_session, seeded):
    """`mark_changed` compares canonicalised values -- a phone re-typed in a
    different but equivalent format is not a change."""
    office = seeded["offices"]["cardio_pdvc"]
    office.phone = "262-555-0100"
    db_session.flush()
    before = {"phone": "262-555-0100"}
    after = {"phone": "(262) 555-0100"}
    from app.phone import canonicalise_fields
    changed = touch.mark_changed(
        db_session, office, canonicalise_fields(before), canonicalise_fields(after),
        seeded["users"]["steward"], at=touch.now(),
    )
    assert changed == []
    assert office.touched_fields == {}


def test_mark_changed_calls_mark_touched_only_for_changed_keys(db_session, seeded, monkeypatch):
    office = seeded["offices"]["cardio_pdvc"]
    calls = []
    monkeypatch.setattr(touch, "mark_touched", lambda db, row, field, user, previous=None, **kw: calls.append(
        (field, previous)
    ))
    before = {"specialty": "Cardiology", "notes": "same"}
    after = {"specialty": "Cardio", "notes": "same"}
    touch.mark_changed(db_session, office, before, after, seeded["users"]["steward"], at=touch.now())
    assert calls == [("specialty", "Cardiology")]


def test_stamp_rows_sees_the_new_values(db_session, seeded):
    """After a snapshot loads every office and a bulk UPDATE with
    synchronize_session=False changes their specialty, `stamp_rows`'
    populate_existing() reload sees the post-update value."""
    office = seeded["offices"]["cardio_pdvc"]
    org_id = seeded["org"].id
    from app.models import Office

    # Simulate the snapshot's own load, which hands back the pre-update object.
    _ = db_session.query(Office).filter(Office.org_id == org_id).all()
    db_session.query(Office).filter(Office.id == office.id).update(
        {Office.specialty: "Brand New Value"}, synchronize_session=False
    )
    touch.stamp_rows(db_session, Office, org_id, [office.id], "specialty",
                      seeded["users"]["steward"], at=touch.now())
    assert office.specialty == "Brand New Value"
    assert "specialty" in office.touched_fields


def test_restore_stamps_puts_back_present_keys_removes_absent_recomputes_touched_at(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    t1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 2, 1, tzinfo=timezone.utc)
    office.touched_fields = {"specialty": t1.isoformat(), "subspecialty": t2.isoformat(), "notes": t2.isoformat()}
    office.touched_at = t1

    saved = {"touched_fields": {"specialty": t2.isoformat()}}  # subspecialty absent from the snapshot
    touch.restore_stamps(office, saved, {"specialty", "subspecialty"})

    assert office.touched_fields["specialty"] == t2.isoformat()
    assert "subspecialty" not in office.touched_fields
    assert office.touched_fields["notes"] == t2.isoformat()  # a key Undo doesn't cover is untouched
    assert office.touched_at == t2  # the earliest remaining stamp


def test_restore_stamps_with_nothing_saved_clears_touched_at_when_no_keys_remain(db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    office.touched_fields = {"specialty": touch.now().isoformat()}
    office.touched_at = touch.now()
    touch.restore_stamps(office, None, {"specialty"})
    assert office.touched_fields == {}
    assert office.touched_at is None


# ─── The master ──────────────────────────────────────────────

def test_refuse_core_write_refuses_the_core_organization(db_session):
    core = Organization(name="ReferralFinderX Core", slug="rfx-core-touch-test", kind="core")
    db_session.add(core)
    db_session.commit()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        touch.refuse_core_write(db_session, core.id)
    assert exc.value.status_code == 409
    assert exc.value.detail == touch.CORE_WRITE_REFUSAL


def test_refuse_core_write_allows_a_tenant(db_session, seeded):
    touch.refuse_core_write(db_session, seeded["org"].id)  # does not raise
