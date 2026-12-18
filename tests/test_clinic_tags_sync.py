"""Typed tags for a held clinic.

Once a held clinic's tags are switched on, an office edit keeps its tags in
step with its subspecialty text — tags only. Switch off: every held save
writes exactly what it wrote before the feature (no tag row touched). Switch on: adding
a token links its tag, removing a token unlinks it, and the writers
(create, direct edit, approve add_offices / add_office / update, catalog
rename / delete / merge, specialty-rename token carry, snapshot restore)
re-link from the new text given the cell from BEFORE the write.
Fictional fixture data only.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app import clinic_tags
from app.db import get_db
from app.main import app
from app.models import (
    ChangeRequest,
    Office,
    OfficeSubspecialty,
    OfficeTag,
    Organization,
    Role,
    Specialty,
    Subspecialty,
    Tag,
    User,
)

from .conftest import auth_headers

SLEEP_KEY = "subspecialty:sleep-medicine"
ECHO_KEY = "test:echocardiography"


def _user(db_session, org, name, role=Role.steward):
    email = f"{name}@tagsync.example.org"
    db_session.add(User(
        org_id=org.id, username=name, email=email,
        auth_email=email, role=role,
    ))
    db_session.flush()
    return email


@pytest.fixture()
def held(db_session):
    """A held clinic (no grant, switch off)."""
    org = Organization(name="Tags Sync Fixture Clinic", slug="tags-sync-fixture-clinic")
    db_session.add(org)
    db_session.flush()
    steward = _user(db_session, org, "syncsteward", Role.steward)
    staff = _user(db_session, org, "syncstaff", Role.staff)
    owner = _user(db_session, org, "syncowner", Role.owner)
    db_session.commit()
    return {"org": org, "steward": steward, "staff": staff, "owner": owner}


@pytest.fixture()
def api(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _switch_on(db_session, org):
    org.typed_tags = True
    db_session.commit()


def _office(db_session, org_id, name, sub=""):
    o = Office(org_id=org_id, provider_name=name, subspecialty=sub)
    db_session.add(o)
    db_session.flush()
    return o


def _tag(db_session, org_id, name, tag_type, key=None):
    t = Tag(org_id=org_id, name=name, tag_type=tag_type, vocab_key=key)
    db_session.add(t)
    db_session.flush()
    return t


def _link(db_session, org_id, office_id, tag_id, url="", cls=""):
    db_session.add(OfficeTag(
        org_id=org_id, office_id=office_id, tag_id=tag_id,
        source_url=url, source_class=cls))
    db_session.flush()


def _linked_names(db_session, org_id, office_id):
    links = db_session.query(OfficeTag).filter(
        OfficeTag.org_id == org_id, OfficeTag.office_id == office_id).all()
    names = []
    for link in links:
        tag = db_session.query(Tag).filter(
            Tag.org_id == org_id, Tag.id == link.tag_id).first()
        names.append(tag.name)
    return sorted(names)


def _counts(db_session, org_id):
    return (
        db_session.query(Tag).filter(Tag.org_id == org_id).count(),
        db_session.query(OfficeTag).filter(OfficeTag.org_id == org_id).count(),
    )


def _cr(db_session, org_id, staff_id, change_type, payload, office_id=None):
    cr = ChangeRequest(
        org_id=org_id, submitted_by=staff_id, change_type=change_type,
        office_id=office_id, payload=payload, changes_summary="",
        status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    return cr


# ─── Switch off: held saves write exactly what they wrote before ──────────

def test_off_create_writes_no_tag_rows(api, db_session, held):
    org = held["org"]
    resp = api.post(
        "/offices",
        json={"provider_name": "Fixture Sleep Office", "subspecialty": "Sleep, Echocardiography"},
        headers=auth_headers(held["steward"]),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["subspecialty"] == "Sleep, Echocardiography"
    db_session.expire_all()
    assert _counts(db_session, org.id) == (0, 0)


def test_off_direct_edit_leaves_tag_rows_alone(api, db_session, held):
    org = held["org"]
    o = _office(db_session, org.id, "Fixture Edit Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.patch(
        f"/offices/{o.id}",
        json={"subspecialty": "Sleep, Echocardiography"},
        headers=auth_headers(held["steward"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["subspecialty"] == "Sleep, Echocardiography"
    db_session.expire_all()
    # The held path writes text only: the old link stays, and no
    # Echocardiography tag is created.
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    assert _counts(db_session, org.id) == (1, 1)


def test_off_approve_update_writes_no_tag_rows(api, db_session, held):
    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    o = _office(db_session, org.id, "Fixture CR Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    cr = _cr(db_session, org.id, users["syncstaff"].id, "update",
             {"subspecialty": "Echocardiography"}, office_id=o.id)
    resp = api.post(f"/change-requests/{cr.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Echocardiography"
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    assert _counts(db_session, org.id) == (1, 1)


def test_off_approve_add_office_writes_no_tag_rows(api, db_session, held):
    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    cr = _cr(db_session, org.id, users["syncstaff"].id, "add_office",
             {"provider_name": "Fixture Added Office", "subspecialty": "Sleep"})
    resp = api.post(f"/change-requests/{cr.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    added = db_session.query(Office).filter(
        Office.org_id == org.id, Office.provider_name == "Fixture Added Office").one()
    assert added.subspecialty == "Sleep"
    assert _counts(db_session, org.id) == (0, 0)


def test_off_approve_add_offices_writes_no_tag_rows(api, db_session, held):
    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    cr = _cr(db_session, org.id, users["syncstaff"].id, "add_offices",
             {"provider_name": "Fixture Site Office", "subspecialty": "Sleep",
              "locations": [{"location": "Synthville", "region": "Synth County"},
                            {"location": "Quilltown", "region": "Synth County"}]})
    resp = api.post(f"/change-requests/{cr.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    sites = db_session.query(Office).filter(
        Office.org_id == org.id, Office.provider_name == "Fixture Site Office").all()
    assert len(sites) == 2
    assert {o.subspecialty for o in sites} == {"Sleep"}
    assert _counts(db_session, org.id) == (0, 0)


# ─── Switch on: saves keep tags in step with the text ────────────────────

def test_on_create_links_a_new_library_tag(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    resp = api.post(
        "/offices",
        json={"provider_name": "Fixture Sleep Office", "subspecialty": "Sleep"},
        headers=auth_headers(held["steward"]),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["subspecialty"] == "Sleep"
    db_session.expire_all()
    tag = db_session.query(Tag).filter(Tag.org_id == org.id).one()
    # A new vocabulary tag reads like `_find_or_create_tag`'s row.
    assert (tag.name, tag.tag_type, tag.vocab_key) == (
        "Sleep Medicine", "subspecialty", SLEEP_KEY)
    assert tag.abbreviation == "" and tag.subspecialty_id is None
    office_id = resp.json()["id"]
    assert _linked_names(db_session, org.id, office_id) == ["Sleep Medicine"]


def test_on_old_spelling_resolves_to_the_library_tag(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Pedi Office", "Zebra Therapy")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Pedi Therapy"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    tag = db_session.query(Tag).filter(Tag.org_id == org.id).one()
    assert (tag.name, tag.tag_type, tag.vocab_key) == (
        "Pediatric Counseling and Therapy", "service",
        "service:pediatric-counseling-and-therapy")
    assert _linked_names(db_session, org.id, o.id) == ["Pediatric Counseling and Therapy"]


def test_on_clinic_mark_links_by_name(api, db_session, held, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    org = held["org"]
    _switch_on(db_session, org)
    mark = _tag(db_session, org.id, "Zebra Therapy", "subspecialty")
    o = _office(db_session, org.id, "Fixture Mark Office", "")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Zebra Therapy"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Zebra Therapy"]
    assert _counts(db_session, org.id) == (1, 1)
    assert mark.id == db_session.query(Tag).filter(Tag.org_id == org.id).one().id


def test_on_remove_token_unlinks_it(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Two Token Office", "Sleep")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Sleep, Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography", "Sleep Medicine"]
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Sleep"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    # The tag row survives; only the link goes.
    assert db_session.query(Tag).filter(Tag.org_id == org.id).count() == 2


def test_on_sourced_link_survives_a_removed_token(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Sourced Office", "Sleep, Echocardiography")
    echo = _tag(db_session, org.id, "Echocardiography", "test", ECHO_KEY)
    _link(db_session, org.id, o.id, echo.id,
          url="https://example.org/program", cls="official-site")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Sleep"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography", "Sleep Medicine"]


def test_on_never_in_text_link_survives(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Quill Office", "Sleep")
    quill = _tag(db_session, org.id, "Quill Mark", "subspecialty")
    _link(db_session, org.id, o.id, quill.id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography", "Quill Mark"]


def test_on_unresolvable_token_changes_nothing(api, db_session, held, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Zebra Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Sleep, Zebra Therapy"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    assert _counts(db_session, org.id) == (1, 1)


def test_sync_previous_none_deletes_nothing(db_session, held):
    """`previous_text` None (a new office) never deletes — direct unit."""
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Fresh Office", "Echocardiography")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    assert clinic_tags.sync_office_tags(db_session, org.id, o, None) is True
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography", "Sleep Medicine"]


def test_sync_leaves_text_and_updated_at_untouched(db_session, held):
    """The worker writes tags and links only — never the office row."""
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Untouched Office", "Sleep")
    db_session.commit()
    before_sub, before_updated = o.subspecialty, o.updated_at
    assert clinic_tags.sync_office_tags(db_session, org.id, o, "") is True
    db_session.expire_all()
    again = db_session.get(Office, o.id)
    assert again.subspecialty == before_sub
    assert again.updated_at == before_updated
    assert db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id).count() == 0


# The hook runs with the cell from BEFORE the write — through the
# routes, a removed token's link is gone.
def test_on_update_office_removes_the_stale_link(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Stale Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]


def test_on_approved_update_removes_the_stale_link(api, db_session, held):
    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Stale CR Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    cr = _cr(db_session, org.id, users["syncstaff"].id, "update",
             {"subspecialty": "Echocardiography"}, office_id=o.id)
    resp = api.post(f"/change-requests/{cr.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Echocardiography"
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]


def test_on_approve_add_office_and_add_offices_link_tags(api, db_session, held):
    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    _switch_on(db_session, org)
    cr = _cr(db_session, org.id, users["syncstaff"].id, "add_office",
             {"provider_name": "Fixture Added Office", "subspecialty": "Sleep"})
    resp = api.post(f"/change-requests/{cr.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    cr2 = _cr(db_session, org.id, users["syncstaff"].id, "add_offices",
              {"provider_name": "Fixture Site Office", "subspecialty": "Pedi Therapy",
               "locations": [{"location": "Synthville", "region": "Synth County"},
                             {"location": "Quilltown", "region": "Synth County"}]})
    resp = api.post(f"/change-requests/{cr2.id}/approve", json={},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    added = db_session.query(Office).filter(
        Office.org_id == org.id, Office.provider_name == "Fixture Added Office").one()
    assert _linked_names(db_session, org.id, added.id) == ["Sleep Medicine"]
    sites = db_session.query(Office).filter(
        Office.org_id == org.id, Office.provider_name == "Fixture Site Office").all()
    assert len(sites) == 2
    for site in sites:
        assert _linked_names(db_session, org.id, site.id) == ["Pediatric Counseling and Therapy"]


# ─── Switch on: catalog writes and restores follow ───────────────────────

def test_on_catalog_delete_with_replacement_follows(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    db_session.add(Subspecialty(org_id=org.id, name="Sleep"))
    o = _office(db_session, org.id, "Fixture Delete Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.delete("/subspecialties/Sleep", params={"replacement": "Echocardiography"},
                      headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Echocardiography"
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]


def test_on_catalog_rename_follows(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    db_session.add(Subspecialty(org_id=org.id, name="Sleep"))
    o = _office(db_session, org.id, "Fixture Rename Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.patch("/subspecialties/rename",
                     json={"old_value": "Sleep", "new_value": "Electrophysiology"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Electrophysiology"
    # The new name is a standard name, so the
    # carried token links its library tag (the old Sleep link is gone).
    assert _linked_names(db_session, org.id, o.id) == ["Electrophysiology"]
    assert db_session.query(Tag).filter(Tag.org_id == org.id).count() == 2


def test_on_catalog_merge_follows(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    db_session.add(Subspecialty(org_id=org.id, name="Sleep"))
    db_session.add(Subspecialty(org_id=org.id, name="Echocardiography"))
    o = _office(db_session, org.id, "Fixture Merge Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Sleep"], "target_value": "Echocardiography"},
                    headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Echocardiography"
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]


def test_off_catalog_rename_writes_nothing_extra(api, db_session, held):
    org = held["org"]
    db_session.add(Subspecialty(org_id=org.id, name="Sleep"))
    o = _office(db_session, org.id, "Fixture Off Rename Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    resp = api.patch("/subspecialties/rename",
                     json={"old_value": "Sleep", "new_value": "Electrophysiology"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Electrophysiology"
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    assert _counts(db_session, org.id) == (1, 1)


def test_on_specialty_rename_carries_tokens_and_keeps_keyed_names(api, db_session, held):
    org = held["org"]
    _switch_on(db_session, org)
    db_session.add(Specialty(org_id=org.id, name="Diabetes"))
    db_session.add(Subspecialty(org_id=org.id, name="Diabetes"))
    o = _office(db_session, org.id, "Fixture Carry Office", "Diabetes")
    o.specialty = "Diabetes"
    keyed = _tag(db_session, org.id, "Diabetes", "subspecialty", "subspecialty:diabetes")
    keyless = _tag(db_session, org.id, "Diabetes", "service")
    _link(db_session, org.id, o.id, keyed.id)
    db_session.commit()
    resp = api.patch("/specialties/rename",
                     json={"old_value": "Diabetes", "new_value": "Endocrinology"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    # The keyed tag keeps its library name; the key-less mark is renamed.
    names = {t.id: t.name for t in db_session.query(Tag).filter(Tag.org_id == org.id).all()}
    assert names[keyed.id] == "Diabetes"
    assert names[keyless.id] == "Endocrinology"
    # The same-named subspecialty's tokens were carried, and links follow:
    # the old keyed link is gone, and the carried token links the renamed
    # key-less mark by name.
    assert db_session.get(Office, o.id).subspecialty == "Endocrinology"
    assert _linked_names(db_session, org.id, o.id) == ["Endocrinology"]


def test_follow_rename_off_and_links_on_rename_as_today(db_session, held):
    """Switch off, and every links-on org: a keyed tag is renamed."""

    from app import label_follow

    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    steward = users["syncsteward"]
    db_session.add(Subspecialty(org_id=org.id, name="Diabetes"))
    o = _office(db_session, org.id, "Fixture Today Office", "Diabetes")
    keyed = _tag(db_session, org.id, "Diabetes", "subspecialty", "subspecialty:diabetes")
    _link(db_session, org.id, o.id, keyed.id)
    db_session.commit()
    carried = label_follow.follow_rename(
        db_session, org.id, "Diabetes", "Sugar Care", steward)
    db_session.commit()
    assert [t.name for t in carried.tags] == ["Sugar Care"]
    db_session.expire_all()
    assert db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.id == keyed.id).one().name == "Sugar Care"
    assert db_session.get(Office, o.id).subspecialty == "Sugar Care"
    # The renamed tag still matches the carried token by name: link kept.
    assert _linked_names(db_session, org.id, o.id) == ["Sugar Care"]
    # Turning links on for the clinic keeps the same rule too.
    org.specialty_links = True
    db_session.commit()
    assert clinic_tags.tags_only(db_session, org.id) is False
    carried = label_follow.follow_rename(
        db_session, org.id, "Sugar Care", "Restful Nights", steward)
    db_session.commit()
    assert [t.name for t in carried.tags] == ["Restful Nights"]
    db_session.expire_all()
    assert db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.id == keyed.id).one().name == "Restful Nights"


def test_on_snapshot_restore_follows(api, db_session, held):
    from app.snapshots import create_snapshot

    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Restore Office", "Sleep")
    db_session.commit()
    snap = create_snapshot(db_session, org.id, "manual", "before the edit",
                           users["syncsteward"].id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]
    resp = api.post(f"/snapshots/{snap.id}/restore", headers=auth_headers(held["owner"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Sleep"
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]


def test_off_snapshot_restore_writes_nothing_extra(api, db_session, held):
    from app.snapshots import create_snapshot

    org = held["org"]
    users = {u.username: u for u in db_session.query(User).filter(User.org_id == org.id).all()}
    o = _office(db_session, org.id, "Fixture Off Restore Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty", SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    db_session.commit()
    snap = create_snapshot(db_session, org.id, "manual", "before the edit",
                           users["syncsteward"].id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    resp = api.post(f"/snapshots/{snap.id}/restore", headers=auth_headers(held["owner"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Sleep"
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    assert _counts(db_session, org.id) == (1, 1)


def test_links_on_org_keeps_its_own_path(api, db_session, held):
    """A links-on org: `tags_only` is false, its `_apply_subspecialty`
    path runs, ours does not."""

    from app import specialty_links

    org = held["org"]
    org.specialty_links = True
    db_session.commit()
    assert specialty_links.release1_search_applies(db_session, org.id) is True
    assert clinic_tags.tags_only(db_session, org.id) is False
    o = _office(db_session, org.id, "Fixture R1 Office", "Sleep")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "sleep"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    # The links-on tidy rewrote the cell to the canonical name.
    assert db_session.get(Office, o.id).subspecialty == "Sleep Medicine"


# ─── Switch off: statement counts pinned ──────────
# Fresh session per request (pattern `test_teams_me_statements_and_key_cache.fresh` + `_counting`),
# statements only. Every number below was measured with this exact
# fixture (switch off, held clinic holding a tag + sourceless link, and a
# links-on org); the feature must add no statement on any of these paths.

@contextmanager
def _counting(engine):
    n = [0]

    def _on(conn, cursor, statement, params, context, executemany):
        n[0] += 1

    event.listen(engine, "before_cursor_execute", _on)
    try:
        yield n
    finally:
        event.remove(engine, "before_cursor_execute", _on)


def _fresh_client(db_session):
    """A client whose every request gets its own new Session (production)."""
    engine = db_session.get_bind()
    Fresh = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def override_get_db():
        s = Fresh()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


COUNT_WRITERS = [
    "create", "edit", "approve_add_office", "approve_add_offices",
    "approve_update", "restore", "sub_rename", "sub_delete", "sub_merge",
    "specialty_rename",
]

# (writer, org kind) -> statements; pinned.
# Restore costs two more statements than a plain delete and re-insert: it
# checks once that the engine's citation table exists and reads the
# citations once, so a cited status row is kept, and puts statuses back in
# place instead of one bulk delete and re-insert.
# Every writer that recomputes a contributor standing (edit, the three
# approvals, restore) costs one more -- the recompute reads the people's
# awarded credits (`contributors.awarded_totals`, one grouped SELECT on
# contributor_awards). The other writers recompute nothing.
# specialty_rename costs four more: before anything is written the rename
# asks whether a hidden (reserved) office still carries the name and refuses
# 409 if so: the three office-id reads of `_specialty_office_ids` (text,
# specialty_id, live links) and one count of the hidden ones among them. The
# refusal must see every office the rename rewrites.
# approve_add_office on a links-on org costs four more. With the master-data
# switch on, approving an added office opens a savepoint, reads the master's
# contact values, and releases the savepoint. The submitter notice loads no
# user for other approvals (only a request carrying the auto-seed summary
# can be the engine's own).
# Create and edit answer with the office, whose insurance is rolled up with
# the clinic's insurance-node answers -- one read per session and clinic
# (app/insurance_tree_read.answers_for_org): one more each.
# specialty_rename and sub_rename cost one more each: a rename onto a
# standard name looks up, in one statement, the row the list already holds
# for it (its key or its standard spelling; the subspecialty's old row too),
# so it never mints a variant or files a keyed row under another name.
OFF_STATEMENTS = {
    ("create", "held"): 18,
    ("edit", "held"): 21,
    ("approve_add_office", "held"): 15,
    ("approve_add_offices", "held"): 15,
    ("approve_update", "held"): 15,
    ("restore", "held"): 50,
    ("sub_rename", "held"): 31,
    ("sub_delete", "held"): 35,
    ("sub_merge", "held"): 36,
    ("specialty_rename", "held"): 53,
    ("create", "r1"): 40,
    ("edit", "r1"): 37,
    ("approve_add_office", "r1"): 35,
    ("approve_add_offices", "r1"): 35,
    ("approve_update", "r1"): 31,
    ("restore", "r1"): 52,
    ("sub_rename", "r1"): 31,
    ("sub_delete", "r1"): 35,
    ("sub_merge", "r1"): 36,
    ("specialty_rename", "r1"): 53,
}


def _count_org(db_session, kind):
    from datetime import datetime, timezone

    org = Organization(name="Tags Count Clinic", slug="tags-count-clinic")
    if kind == "r1":
        org.specialty_links = True
    db_session.add(org)
    db_session.flush()
    emails = {}
    # These accounts have signed in before, so the one-time first-sign-in stamp
    # (app/auth.py) is not in the counted request; the pins count the writer
    # alone.
    signed_in = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    for name, role in (("countsteward", Role.steward),
                       ("countstaff", Role.staff),
                       ("countowner", Role.owner)):
        email = f"{name}@tagcount.example.org"
        db_session.add(User(
            org_id=org.id, username=name, email=email,
            auth_email=email, role=role, first_signed_in_at=signed_in,
        ))
        db_session.flush()
        emails[name] = email
    db_session.commit()
    return org, emails


def _count_seed(db_session, org, writer, kind):
    """Seed one writer op. Returns a context dict for `_count_run`."""
    ctx = {"org_id": org.id}
    if writer in ("edit", "approve_update", "restore", "sub_rename",
                  "sub_delete", "sub_merge"):
        sub = Subspecialty(org_id=org.id, name="Sleep") \
            if writer in ("sub_rename", "sub_delete", "sub_merge") else None
        if sub is not None:
            db_session.add(sub)
            db_session.flush()
        if writer in ("sub_delete", "sub_merge"):
            db_session.add(Subspecialty(org_id=org.id, name="Echocardiography"))
            db_session.flush()
        o = Office(org_id=org.id, provider_name="Count Sync Office",
                   subspecialty="Sleep")
        db_session.add(o)
        db_session.flush()
        ctx["office_id"] = o.id
        if kind == "held":
            t = Tag(org_id=org.id, name="Sleep Medicine",
                    tag_type="subspecialty", vocab_key=SLEEP_KEY)
            db_session.add(t)
            db_session.flush()
            db_session.add(OfficeTag(
                org_id=org.id, office_id=o.id, tag_id=t.id,
                source_url="", source_class=""))
            db_session.flush()
    if writer == "specialty_rename":
        db_session.add(Specialty(org_id=org.id, name="Diabetes"))
        db_session.add(Subspecialty(org_id=org.id, name="Diabetes"))
        db_session.flush()
        o = Office(org_id=org.id, provider_name="Count Spec Office",
                   specialty="Diabetes", subspecialty="Diabetes")
        db_session.add(o)
        db_session.flush()
        ctx["office_id"] = o.id
        if kind == "held":
            t = Tag(org_id=org.id, name="Sleep Medicine",
                    tag_type="subspecialty", vocab_key=SLEEP_KEY)
            db_session.add(t)
            db_session.flush()
            db_session.add(OfficeTag(
                org_id=org.id, office_id=o.id, tag_id=t.id,
                source_url="", source_class=""))
            db_session.flush()
    db_session.commit()
    return ctx


def _count_setup_cr(db_session, org, emails, writer):
    """The change request one approve writer needs. Returns its id."""
    staff_id = db_session.query(User).filter(
        User.org_id == org.id, User.role == Role.staff).one().id
    if writer == "approve_add_office":
        payload = {"provider_name": "Count Added Office",
                   "subspecialty": "Sleep"}
        cr = ChangeRequest(
            org_id=org.id, submitted_by=staff_id,
            change_type="add_office", office_id=None, payload=payload,
            changes_summary="", status="Pending")
    elif writer == "approve_add_offices":
        payload = {"provider_name": "Count Site Office",
                   "subspecialty": "Sleep",
                   "locations": [{"location": "Synthville",
                                  "region": "Synth County"}]}
        cr = ChangeRequest(
            org_id=org.id, submitted_by=staff_id,
            change_type="add_offices", office_id=None, payload=payload,
            changes_summary="", status="Pending")
    else:
        office_id = db_session.query(Office).filter(
            Office.org_id == org.id,
            Office.provider_name == "Count Sync Office").one().id
        cr = ChangeRequest(
            org_id=org.id, submitted_by=staff_id,
            change_type="update", office_id=office_id,
            payload={"subspecialty": "Echocardiography"},
            changes_summary="", status="Pending")
    db_session.add(cr)
    db_session.commit()
    return cr.id


def _count_run(api_client, writer, ctx, emails):
    """Run one writer op through `api_client` (the counted client)."""
    steward, owner = emails["countsteward"], emails["countowner"]
    if writer == "create":
        resp = api_client.post(
            "/offices",
            json={"provider_name": "Count Create Office",
                  "subspecialty": "Sleep"},
            headers=auth_headers(steward))
    elif writer == "edit":
        resp = api_client.patch(
            f"/offices/{ctx['office_id']}",
            json={"subspecialty": "Echocardiography"},
            headers=auth_headers(steward))
    elif writer.startswith("approve_"):
        resp = api_client.post(
            f"/change-requests/{ctx['cr_id']}/approve", json={},
            headers=auth_headers(steward))
    elif writer == "restore":
        resp = api_client.post(
            f"/snapshots/{ctx['snap_id']}/restore",
            headers=auth_headers(owner))
    elif writer == "sub_rename":
        resp = api_client.patch(
            "/subspecialties/rename",
            json={"old_value": "Sleep", "new_value": "Electrophysiology"},
            headers=auth_headers(steward))
    elif writer == "sub_delete":
        resp = api_client.delete(
            "/subspecialties/Sleep",
            params={"replacement": "Echocardiography"},
            headers=auth_headers(steward))
    elif writer == "sub_merge":
        resp = api_client.post(
            "/subspecialties/merge",
            json={"source_values": ["Sleep"],
                  "target_value": "Echocardiography"},
            headers=auth_headers(steward))
    elif writer == "specialty_rename":
        resp = api_client.patch(
            "/specialties/rename",
            json={"old_value": "Diabetes", "new_value": "Endocrinology"},
            headers=auth_headers(steward))
    else:  # pragma: no cover
        raise AssertionError(writer)
    assert resp.status_code in (200, 201), resp.text
    return resp


@pytest.mark.parametrize("kind", ["held", "r1"])
@pytest.mark.parametrize("writer", COUNT_WRITERS)
def test_off_statement_counts_pinned(api, db_session, kind, writer):
    """Switch off, every hooked writer costs its pinned statement count."""
    org, emails = _count_org(db_session, kind)
    ctx = _count_seed(db_session, org, writer, kind)
    if writer.startswith("approve_"):
        ctx["cr_id"] = _count_setup_cr(db_session, org, emails, writer)
    if writer == "restore":
        from app.snapshots import create_snapshot

        users = {u.username: u for u in db_session.query(User).filter(
            User.org_id == org.id).all()}
        snap = create_snapshot(db_session, org.id, "manual", "before",
                               users["countsteward"].id)
        db_session.commit()
        resp = api.patch(
            f"/offices/{ctx['office_id']}",
            json={"subspecialty": "Echocardiography"},
            headers=auth_headers(emails["countsteward"]))
        assert resp.status_code == 200, resp.text
        ctx["snap_id"] = snap.id
    # The catalog probe for office_insurance_status.verified_at runs once per
    # process (app.serializers caches the answer), so whichever counted writer
    # ran first paid one PRAGMA more (create-held 26 run alone, edit-held 44
    # first). Asked here, before counting, so every pin holds in any order.
    from app.serializers import insurance_verified_available

    insurance_verified_available(db_session)
    client = _fresh_client(db_session)
    try:
        with _counting(db_session.get_bind()) as n:
            _count_run(client, writer, ctx, emails)
    finally:
        app.dependency_overrides.clear()
    expected = OFF_STATEMENTS.get((writer, kind))
    assert expected is not None and n[0] == expected, (
        f"COUNT {(writer, kind)} = {n[0]} (pinned {expected})")


# ─── Switch off: every writer's rows match the pinned rows ──────────────
# One parametrized test per writer on a clinic holding a tag + sourceless
# link: dump offices, specialties, tags, office_tags, subspecialties and
# office_subspecialties (timestamps masked) and assert equal to
# the literal rows the pinned path writes.

_TS = "<ts>"
_SNAP = "<snap>"

import re as _re

from ._specialty_links import turn_on_specialty_links

_TS_LIKE = _re.compile(r"^\d{4}-\d{2}-\d{2}[T ]")


def _mask_ts(value):
    """Mask every datetime-like string (touch stamps vary run to run)."""
    if isinstance(value, dict):
        return {k: _mask_ts(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_mask_ts(v) for v in value]
    if isinstance(value, str) and _TS_LIKE.match(value):
        return _TS
    return value

# writer -> {table -> rows}. Pinned.
OFF_ROWS = {
    "create": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [],
     'offices': [{'id': 1,
                  'provider_name': 'Count Create Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Sleep',
                  'touched_at': '<ts>',
                  'touched_fields': {'provider_name': '<ts>', 'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [],
     'tags': []},
    "edit": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1, 'source_class': '', 'source_url': '', 'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Echocardiography',
                  'touched_at': '<ts>',
                  'touched_fields': {'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "approve_add_office": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [],
     'offices': [{'id': 1,
                  'provider_name': 'Count Added Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Sleep',
                  'touched_at': '<ts>',
                  'touched_fields': {'provider_name': '<ts>', 'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [],
     'tags': []},
    "approve_add_offices": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [],
     'offices': [{'id': 1,
                  'provider_name': 'Count Site Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Sleep',
                  'touched_at': '<ts>',
                  'touched_fields': {'location': '<ts>',
                                     'provider_name': '<ts>',
                                     'region': '<ts>',
                                     'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [],
     'tags': []},
    "approve_update": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1, 'source_class': '', 'source_url': '', 'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Echocardiography',
                  'touched_at': '<ts>',
                  'touched_fields': {'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "restore": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1, 'source_class': '', 'source_url': '', 'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Sleep',
                  'touched_at': '<ts>',
                  'touched_fields': {}}],
     'specialties': [],
     'subspecialties': [],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "sub_rename": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1, 'source_class': '', 'source_url': '', 'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Electrophysiology',
                  'touched_at': '<ts>',
                  'touched_fields': {'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [{'id': 1,
                         'is_active': True,
                         'name': 'Electrophysiology',
                         'specialty_id': None,
                         'vocab_key': None}],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "sub_delete": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1, 'source_class': '', 'source_url': '', 'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Echocardiography',
                  'touched_at': '<ts>',
                  'touched_fields': {'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [{'id': 2,
                         'is_active': True,
                         'name': 'Echocardiography',
                         'specialty_id': None,
                         'vocab_key': None}],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "sub_merge": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1,
                      'source_class': '',
                      'source_url': '',
                      'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Sync Office',
                  'specialty': '',
                  'specialty_id': None,
                  'subspecialty': 'Echocardiography',
                  'touched_at': '<ts>',
                  'touched_fields': {'subspecialty': '<ts>'}}],
     'specialties': [],
     'subspecialties': [{'id': 2,
                         'is_active': True,
                         'name': 'Echocardiography',
                         'specialty_id': None,
                         'vocab_key': None}],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
    "specialty_rename": {'nudges': [],
     'office_subspecialties': [],
     'office_tags': [{'office_id': 1,
                      'source_class': '',
                      'source_url': '',
                      'tag_id': 1}],
     'offices': [{'id': 1,
                  'provider_name': 'Count Spec Office',
                  'specialty': 'Endocrinology',
                  'specialty_id': None,
                  'subspecialty': 'Endocrinology',
                  'touched_at': '<ts>',
                  'touched_fields': {'specialty': '<ts>', 'subspecialty': '<ts>'}}],
     'specialties': [{'id': 1, 'is_active': True, 'name': 'Endocrinology'}],
     'subspecialties': [{'id': 1,
                         'is_active': True,
                         'name': 'Endocrinology',
                         'specialty_id': None,
                         'vocab_key': None}],
     'tags': [{'id': 1,
               'is_active': True,
               'name': 'Sleep Medicine',
               'subspecialty_id': None,
               'tag_type': 'subspecialty',
               'vocab_key': 'subspecialty:sleep-medicine'}]},
}


def _mask_detail(value):
    if isinstance(value, dict):
        return {k: (_SNAP if k == "snap" else _mask_detail(v))
                for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_mask_detail(v) for v in value]
    return value


def _dump_off(db_session, org_id):
    offices = [
        {"id": o.id, "provider_name": o.provider_name,
         "specialty": o.specialty, "subspecialty": o.subspecialty,
         "specialty_id": o.specialty_id,
         "touched_at": _TS,
         "touched_fields": _mask_ts(dict(o.touched_fields or {}))}
        for o in db_session.query(Office).filter(
            Office.org_id == org_id).order_by(Office.id).all()
    ]
    specialties = [
        {"id": s.id, "name": s.name, "is_active": s.is_active}
        for s in db_session.query(Specialty).filter(
            Specialty.org_id == org_id).order_by(Specialty.id).all()
    ]
    subspecialties = [
        {"id": s.id, "name": s.name, "specialty_id": s.specialty_id,
         "vocab_key": s.vocab_key, "is_active": s.is_active}
        for s in db_session.query(Subspecialty).filter(
            Subspecialty.org_id == org_id).order_by(Subspecialty.id).all()
    ]
    tags = [
        {"id": t.id, "name": t.name, "tag_type": t.tag_type,
         "vocab_key": t.vocab_key, "subspecialty_id": t.subspecialty_id,
         "is_active": t.is_active}
        for t in db_session.query(Tag).filter(
            Tag.org_id == org_id).order_by(Tag.id).all()
    ]
    office_tags = [
        {"office_id": link.office_id, "tag_id": link.tag_id,
         "source_url": link.source_url, "source_class": link.source_class}
        for link in db_session.query(OfficeTag).filter(
            OfficeTag.org_id == org_id).order_by(
                OfficeTag.office_id, OfficeTag.tag_id).all()
    ]
    office_subs = [
        {"office_id": link.office_id,
         "subspecialty_id": link.subspecialty_id}
        for link in db_session.query(OfficeSubspecialty).filter(
            OfficeSubspecialty.office_id.in_(
                db_session.query(Office.id).filter(
                    Office.org_id == org_id))).order_by(
                        OfficeSubspecialty.office_id,
                        OfficeSubspecialty.subspecialty_id).all()
    ]
    nudges = []  # the nudges table is gone; the pinned rows record none
    return {"offices": offices, "specialties": specialties,
            "subspecialties": subspecialties, "tags": tags,
            "office_tags": office_tags,
            "office_subspecialties": office_subs, "nudges": nudges}


@pytest.mark.parametrize("writer", COUNT_WRITERS)
def test_off_writer_rows_match_base(api, db_session, held, writer):
    """Switch off, a held save writes exactly the pinned rows."""
    import pprint

    org = held["org"]
    emails = {"countsteward": held["steward"],
              "countstaff": held["staff"], "countowner": held["owner"]}
    ctx = _count_seed(db_session, org, writer, "held")
    # The count fixture names offices "Count ..."; the dump keeps them.
    if writer.startswith("approve_"):
        ctx["cr_id"] = _count_setup_cr(db_session, org, emails, writer)
    if writer == "restore":
        from app.snapshots import create_snapshot

        users = {u.username: u for u in db_session.query(User).filter(
            User.org_id == org.id).all()}
        snap = create_snapshot(db_session, org.id, "manual", "before",
                               users["syncsteward"].id)
        db_session.commit()
        resp = api.patch(
            f"/offices/{ctx['office_id']}",
            json={"subspecialty": "Echocardiography"},
            headers=auth_headers(held["steward"]))
        assert resp.status_code == 200, resp.text
        ctx["snap_id"] = snap.id
    _count_run(api, writer, ctx, emails)
    db_session.expire_all()
    dump = _dump_off(db_session, org.id)
    expected = OFF_ROWS.get(writer)
    assert expected is not None and dump == expected, (
        f"DUMP {writer} =\n{pprint.pformat(dump)}")


# ─── restore re-links only after the catalog names are back ─────
def test_on_snapshot_restore_relinks_after_catalog_names_return(
        api, db_session, held):
    """Undo of a specialty rename carrying a key-less mark keeps the link."""
    org = held["org"]
    _switch_on(db_session, org)
    db_session.add(Specialty(org_id=org.id, name="Zebra Mark"))
    db_session.add(Subspecialty(org_id=org.id, name="Zebra Mark"))
    o = _office(db_session, org.id, "Fixture Undo Office", "Zebra Mark")
    mark = _tag(db_session, org.id, "Zebra Mark", "subspecialty")
    _link(db_session, org.id, o.id, mark.id)
    db_session.commit()
    resp = api.patch("/specialties/rename",
                     json={"old_value": "Zebra Mark",
                           "new_value": "Dermatology"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    change_id = resp.json()["change_id"]
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Dermatology"
    resp = api.post(f"/snapshots/{change_id}/restore",
                    headers=auth_headers(held["owner"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, o.id).subspecialty == "Zebra Mark"
    assert _linked_names(db_session, org.id, o.id) == ["Zebra Mark"]


# ─── no 500 when a key-less tag already holds the library name ───
def test_on_edit_reuses_keyless_tag_with_the_library_name(
        api, db_session, held):
    """A save resolving onto an existing key-less same-name tag links it."""
    org = held["org"]
    _switch_on(db_session, org)
    _tag(db_session, org.id, "Sleep Medicine", "subspecialty")
    o = _office(db_session, org.id, "Fixture Reuse Office", "")
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}", json={"subspecialty": "Sleep"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Sleep Medicine"]
    # Linked to the existing row: no library row was created.
    assert _counts(db_session, org.id) == (1, 1)


# ─── a catalog link still naming the tag keeps its link ─────────
def _catalog_named_sleep(db_session, org_id, office_id):
    sub = Subspecialty(org_id=org_id, name="Sleep", vocab_key=SLEEP_KEY)
    db_session.add(sub)
    db_session.flush()
    db_session.add(OfficeSubspecialty(
        office_id=office_id, subspecialty_id=sub.id))
    db_session.flush()
    return sub


def test_sync_keeps_link_while_catalog_link_names_it(api, db_session, held):
    """A word gone from the text stays linked while a catalog link names it."""
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Catalog Kept Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty",
                 SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    _catalog_named_sleep(db_session, org.id, o.id)
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}",
                     json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == [
        "Echocardiography", "Sleep Medicine"]


def test_sync_drops_link_when_text_and_catalog_lose_it(api, db_session, held):
    """A word gone from both the text and the catalog links is unlinked."""
    org = held["org"]
    _switch_on(db_session, org)
    o = _office(db_session, org.id, "Fixture Catalog Gone Office", "Sleep")
    sleep = _tag(db_session, org.id, "Sleep Medicine", "subspecialty",
                 SLEEP_KEY)
    _link(db_session, org.id, o.id, sleep.id)
    _catalog_named_sleep(db_session, org.id, o.id)
    db_session.commit()
    db_session.query(OfficeSubspecialty).filter(
        OfficeSubspecialty.office_id == o.id).delete()
    db_session.commit()
    resp = api.patch(f"/offices/{o.id}",
                     json={"subspecialty": "Echocardiography"},
                     headers=auth_headers(held["steward"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _linked_names(db_session, org.id, o.id) == ["Echocardiography"]
    # The tag row survives; only the link goes.
    assert db_session.query(Tag).filter(Tag.org_id == org.id).count() == 2


# ─── new library tags carry the vocabulary's short form ───────────────

def test_resolve_token_create_carries_the_vocabulary_abbreviation(
        db_session, held):
    """`resolve_token(create=True)` sets abbreviation from the vocabulary's
    short form (Physical Therapy -> "PT"); a word without one stays blank."""
    org = held["org"]
    pt = clinic_tags.resolve_token(db_session, org.id, "PT", create=True)
    db_session.commit()
    assert (pt.name, pt.tag_type, pt.vocab_key, pt.abbreviation) == (
        "Physical Therapy", "service", "service:physical-therapy", "PT")
    sleep = clinic_tags.resolve_token(db_session, org.id, "Sleep", create=True)
    db_session.commit()
    assert (sleep.name, sleep.abbreviation) == ("Sleep Medicine", "")


def test_find_or_create_tag_create_carries_the_vocabulary_abbreviation(
        db_session, held):
    """The links-on `_find_or_create_tag` sets abbreviation on the created
    library row as well."""
    from app import vocabulary
    from app.normalize_office import _find_or_create_tag
    org = held["org"]
    entry = vocabulary.load().entry("service:physical-therapy")
    assert entry is not None and entry.abbreviation == "PT"
    tag = _find_or_create_tag(db_session, org.id, entry, None)
    db_session.commit()
    assert (tag.name, tag.tag_type, tag.vocab_key, tag.abbreviation) == (
        "Physical Therapy", "service", "service:physical-therapy", "PT")


# ─── Rename-collision check in a tags-only org ─────────────────────────────

def test_rename_collision_skips_keyed_tags_in_a_tags_only_org(
        db_session, held):
    """A tags-only rename never carries a keyed tag, so a keyed tag's clash
    must not refuse it."""
    from app import label_follow
    org = held["org"]
    _switch_on(db_session, org)
    assert clinic_tags.tags_only(db_session, org.id) is True
    _tag(db_session, org.id, "Old Keyed Mark", "subspecialty",
         "subspecialty:old-keyed-mark")
    _tag(db_session, org.id, "New Mark", "subspecialty")
    db_session.commit()
    label_follow.check_rename_collision(
        db_session, org.id, "Old Keyed Mark", "New Mark")


def test_rename_collision_still_refuses_keyless_clashes_in_a_tags_only_org(
        db_session, held):
    """The skip is only for keyed tags: two key-less tags of one type
    still refuse the rename."""
    import pytest
    from fastapi import HTTPException

    from app import label_follow
    org = held["org"]
    _switch_on(db_session, org)
    _tag(db_session, org.id, "Old Plain Mark", "subspecialty")
    _tag(db_session, org.id, "New Mark", "subspecialty")
    db_session.commit()
    with pytest.raises(HTTPException) as info:
        label_follow.check_rename_collision(
            db_session, org.id, "Old Plain Mark", "New Mark")
    assert info.value.status_code == 409


def test_rename_collision_skip_stays_off_in_a_links_on_org(db_session, held):
    """Outside a tags-only org (here a links-on org) a keyed tag's clash
    still refuses the rename: the skip is for tags-only orgs alone."""

    import pytest
    from fastapi import HTTPException

    from app import label_follow, specialty_links
    org = held["org"]
    org.specialty_links = True
    db_session.commit()
    assert specialty_links.release1_search_applies(db_session, org.id) is True
    assert clinic_tags.tags_only(db_session, org.id) is False
    _tag(db_session, org.id, "Old Keyed Mark", "subspecialty",
         "subspecialty:old-keyed-mark")
    _tag(db_session, org.id, "New Mark", "subspecialty")
    db_session.commit()
    with pytest.raises(HTTPException) as info:
        label_follow.check_rename_collision(
            db_session, org.id, "Old Keyed Mark", "New Mark")
    assert info.value.status_code == 409
