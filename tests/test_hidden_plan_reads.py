"""A hidden insurance plan (kept, not deleted) is left out of the new-values known set. Synthetic names only."""
from __future__ import annotations

from datetime import datetime, timezone

from app import new_values
from app.models import InsurancePlan, Office, OfficeInsuranceStatus, Status


def _hide(db, seeded, name="NFP Medicaid"):
    plan = seeded["plans"][name]
    plan.hidden = True
    db.commit()
    return plan


def test_new_values_known_insurance_leaves_out_a_hidden_plan(db_session, seeded):
    org_id = seeded["org"].id
    assert new_values.page_known(db_session, org_id)["insurance"] == {"Ashcombe Health", "NFP Medicaid"}
    _hide(db_session, seeded)
    assert new_values.page_known(db_session, org_id)["insurance"] == {"Ashcombe Health"}
    assert db_session.query(InsurancePlan).filter_by(org_id=org_id).count() == 2


def test_insurance_verified_leaves_out_a_hidden_plan(db_session, seeded):
    """A hidden plan neither dates the office's check line nor is named among its unconfirmed plans."""
    from datetime import date

    from app import serializers

    o1 = seeded["offices"]["cardio_pdvc"]
    ashcombe, nfp_medicaid = seeded["plans"]["Ashcombe Health"], seeded["plans"]["NFP Medicaid"]
    db_session.get(OfficeInsuranceStatus, (o1.id, ashcombe.id)).verified_at = date(2026, 9, 1)
    db_session.get(OfficeInsuranceStatus, (o1.id, nfp_medicaid.id)).verified_at = date(2026, 10, 1)
    db_session.commit()
    assert serializers._insurance_verified(o1)["verified_at"] == date(2026, 10, 1)
    _hide(db_session, seeded)
    db_session.refresh(o1)
    assert serializers._insurance_verified(o1)["verified_at"] == date(2026, 9, 1)

    db_session.get(OfficeInsuranceStatus, (o1.id, nfp_medicaid.id)).verified_at = None   # undated and hidden
    db_session.commit()
    db_session.refresh(o1)
    assert "unconfirmed" not in serializers._insurance_verified(o1)

    db_session.get(OfficeInsuranceStatus, (o1.id, ashcombe.id)).verified_at = None   # only the hidden plan is left
    db_session.get(OfficeInsuranceStatus, (o1.id, nfp_medicaid.id)).verified_at = date(2026, 10, 1)
    db_session.commit()
    db_session.refresh(o1)
    assert serializers._insurance_verified(o1) is None


def test_a_saved_filter_naming_a_hidden_plan_no_longer_filters(client, db_session, seeded):
    """A saved search or pasted link naming a hidden plan does not filter on it invisibly; the other
    plans it names still filter."""
    from .conftest import auth_headers

    staff = auth_headers("staff@example.org")

    def names(**params):
        resp = client.get("/offices", params=params, headers=staff)
        assert resp.status_code == 200, resp.text
        return sorted(o["provider_name"] for o in resp.json())

    everyone = names()
    assert names(insurances="NFP Medicaid", show_unknown="false") == ["Rivenmoor Cardio"]
    _hide(db_session, seeded)
    assert names(insurances="NFP Medicaid", show_unknown="false") == everyone
    assert names(insurances=["NFP Medicaid", "Ashcombe Health"], show_unknown="false") == ["Dunholt Cardiology"]
