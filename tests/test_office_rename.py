"""A clinic renames its own office.

The rule: a clinic user may rename only their own office listings, and only while the
office is not matched to an office in the master directory. A matched office keeps the master's name, the
rename stays in the clinic's directory, and tenancy is enforced on the server. Both doors are covered: the
steward's direct edit (`PATCH /offices/{id}`) and a change request (submit and its approval backstop).
"""

import pytest

from app import office_rename
from app.models import ChangeRequest, Office

from ._specialty_links import turn_on_specialty_links

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
B_STEWARD = auth_headers("steward@second-tenant.example.org")

NEW_NAME = "Eastside Heart Center"


def _office(db_session, org, name="ESHC-02", **kw):
    office = Office(org_id=org.id, provider_name=name, specialty="Cardiology", location="Waukesha",
                    region="Waukesha County", **kw)
    db_session.add(office)
    db_session.flush()
    return office


@pytest.fixture()
def own(db_session, seeded):
    """The clinic's own list office under a short code name, not matched to the master."""
    office = _office(db_session, seeded["org"])
    db_session.commit()
    return office


@pytest.fixture()
def copied(db_session, seeded):
    """A master copy: the seed copied it from master office 9001."""
    org = seeded["org"]
    turn_on_specialty_links(org)
    db_session.flush()
    office = _office(db_session, seeded["org"], name="Master Name Cardiology", core_source_id=9001)
    db_session.commit()
    return office


def _name(db_session, office_id):
    db_session.expire_all()
    return db_session.get(Office, office_id).provider_name


# ─── What "matched" means ────────────────────────────────────────────────────

def test_unmatched_own_office_is_not_matched(db_session, own):
    assert office_rename.matched_to_master(db_session, own) is False


def test_master_copy_is_matched(db_session, copied):
    assert office_rename.matched_to_master(db_session, copied) is True


# ─── The record tells the app whether to offer the box ───────────────────────

def test_record_says_own_unmatched_office_is_renamable(client, own):
    r = client.get(f"/offices/{own.id}", headers=STAFF)
    assert r.status_code == 200
    assert r.json()["name_editable"] is True


@pytest.mark.parametrize("which", ["copied"])
def test_record_says_matched_office_is_not_renamable(client, request, which):
    office = request.getfixturevalue(which)
    r = client.get(f"/offices/{office.id}", headers=STAFF)
    assert r.status_code == 200
    assert r.json()["name_editable"] is False


# ─── Direct edit (steward) ───────────────────────────────────────────────────

def test_patch_renames_own_unmatched_office(client, db_session, own):
    r = client.patch(f"/offices/{own.id}", json={"provider_name": NEW_NAME}, headers=STEWARD)
    assert r.status_code == 200, r.text
    assert r.json()["provider_name"] == NEW_NAME
    assert _name(db_session, own.id) == NEW_NAME


@pytest.mark.parametrize("which", ["copied"])
def test_patch_refuses_rename_of_matched_office(client, db_session, request, which):
    office = request.getfixturevalue(which)
    before = office.provider_name
    r = client.patch(f"/offices/{office.id}", json={"provider_name": NEW_NAME}, headers=STEWARD)
    assert r.status_code == 409
    assert r.json()["detail"] == office_rename.MATCHED_NAME_REFUSED
    assert NEW_NAME not in r.text
    assert _name(db_session, office.id) == before


def test_patch_resending_the_same_name_on_matched_office_passes(client, copied):
    r = client.patch(f"/offices/{copied.id}",
                     json={"provider_name": copied.provider_name, "booking_delay": "2 weeks"}, headers=STEWARD)
    assert r.status_code == 200, r.text


def test_patch_other_fields_of_matched_office_still_save(client, copied):
    r = client.patch(f"/offices/{copied.id}", json={"booking_delay": "3 weeks"}, headers=STEWARD)
    assert r.status_code == 200, r.text


def test_patch_cannot_rename_another_clinics_office(client, db_session, tenant_pair):
    b_office = tenant_pair["b"]["office"]
    before = b_office.provider_name
    r = client.patch(f"/offices/{b_office.id}", json={"provider_name": NEW_NAME}, headers=STEWARD)
    assert r.status_code == 404
    assert _name(db_session, b_office.id) == before


def test_other_clinic_cannot_rename_this_clinics_office(client, db_session, tenant_pair, own):
    r = client.patch(f"/offices/{own.id}", json={"provider_name": NEW_NAME}, headers=B_STEWARD)
    assert r.status_code == 404
    assert _name(db_session, own.id) == "ESHC-02"


# ─── Change requests (staff suggest, steward approves) ───────────────────────

def _submit(client, office_id, name=NEW_NAME, headers=STAFF):
    return client.post("/change-requests", headers=headers, json={
        "change_type": "update", "office_id": office_id, "payload": {"provider_name": name},
        "changes_summary": "Office name"})


def test_request_renames_own_unmatched_office_after_approval(client, db_session, own):
    r = _submit(client, own.id)
    assert r.status_code == 201, r.text
    assert _name(db_session, own.id) == "ESHC-02"  # nothing changes before review
    a = client.post(f"/change-requests/{r.json()['id']}/approve", headers=STEWARD)
    assert a.status_code == 200, a.text
    assert _name(db_session, own.id) == NEW_NAME


@pytest.mark.parametrize("which", ["copied"])
def test_request_refuses_rename_of_matched_office(client, db_session, request, which):
    office = request.getfixturevalue(which)
    r = _submit(client, office.id)
    assert r.status_code == 409
    assert r.json()["detail"] == office_rename.MATCHED_NAME_REFUSED
    assert db_session.query(ChangeRequest).filter(ChangeRequest.office_id == office.id,
                                                  ChangeRequest.change_type == "update").count() == 0


def test_request_cannot_name_another_clinics_office(client, db_session, tenant_pair):
    b_office = tenant_pair["b"]["office"]
    count = db_session.query(ChangeRequest).filter(ChangeRequest.office_id == b_office.id).count
    before = count()
    r = _submit(client, b_office.id)
    assert r.status_code == 404
    assert count() == before
    assert _name(db_session, b_office.id) == tenant_pair["b"]["office"].provider_name


def test_bulk_request_refuses_a_name_when_any_office_is_matched(client, own, copied):
    r = client.post("/change-requests", headers=STAFF, json={
        "change_type": "bulk_update", "office_ids": [own.id, copied.id],
        "payload": {"provider_name": NEW_NAME}, "changes_summary": "Office name"})
    assert r.status_code == 409


def test_approval_refuses_when_office_was_matched_since_filing(client, db_session, seeded, own):
    r = _submit(client, own.id)
    assert r.status_code == 201, r.text
    own.core_source_id = 9005  # matched to a master office after filing
    db_session.commit()
    a = client.post(f"/change-requests/{r.json()['id']}/approve", headers=STEWARD)
    assert a.status_code == 409
    db_session.expire_all()
    assert db_session.get(ChangeRequest, r.json()["id"]).status == "Pending"
    assert _name(db_session, own.id) == "ESHC-02"


def test_rule_refuses_an_office_of_another_organization(db_session, tenant_pair):
    b_office = tenant_pair["b"]["office"]
    with pytest.raises(Exception) as err:
        office_rename.refuse_matched_rename(db_session, tenant_pair["a"]["org"].id, [b_office], NEW_NAME)
    assert getattr(err.value, "status_code", None) == 404


@pytest.mark.parametrize("door", ["patch", "request"])
def test_blank_name_is_refused(client, db_session, own, door):
    if door == "patch":
        r = client.patch(f"/offices/{own.id}", json={"provider_name": "   "}, headers=STEWARD)
    else:
        r = _submit(client, own.id, name="   ")
    assert r.status_code == 400  # PATCH: the office-field rule already refuses it; a request: this module's
    assert _name(db_session, own.id) == "ESHC-02"
