from datetime import datetime

from app.models import Office, Organization, PersonalNote

from .conftest import auth_headers


def test_personal_notes_are_private_to_the_author(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    client.post(f"/notes/{office_id}", json={"text": "staff's private note"}, headers=auth_headers("staff@example.org"))
    client.post(f"/notes/{office_id}", json={"text": "steward's private note"}, headers=auth_headers("steward@example.org"))

    staff_notes = client.get(f"/notes/{office_id}", headers=auth_headers("staff@example.org")).json()
    steward_notes = client.get(f"/notes/{office_id}", headers=auth_headers("steward@example.org")).json()

    assert [n["text"] for n in staff_notes] == ["staff's private note"]
    assert [n["text"] for n in steward_notes] == ["steward's private note"]


def test_notes_cannot_be_attached_to_or_read_from_another_orgs_office(client, db_session, seeded):
    other_org = Organization(name="Other Org", slug="other-org")
    db_session.add(other_org)
    db_session.flush()
    other_office = Office(org_id=other_org.id, provider_name="Other Org Clinic", specialty="Cardiology")
    db_session.add(other_office)
    db_session.commit()

    resp = client.post(f"/notes/{other_office.id}", json={"text": "leaked note"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 404

    resp = client.get(f"/notes/{other_office.id}", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 404


def test_list_my_notes_spans_offices_and_carries_the_provider(client, seeded):
    pdvc = seeded["offices"]["cardio_pdvc"].id
    new_berlin = seeded["offices"]["cardio_cranston"].id
    client.post(f"/notes/{pdvc}", json={"text": "ask for Dana"}, headers=auth_headers("staff@example.org"))
    client.post(f"/notes/{new_berlin}", json={"text": "fax is the fast route"}, headers=auth_headers("staff@example.org"))

    resp = client.get("/notes", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    rows = resp.json()
    assert {r["text"] for r in rows} == {"ask for Dana", "fax is the fast route"}
    # The provider travels with the note -- the whole reason this endpoint
    # exists rather than the client fetching one office per row.
    by_text = {r["text"]: r for r in rows}
    assert by_text["ask for Dana"]["provider_name"] == "Dunholt Cardiology"
    assert by_text["ask for Dana"]["office_id"] == pdvc
    assert by_text["fax is the fast route"]["provider_name"] == "Rivenmoor Cardio"
    assert all(r["updated_at"] is None for r in rows)


def test_list_my_notes_excludes_other_users_notes(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    client.post(f"/notes/{office_id}", json={"text": "mine"}, headers=auth_headers("staff@example.org"))
    client.post(f"/notes/{office_id}", json={"text": "theirs"}, headers=auth_headers("steward@example.org"))

    rows = client.get("/notes", headers=auth_headers("staff@example.org")).json()
    assert [r["text"] for r in rows] == ["mine"]


def test_list_my_notes_hides_notes_on_another_orgs_office(client, db_session, seeded):
    """personal_notes has no org_id -- the office join is the only thing scoping
    a note to a tenant, so it gets its own test."""
    other_org = Organization(name="Other Org", slug="other-org")
    db_session.add(other_org)
    db_session.flush()
    other_office = Office(org_id=other_org.id, provider_name="Other Org Clinic", specialty="Cardiology")
    db_session.add(other_office)
    db_session.flush()
    db_session.add(PersonalNote(user_id=seeded["users"]["staff"].id, office_id=other_office.id, text="leaked"))
    db_session.commit()

    rows = client.get("/notes", headers=auth_headers("staff@example.org")).json()
    assert rows == []


def test_editing_a_note_records_that_it_was_edited(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    note = client.post(f"/notes/{office_id}", json={"text": "orignal"},
                        headers=auth_headers("staff@example.org")).json()
    assert note["updated_at"] is None

    resp = client.patch(f"/notes/item/{note['id']}", json={"text": "original"},
                        headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["text"] == "original"
    assert resp.json()["updated_at"] is not None


def test_a_note_can_only_be_edited_or_deleted_by_its_author(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    note = client.post(f"/notes/{office_id}", json={"text": "staff's note"},
                        headers=auth_headers("staff@example.org")).json()

    # 404 rather than 403 -- there is nothing to tell the caller about a note
    # that isn't theirs, including that it exists.
    assert client.patch(f"/notes/item/{note['id']}", json={"text": "tampered"},
                        headers=auth_headers("steward@example.org")).status_code == 404
    assert client.delete(f"/notes/item/{note['id']}",
                          headers=auth_headers("steward@example.org")).status_code == 404
    assert client.get(f"/notes/{office_id}", headers=auth_headers("staff@example.org")).json()[0]["text"] == "staff's note"


def test_deleting_a_note_removes_it(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    note = client.post(f"/notes/{office_id}", json={"text": "temporary"},
                        headers=auth_headers("staff@example.org")).json()

    assert client.delete(f"/notes/item/{note['id']}", headers=auth_headers("staff@example.org")).status_code == 204
    assert client.get("/notes", headers=auth_headers("staff@example.org")).json() == []
    assert client.delete(f"/notes/item/{note['id']}", headers=auth_headers("staff@example.org")).status_code == 404


def test_a_note_cannot_be_blank(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.post(f"/notes/{office_id}", json={"text": "   "},
                        headers=auth_headers("staff@example.org")).status_code == 400

    note = client.post(f"/notes/{office_id}", json={"text": "real"},
                        headers=auth_headers("staff@example.org")).json()
    assert client.patch(f"/notes/item/{note['id']}", json={"text": ""},
                         headers=auth_headers("staff@example.org")).status_code == 400


# --- typed query parameters --------------------------------
#
# `people` (was `user_ids`) was previously `list[str]`, so any fuzzed value reached the ORM
# filter unchecked. Typed as `list[UUID]`, a malformed entry must answer a
# clean 422 -- never a 500 -- and a well-formed list must keep working (the
# test above).
