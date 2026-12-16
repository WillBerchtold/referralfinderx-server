"""Clinic separation: the private tables' second filter.

The tenant walk alone cannot build a caller for whom the owner check passes and
the tenant check has work left to do, so dropping the office join from the
private-table reads would fail no test there. This file builds that caller. A
person's note is scoped by the author's account AND by the office it sits on;
here a note written by one clinic's account sits on another clinic's office (the
shape an account that ever spanned organizations would make). Each read that joins
`offices` must keep it out of sight:

- `GET /notes` (the list; `Office.org_id == user.org_id` after the join);
- `PATCH` and `DELETE /notes/item/{id}` (`_own_note`'s join), as a 404;
- `GET /notes/{office_id}` for the other clinic's office, as a 404.

The first test proves the fixture is sensitive: the same query with the office filter
removed DOES return the row, so a read that drops the join fails the tests after it.

Saved filters and notifications carry no office; they are scoped by owner alone, and
the walk in `tests/test_tenant_isolation.py` covers them. They are checked again here
only so every private table is named in one place.

Fictional data only. These are guards that pin the filter: they fail the moment
the office join or the org filter is dropped.
"""
from sqlalchemy import select

from app.models import Notification, Office, PersonalNote, SavedFilter

from .conftest import auth_headers

SENTINEL = "FICTIONAL-CROSS-TENANT-NOTE"


def _cross_note(db, tenant_pair):
    """A's account owns a note that sits on B's office."""
    a, b = tenant_pair["a"], tenant_pair["b"]
    note = PersonalNote(user_id=a["users"]["staff"].id, office_id=b["office"].id, text=SENTINEL)
    db.add(note)
    db.commit()
    return note, a, b


def test_the_fixture_is_sensitive_a_read_without_the_office_filter_returns_the_row(
        db_session, tenant_pair):
    note, a, _ = _cross_note(db_session, tenant_pair)
    unfiltered = db_session.execute(
        select(PersonalNote).where(PersonalNote.user_id == a["users"]["staff"].id)).scalars().all()
    assert note.id in [n.id for n in unfiltered]
    with_filter = db_session.execute(
        select(PersonalNote).join(Office, Office.id == PersonalNote.office_id)
        .where(PersonalNote.user_id == a["users"]["staff"].id, Office.org_id == a["org"].id)
    ).scalars().all()
    assert note.id not in [n.id for n in with_filter]


def test_the_notes_list_never_returns_a_note_on_another_clinics_office(client, db_session, tenant_pair):
    _cross_note(db_session, tenant_pair)
    resp = client.get("/notes", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200, resp.text
    assert SENTINEL not in resp.text
    # the clinic's own note is still listed: the filter is not simply returning nothing
    own = PersonalNote(user_id=tenant_pair["a"]["users"]["staff"].id,
                       office_id=tenant_pair["a"]["office"].id, text="own fictional note")
    db_session.add(own)
    db_session.commit()
    texts = [n["text"] for n in client.get("/notes", headers=auth_headers("staff@example.org")).json()]
    assert "own fictional note" in texts and SENTINEL not in texts


def test_editing_or_deleting_a_note_on_another_clinics_office_is_a_404(client, db_session, tenant_pair):
    note, _, _ = _cross_note(db_session, tenant_pair)
    headers = auth_headers("staff@example.org")
    assert client.patch(f"/notes/item/{note.id}", json={"text": "changed"}, headers=headers).status_code == 404
    assert client.delete(f"/notes/item/{note.id}", headers=headers).status_code == 404
    db_session.expire_all()
    assert db_session.get(PersonalNote, note.id).text == SENTINEL


def test_the_other_clinics_office_answers_404_for_notes(client, db_session, tenant_pair):
    _, _, b = _cross_note(db_session, tenant_pair)
    headers = auth_headers("staff@example.org")
    assert client.get(f"/notes/{b['office'].id}", headers=headers).status_code == 404
    assert client.post(f"/notes/{b['office'].id}", json={"text": "x"}, headers=headers).status_code == 404


def test_the_other_clinics_account_sees_nothing_of_it_either(client, db_session, tenant_pair):
    _cross_note(db_session, tenant_pair)
    resp = client.get("/notes", headers=auth_headers("staff@second-tenant.example.org"))
    assert resp.status_code == 200
    assert SENTINEL not in resp.text


# --- saved filters and notifications: owner-only, named here with the notes --------------------


def test_saved_filters_and_notifications_are_owner_only(client, db_session, tenant_pair):
    a, b = tenant_pair["a"], tenant_pair["b"]
    mine = SavedFilter(user_id=b["users"]["staff"].id, name="fictional-b-only", filters={"q": "x"})
    ping = Notification(user_id=b["users"]["staff"].id, type="change_request.approved",
                        payload={"summary": "fictional-b-only"})
    db_session.add_all([mine, ping])
    db_session.commit()
    headers = auth_headers("staff@example.org")
    assert "fictional-b-only" not in client.get("/saved-filters", headers=headers).text
    assert "fictional-b-only" not in client.get("/notifications", headers=headers).text
    assert client.patch(f"/saved-filters/{mine.id}", json={"name": "x"}, headers=headers).status_code == 404
    assert client.post(f"/notifications/{ping.id}/dismiss", headers=headers).status_code == 404
    assert a["users"]["staff"].id != b["users"]["staff"].id
