"""A notice stays inside the clinic (a planted cross-clinic author)."""
import pytest

from app import phi_sweep
from app.models import Organization, PersonalNote, Role, User


# --- a notice stays inside the clinic -----------------------------------------


@pytest.fixture()
def cross_author(db_session, seeded):
    """A planted note on clinic A's office written by a clinic B person, a
    link production writes cannot make."""
    org_b = Organization(name="Synthetic Clinic B", slug="synthetic-clinic-b-review")
    db_session.add(org_b)
    db_session.flush()
    b_person = User(org_id=org_b.id, username="b-author", email="ba@example.org", auth_email="ba@example.org",
                    role=Role.staff)
    db_session.add(b_person)
    db_session.flush()
    note = PersonalNote(user_id=b_person.id, office_id=seeded["offices"]["cardio_pdvc"].id, text="B's note")
    db_session.add(note)
    db_session.commit()
    return {"b_person": b_person, "note": note}


def test_a_cross_clinic_author_is_never_a_notice_recipient(db_session, seeded, cross_author):
    recipients = phi_sweep._recipients_for(db_session, seeded["org"].id, cross_author["b_person"].id)
    assert cross_author["b_person"].id not in recipients
    assert recipients == [seeded["users"]["owner"].id]
