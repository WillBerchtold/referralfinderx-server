"""POST /snapshots/{id}/restore on the master's shape.

On the master, `insurance_status_sources` (the engine's insurance citations,
ON DELETE RESTRICT) cites `office_insurance_status` rows. Deleting every
status row of every office and inserting the snapshot's would make the
first cited row fail the whole restore with a 500 -- and every engine
`verified_at` date would be dropped with the rows. The restore puts
statuses back in place and never deletes a cited row.

The fixture is the master's shape: dates on the seeded cardio office's two
plans and a citation behind one of them (the same rows the engine
loads; see test_insurance_attribution.py).
"""
from datetime import date, datetime, timezone

import pytest

from app.models import InsurancePlan, InsuranceStatusSource, OfficeInsuranceStatus, Status
from app.serializers import _reset_insurance_verified_cache
from app.snapshots import create_snapshot

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")
LATEST = date(2026, 10, 7)


@pytest.fixture(autouse=True)
def _fresh_catalog_cache():
    _reset_insurance_verified_cache()
    yield
    _reset_insurance_verified_cache()


def _cite(db_session, org_id, office_id, plan_id):
    db_session.add(InsuranceStatusSource(
        org_id=org_id, office_id=office_id, plan_id=plan_id, source_class="system_site",
        source_url="https://example.test/insurance-source", quote="accepted here",
        fetched_at=datetime(2026, 10, 7, tzinfo=timezone.utc), batch_id="seed-007"))


@pytest.fixture()
def master_shaped(db_session, seeded):
    org_id = seeded["org"].id
    office = seeded["offices"]["cardio_pdvc"]
    nfp_medicaid = seeded["plans"]["NFP Medicaid"]
    ashcombe = seeded["plans"]["Ashcombe Health"]
    cited = db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id, plan_id=nfp_medicaid.id).one()
    cited.verified_at = LATEST
    _cite(db_session, org_id, office.id, nfp_medicaid.id)
    db_session.commit()
    return {"org_id": org_id, "office": office, "cited_plan": nfp_medicaid, "other_plan": ashcombe,
            "cited_status": cited.status}


def _status(db_session, office_id, plan_id):
    db_session.expire_all()
    return db_session.query(OfficeInsuranceStatus).filter_by(office_id=office_id, plan_id=plan_id).one_or_none()


def test_a_restore_answers_200_when_a_status_is_cited(client, db_session, master_shaped):
    w = master_shaped
    office = w["office"]
    snap = create_snapshot(db_session, w["org_id"], "remove_insurance_plan", "before", None)
    db_session.commit()
    # Change both statuses after the snapshot.
    flipped = Status.declined if w["cited_status"] != Status.declined else Status.accepted
    for plan in (w["cited_plan"], w["other_plan"]):
        db_session.query(OfficeInsuranceStatus).filter_by(
            office_id=office.id, plan_id=plan.id).one().status = flipped
    db_session.commit()

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text

    cited = _status(db_session, office.id, w["cited_plan"].id)
    assert cited.status == w["cited_status"]          # back to the snapshot's status
    # The engine's date verified the flipped status, so it goes with it.
    assert cited.verified_at is None
    assert db_session.query(InsuranceStatusSource).filter_by(
        office_id=office.id, plan_id=w["cited_plan"].id).count() == 1


def test_an_unchanged_status_keeps_its_engine_date(client, db_session, master_shaped):
    """A restore that leaves a cited status as it was keeps its date (a
    delete-and-insert would drop every date)."""
    w = master_shaped
    office = w["office"]
    snap = create_snapshot(db_session, w["org_id"], "remove_insurance_plan", "before", None)
    db_session.commit()
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    cited = _status(db_session, office.id, w["cited_plan"].id)
    assert cited.status == w["cited_status"]
    assert cited.verified_at == LATEST


def test_a_cited_status_the_snapshot_lacks_is_kept(client, db_session, master_shaped):
    """A plan and status the engine added (and cited) after the snapshot stay.
    A plan added after the snapshot is hidden by the restore, never
    deleted, and keeps its status rows."""
    w = master_shaped
    office = w["office"]
    snap = create_snapshot(db_session, w["org_id"], "remove_insurance_plan", "before", None)
    db_session.commit()
    sourced = InsurancePlan(org_id=w["org_id"], name="Engine Sourced Plan")
    unsourced = InsurancePlan(org_id=w["org_id"], name="Hand Added Plan")
    db_session.add_all([sourced, unsourced])
    db_session.flush()
    db_session.add_all([
        OfficeInsuranceStatus(office_id=office.id, plan_id=sourced.id, status=Status.accepted),
        OfficeInsuranceStatus(office_id=office.id, plan_id=unsourced.id, status=Status.accepted),
    ])
    db_session.flush()
    _cite(db_session, w["org_id"], office.id, sourced.id)
    db_session.commit()
    sourced_id, unsourced_id = sourced.id, unsourced.id

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text

    assert _status(db_session, office.id, sourced_id) is not None
    assert db_session.get(InsurancePlan, sourced_id) is not None
    assert db_session.query(InsuranceStatusSource).filter_by(plan_id=sourced_id).count() == 1
    assert _status(db_session, office.id, unsourced_id) is not None
    assert db_session.get(InsurancePlan, unsourced_id).hidden is True
    assert db_session.get(InsurancePlan, sourced_id).hidden is True


def test_a_restore_without_citations_still_puts_every_status_back(client, db_session, seeded):
    """A clinic's shape (no citation rows): statuses removed after the
    snapshot come back, statuses added after it go."""
    office = seeded["offices"]["cardio_pdvc"]
    org_id = seeded["org"].id
    before = {(s.plan_id, s.status) for s in db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id).all()}
    assert before
    snap = create_snapshot(db_session, org_id, "remove_insurance_plan", "before", None)
    db_session.commit()
    db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id).delete()
    db_session.commit()

    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    after = {(s.plan_id, s.status) for s in db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id).all()}
    assert after == before


def test_a_database_without_the_citation_table_restores(client, db_session, seeded, monkeypatch):
    """A database that never ran the engine migration has no citation table:
    the restore checks before reading it, and still answers 200."""
    from app import snapshots

    class _NoTable:
        def has_table(self, name):
            assert name == "insurance_status_sources"
            return False

    monkeypatch.setattr(snapshots, "sa_inspect", lambda _conn: _NoTable())
    snap = create_snapshot(db_session, seeded["org"].id, "remove_insurance_plan", "before", None)
    db_session.commit()
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
