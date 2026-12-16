"""Phone and fax are stored as 262-555-0123 whatever was typed -- and only
when what was typed is a ten-digit number. See app/phone.py for the rule."""
import pytest

from app.models import ChangeRequest
from app.phone import canonical_phone, canonicalise_fields

from .conftest import auth_headers


@pytest.mark.parametrize("typed, stored", [
    ("262-555-0123", "262-555-0123"),
    ("(262) 555-0123", "262-555-0123"),
    ("262.555.0123", "262-555-0123"),
    ("262 555 0123", "262-555-0123"),
    ("2625550123", "262-555-0123"),
    ("  262-555-0123  ", "262-555-0123"),
    ("1-262-555-0123", "262-555-0123"),
    ("+1 (262) 555-0123", "262-555-0123"),
    # Not exactly ten digits: kept as typed (trimmed), never reshaped.
    ("262-555-0123 ext 4", "262-555-0123 ext 4"),
    ("262-555-012", "262-555-012"),
    ("262-555-01234", "262-555-01234"),
    ("2-262-555-0123", "2-262-555-0123"),
    ("", ""),
    ("  ", ""),
    ("call the front desk", "call the front desk"),
])
def test_canonical_phone(typed, stored):
    assert canonical_phone(typed) == stored


def test_canonical_phone_leaves_none_alone():
    assert canonical_phone(None) is None


def test_canonicalise_fields_touches_only_phone_shaped_keys_that_are_present():
    out = canonicalise_fields({"phone": "(262) 555-0123", "notes": "(262) 555-0123", "pedi": "accepted"})
    assert out == {"phone": "262-555-0123", "notes": "(262) 555-0123", "pedi": "accepted"}
    assert "fax" not in out  # absent stays absent
    assert canonicalise_fields({"fax": 12345}) == {"fax": 12345}  # not a string: untouched


def test_submitted_request_stores_the_canonical_number(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id,
        "payload": {"phone": "(262) 555-0123", "fax": "262.555.0199", "notes": "Call (262) 555-0123 first"},
    }, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 201
    payload = resp.json()["payload"]
    assert payload["phone"] == "262-555-0123"
    assert payload["fax"] == "262-555-0199"
    assert payload["notes"] == "Call (262) 555-0123 first"  # prose is not a phone field


def test_approval_writes_the_canonical_number_to_the_office(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "1 (262) 555-0123"},
    }, headers=auth_headers("staff@example.org")).json()
    approved = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    assert approved.status_code == 200
    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] == "262-555-0123"


def test_an_extension_survives_submission_and_approval_as_typed(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0123 ext 4"},
    }, headers=auth_headers("staff@example.org")).json()
    assert cr["payload"]["phone"] == "262-555-0123 ext 4"
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] == "262-555-0123 ext 4"


def test_a_new_office_lands_with_a_canonical_number(client, seeded):
    cr = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": {"provider_name": "Brand New Office", "specialty": "Podiatry", "phone": "2625550123"},
    }, headers=auth_headers("staff@example.org")).json()
    approved = client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org")).json()
    office = client.get(f"/offices/{approved['office_id']}", headers=auth_headers("staff@example.org")).json()
    assert office["phone"] == "262-555-0123"


def test_a_request_filed_before_the_rule_is_canonicalised_at_approval(client, seeded, db_session):
    """Pending requests written before the normalization rule carry numbers as typed. The
    approval path canonicalizes again, so they land in the same shape."""
    office = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload={"fax": "(262) 555-0199"}, status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    resp = client.post(f"/change-requests/{cr.id}/approve", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    row = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org")).json()
    assert row["fax"] == "262-555-0199"


def test_direct_steward_edit_and_create_are_canonicalised_too(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    edited = client.patch(f"/offices/{office_id}", json={"fax": "(262) 555-0199"},
                          headers=auth_headers("steward@example.org"))
    assert edited.status_code == 200
    assert edited.json()["fax"] == "262-555-0199"

    created = client.post("/offices", json={"provider_name": "Direct Office", "phone": "262 555 0123"},
                          headers=auth_headers("steward@example.org"))
    assert created.status_code == 201
    assert created.json()["phone"] == "262-555-0123"


def test_search_still_matches_a_canonical_number_typed_any_way(client, seeded):
    """Storage changed; matching did not. The separator-stripping search
    must still find a canonical number from a bracketed query."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    cr = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "(262) 555-0123"},
    }, headers=auth_headers("staff@example.org")).json()
    client.post(f"/change-requests/{cr['id']}/approve", headers=auth_headers("steward@example.org"))
    found = client.get("/offices", params={"search": "(262) 555-0123", "search_field": "phone"},
                       headers=auth_headers("staff@example.org")).json()
    assert any(o["id"] == office_id for o in found)
