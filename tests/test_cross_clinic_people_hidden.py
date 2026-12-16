"""People of another clinic stay hidden.

- The office serializer resolves a person only inside the office's own clinic:
  a verifier or closure recorder from another clinic shows as no name.
- `POST /notifications/dismiss-many` with a colleague's id answers exactly as
  with an unknown id, and changes nothing.

"""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.models import Notification, OfficeClosure, Organization, Role, User
from app.serializers import serialize_office

from .conftest import auth_headers


# --- the office serializer stays inside the office's clinic ------------------


@pytest.fixture()
def cross_org_links(db_session, seeded):
    """A planted link production writes cannot make: clinic A's office
    verified by, and its closure recorded by, a clinic B person."""
    org_b = Organization(name="Synthetic Clinic B", slug="synthetic-clinic-b-walk")
    db_session.add(org_b)
    db_session.flush()
    b_person = User(org_id=org_b.id, username="b-person", email="b@example.org",
                    auth_email="b@example.org", display_name="CANARY-ORG-B Person", role=Role.steward)
    db_session.add(b_person)
    db_session.flush()
    office = seeded["offices"]["cardio_pdvc"]
    office.verified_by_id = b_person.id
    office.verified_at = datetime.now(timezone.utc)
    office.is_closed = True
    db_session.add(OfficeClosure(office_id=office.id, closed_on=date(2026, 9, 1), reason="moved",
                                 recorded_by_id=b_person.id))
    db_session.commit()
    db_session.refresh(office)
    return {"office": office, "b_person": b_person}


def test_serializer_shows_no_name_for_another_clinics_person(cross_org_links):
    out = serialize_office(cross_org_links["office"])
    assert out["verified_by"] is None
    assert out["closure"]["recorded_by"] is None


def test_serializer_still_names_a_person_of_the_offices_own_clinic(db_session, seeded):
    office = seeded["offices"]["cardio_cranston"]
    steward = seeded["users"]["steward"]
    steward.display_name = "Own Clinic Steward"
    office.verified_by_id = steward.id
    office.is_closed = True
    db_session.add(OfficeClosure(office_id=office.id, reason="moved", recorded_by_id=steward.id))
    db_session.commit()
    db_session.refresh(office)
    out = serialize_office(office)
    assert out["verified_by"] == "Own Clinic Steward"
    assert out["closure"]["recorded_by"] == "Own Clinic Steward"


def test_office_routes_never_print_another_clinics_person(client, seeded, cross_org_links):
    office = cross_org_links["office"]
    headers = auth_headers(seeded["users"]["steward"].email)
    for path in (f"/offices/{office.id}", "/offices?include_closed=true", "/offices/closed"):
        resp = client.get(path, headers=headers)
        assert resp.status_code == 200, (path, resp.text)
        assert "CANARY-ORG-B" not in resp.text, path
        assert "b-person" not in resp.text, path
    one = client.get(f"/offices/{office.id}", headers=headers).json()
    assert one["verified_by"] is None
    assert one["closure"]["recorded_by"] is None


# --- dismiss-many with a colleague's id --------------------------------------


def test_dismiss_many_with_a_colleagues_id_answers_as_an_unknown_id(client, db_session, seeded):
    caller = seeded["users"]["staff"]
    colleague = seeded["users"]["steward"]
    theirs = Notification(user_id=colleague.id, type="change_request_approved", payload={})
    db_session.add(theirs)
    db_session.commit()
    unknown_id = theirs.id + 10_000
    headers = auth_headers(caller.email)

    with_theirs = client.post("/notifications/dismiss-many", json={"ids": [theirs.id]}, headers=headers)
    with_unknown = client.post("/notifications/dismiss-many", json={"ids": [unknown_id]}, headers=headers)

    assert with_theirs.status_code == with_unknown.status_code == 200
    assert with_theirs.json() == with_unknown.json() == []
    assert with_theirs.content == with_unknown.content
    db_session.expire_all()
    assert db_session.get(Notification, theirs.id).dismissed_at is None
