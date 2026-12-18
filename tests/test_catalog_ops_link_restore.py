"""Catalog operations on rows that hold specialty links: the half-restore
risks, one test per risk, plus the `create_specialty` existing-name count.

For the delete, merge and rename cases the same op runs against all four row
kinds -- an office (text + id + links) and a practice, provider and
subspecialty (id + links): after the op the main link, the main column and
(offices) the text agree; after `POST /snapshots/{id}/restore` every link
(`is_main`, `position`, `ended_at`), the id and the text equal the before state.

Fictional fixture data only. SQLite throughout.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import specialty_links
from app.db import get_db
from app.main import app
from app.models import (
    DirectoryGroup,
    Office,
    Organization,
    Practice,
    Provider,
    Role,
    Specialty,
    Subspecialty,
    User,
)

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

AT = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)

NAMES = ("Cardiology", "Pulmonology", "Oncology", "Neurology", "Otolaryngology")

ROW_MODELS = {
    "office": Office,
    "practice": Practice,
    "provider": Provider,
    "subspecialty": Subspecialty,
}

@pytest.fixture()
def org(db_session):
    """An org with specialty links on (the save paths write links) with a catalog and users."""
    db = db_session
    org = Organization(name="Fixture Catalog Clinic", slug="fixture-catalog-clinic")
    turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    group = DirectoryGroup(org_id=org.id, name="Fixture Catalog Group")
    db.add(group)
    db.flush()
    users = {}
    for name, role in (("staff", Role.staff), ("steward", Role.steward), ("owner", Role.owner)):
        users[name] = User(org_id=org.id, username=f"cat_{name}", email=f"cat_{name}@example.org",
                           auth_email=f"cat_{name}@example.org", role=role)
        db.add(users[name])
    specs = {}
    for name in NAMES:
        specs[name] = Specialty(org_id=org.id, name=name)
        db.add(specs[name])
    db.flush()
    db.commit()
    return {"org": org, "group": group, "users": users, "specs": specs,
            "ids": {n: s.id for n, s in specs.items()}}


@pytest.fixture()
def api(db_session, org):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def held(db_session):
    """A held clinic: saves write no links."""
    db = db_session
    org = Organization(name="Fixture Held Catalog Clinic", slug="fixture-held-catalog-clinic")
    db.add(org)
    db.flush()
    users = {}
    for name, role in (("staff", Role.staff), ("steward", Role.steward), ("owner", Role.owner)):
        users[name] = User(org_id=org.id, username=f"heldcat_{name}",
                           email=f"heldcat_{name}@example.org",
                           auth_email=f"heldcat_{name}@example.org", role=role)
        db.add(users[name])
    parent = Specialty(org_id=org.id, name="Fixture Parent Specialty")
    db.add(parent)
    db.flush()
    db.commit()
    assert specialty_links.save_paths_write_links(db, org.id) is False
    return {"org": org, "users": users, "parent": parent}


@pytest.fixture()
def held_api(db_session, held):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _h(fix, who):
    return auth_headers(fix["users"][who].email)


def _plant(db_session, fix, kind, *, tag="", text="", main=None, links=()):
    """One row of `kind` with a main column and `links`.

    `links` entries read `(spec_name, is_main, position, ended)`.
    Returns the row id.
    """
    db = db_session
    oid = fix["org"].id
    ids = fix["ids"]
    main_id = ids[main] if main else None
    label = tag or main or "plain"
    if kind == "office":
        row = Office(org_id=oid, provider_name=f"Fixture {label} Office",
                     specialty=text, specialty_id=main_id, location="Fixture Town")
    elif kind == "practice":
        row = Practice(org_id=oid, group_id=fix["group"].id, name=f"Fixture {label} Practice",
                       specialty_id=main_id)
    elif kind == "provider":
        row = Provider(org_id=oid, full_name=f"Fixture {label} Provider", specialty_id=main_id)
    elif kind == "subspecialty":
        row = Subspecialty(org_id=oid, name=f"Fixture {label} Sub", specialty_id=main_id)
    else:  # pragma: no cover -- parametrized kinds only
        raise AssertionError(kind)
    db.add(row)
    db.flush()
    model, column = specialty_links.LINKS[type(row)]
    for spec_name, is_main, position, ended in links:
        db.add(model(org_id=oid, **{column: row.id}, specialty_id=ids[spec_name],
                     is_main=is_main, position=position, ended_at=AT if ended else None))
    db.commit()
    return row.id


def _links(db_session, org_id, kind, row_id):
    model = ROW_MODELS[kind]
    row = db_session.query(model).filter(model.org_id == org_id, model.id == row_id).one()
    return sorted(
        (l.specialty_id, bool(l.is_main), l.position, l.ended_at is not None)
        for l in specialty_links.links_for(db_session, org_id, row, include_ended=True)
    )


def _cols(db_session, org_id, kind, row_id):
    model = ROW_MODELS[kind]
    row = db_session.query(model).filter(model.org_id == org_id, model.id == row_id).one()
    out = {"specialty_id": row.specialty_id}
    if kind == "office":
        out["specialty"] = row.specialty
    return out


def _touched(db_session, org_id, kind, row_id):
    model = ROW_MODELS[kind]
    row = db_session.query(model).filter(model.org_id == org_id, model.id == row_id).one()
    fields = dict(row.touched_fields or {})
    at = row.touched_at.isoformat() if row.touched_at is not None else None
    return fields, at


def _op_snapshot_id(api, fix, before_ids):
    snaps = api.get("/snapshots", headers=_h(fix, "owner")).json()
    fresh = [s for s in snaps if s["id"] not in before_ids]
    assert fresh, "the catalog op must mint a snapshot"
    return sorted(fresh, key=lambda s: s["created_at"])[-1]["id"]


def _snap_ids(api, fix):
    return {s["id"] for s in api.get("/snapshots", headers=_h(fix, "owner")).json()}


def _dump(db_session, org_id):
    """Every link row of all four kinds plus every main column and office
    text -- the "database unchanged" comparison."""
    out = {}
    for _row_model, (model, column) in specialty_links.LINKS.items():
        out[model.__name__] = sorted(
            (getattr(l, column), l.specialty_id, bool(l.is_main), l.position,
             l.ended_at is not None)
            for l in db_session.query(model).filter(model.org_id == org_id).all()
        )
    cols = {}
    for kind, model in ROW_MODELS.items():
        for row in db_session.query(model).filter(model.org_id == org_id).all():
            entry = {"specialty_id": row.specialty_id}
            if kind == "office":
                entry["specialty"] = row.specialty
            cols[(kind, row.id)] = entry
    out["cols"] = cols
    return out


# ─── plain delete, the heir becomes the main ────────────────────────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_plain_delete_heir_becomes_main_and_undo_restores(db_session, org, api, kind):
    """A plain delete of a row's live main, with a second live link --
    the heir becomes the main link, the main column (and office text)
    follows it; undo restores both links, `is_main`, `position`, id, text."""
    db = db_session
    ids = org["ids"]
    if kind == "office":
        row_id = _plant(db, org, kind, text="Cardiology", main="Cardiology",
                        links=[("Cardiology", True, 0, False), ("Pulmonology", False, 1, False)])
    elif kind == "subspecialty":
        row_id = _plant(db, org, kind, main="Cardiology",
                        links=[("Cardiology", True, 0, False), ("Pulmonology", False, 1, False)])
    else:
        # A practice/provider whose main *column* names the doomed row
        # cannot be plain-deleted (the refusal): only the main *link* is
        # doomed here, so the delete proceeds and the heir takes it.
        row_id = _plant(db, org, kind, main=None,
                        links=[("Cardiology", True, 0, False), ("Pulmonology", False, 1, False)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    assert len(before_links) == 2
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Cardiology", headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    assert all(l[3] is False for l in after_links)
    cols = _cols(db, org["org"].id, kind, row_id)
    assert cols["specialty_id"] == ids["Pulmonology"]
    if kind == "office":
        assert cols["specialty"] == "Pulmonology"

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── delete with a replacement the row already holds ────────────────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_delete_with_replacement_the_row_holds(db_session, org, api, kind):
    """Delete with a replacement the row already links to -- one link,
    main on the survivor, text = replacement; undo restores both."""
    db = db_session
    ids = org["ids"]
    text = "Cardiology" if kind == "office" else ""
    row_id = _plant(db, org, kind, text=text, main="Cardiology",
                    links=[("Cardiology", True, 0, False)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Cardiology", params={"replacement": "Pulmonology"},
                      headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    cols = _cols(db, org["org"].id, kind, row_id)
    assert cols["specialty_id"] == ids["Pulmonology"]
    if kind == "office":
        assert cols["specialty"] == "Pulmonology"

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── merge two sources into a target the row holds all three of ────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_merge_three_links_into_one_and_undo_restores(db_session, org, api, kind):
    """Merge two sources into a target a row holds all three of -- one
    link left; undo restores all three, the main unchanged."""
    db = db_session
    ids = org["ids"]
    text = "Cardiology" if kind == "office" else ""
    row_id = _plant(db, org, kind, text=text, main="Cardiology",
                    links=[("Cardiology", True, 0, False), ("Oncology", False, 1, False),
                           ("Pulmonology", False, 2, False)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    assert len(before_links) == 3
    snaps = _snap_ids(api, org)

    resp = api.post("/specialties/merge",
                    json={"source_values": ["Cardiology", "Oncology"],
                          "target_value": "Pulmonology"},
                    headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    cols = _cols(db, org["org"].id, kind, row_id)
    assert cols["specialty_id"] == ids["Pulmonology"]
    if kind == "office":
        assert cols["specialty"] == "Pulmonology"

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── rename onto an existing name ───────────────────────────────────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_rename_onto_an_existing_name_moves_links_and_undo_restores(
        db_session, org, api, kind):
    """Rename onto an existing name -- the links move, the main is kept;
    undo restores."""
    db = db_session
    ids = org["ids"]
    text = "Cardiology" if kind == "office" else ""
    row_id = _plant(db, org, kind, text=text, main="Cardiology",
                    links=[("Cardiology", True, 0, False)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    snaps = _snap_ids(api, org)

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Cardiology", "new_value": "Pulmonology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    cols = _cols(db, org["org"].id, kind, row_id)
    assert cols["specialty_id"] == ids["Pulmonology"]
    if kind == "office":
        assert cols["specialty"] == "Pulmonology"

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── undo of a snapshot written before the org had links ────────────────

def _drop_link_key(db_session, org_id, key):
    """Rewrite the latest snapshot's payload without `key`, as a snapshot
    written before the org's specialties were linked reads."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import Snapshot

    snap = (db_session.query(Snapshot).filter(Snapshot.org_id == org_id)
            .order_by(Snapshot.created_at.desc()).first())
    payload = dict(snap.payload)
    payload.pop(key, None)
    snap.payload = payload
    flag_modified(snap, "payload")
    db_session.commit()
    return snap.id


def test_undo_of_a_pre_link_snapshot_is_refused_and_writes_nothing(
        db_session, org, api):
    """A payload without `practice_specialties`, restored on
    an org that now holds a live practice link on a named row -- the exact
    409, and the database unchanged (all four link tables, main columns,
    office texts)."""
    from app.models import Snapshot

    db = db_session
    oid = org["org"].id
    _plant(db, org, "office", text="Cardiology", main="Cardiology",
           links=[("Cardiology", True, 0, False)])
    practice_id = _plant(db, org, "practice", main="Cardiology",
                         links=[("Cardiology", True, 0, False)])
    assert db.query(Snapshot).filter(Snapshot.org_id == oid).count() == 0

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    sid = _drop_link_key(db, oid, "practice_specialties")
    db.expire_all()
    before = _dump(db, oid)

    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "This undo point was saved before this clinic's specialties were linked. "
        "Undoing it now would leave them out of step, so make the change again by hand."
    ), r.text
    db.expire_all()
    assert _dump(db, oid) == before
    assert _links(db, oid, "practice", practice_id) != []


def test_undo_of_a_payload_without_specialties_key_is_refused(
        db_session, org, api):
    """A payload with no
    `"specialties"` key and none of the four link keys, restored on an org
    whose office holds a link -- the exact 409, and the database unchanged."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import Snapshot

    db = db_session
    oid = org["org"].id
    office_id = _plant(db, org, "office", text="Cardiology", main="Cardiology",
                       links=[("Cardiology", True, 0, False)])
    assert _links(db, oid, "office", office_id) != []
    assert db.query(Snapshot).filter(Snapshot.org_id == oid).count() == 0

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    snap = (db.query(Snapshot).filter(Snapshot.org_id == oid)
            .order_by(Snapshot.created_at.desc()).first())
    payload = dict(snap.payload)
    assert "specialties" in payload
    for key in ("specialties", "office_specialties", "practice_specialties",
                "provider_specialties", "subspecialty_specialties"):
        payload.pop(key, None)
    snap.payload = payload
    flag_modified(snap, "payload")
    db.commit()
    sid = snap.id
    db.expire_all()
    before = _dump(db, oid)

    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "This undo point was saved before this clinic's specialties were linked. "
        "Undoing it now would leave them out of step, so make the change again by hand."
    ), r.text
    db.expire_all()
    assert _dump(db, oid) == before


def test_missing_key_with_only_ended_links_is_refused(db_session, org, api):
    """Ended links count -- a missing key with only ended
    links of that kind on a named row still refuses, writing nothing."""
    from app.models import Snapshot

    db = db_session
    oid = org["org"].id
    practice_id = _plant(db, org, "practice", main=None,
                         links=[("Cardiology", False, 0, True)])
    assert _links(db, oid, "practice", practice_id) == [
        (org["ids"]["Cardiology"], False, 0, True)]
    assert db.query(Snapshot).filter(Snapshot.org_id == oid).count() == 0

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    sid = _drop_link_key(db, oid, "practice_specialties")
    db.expire_all()
    before = _dump(db, oid)

    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "This undo point was saved before this clinic's specialties were linked. "
        "Undoing it now would leave them out of step, so make the change again by hand."
    ), r.text
    db.expire_all()
    assert _dump(db, oid) == before


def test_a_present_empty_key_clears_that_kind(db_session, org, api):
    """A present-but-empty link key is not missing -- it clears that
    kind's links on the named rows, without refusing."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import Snapshot

    db = db_session
    oid = org["org"].id
    practice_id = _plant(db, org, "practice", main="Pulmonology",
                         links=[("Pulmonology", True, 0, False), ("Cardiology", False, 1, True)])
    assert len(_links(db, oid, "practice", practice_id)) == 2

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    snap = (db.query(Snapshot).filter(Snapshot.org_id == oid)
            .order_by(Snapshot.created_at.desc()).first())
    payload = dict(snap.payload)
    assert payload["practice_specialties"] != []
    payload["practice_specialties"] = []
    snap.payload = payload
    flag_modified(snap, "payload")
    db.commit()

    r = api.post(f"/snapshots/{snap.id}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, oid, "practice", practice_id) == []


# ─── the delete refusal only fires for a main ───────────────────────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_a_non_main_link_is_dropped_silently_and_undo_restores(
        db_session, org, api, kind):
    """A row holding the deleted row only as a non-main link -- the link
    is dropped silently, the main untouched; undo restores the link."""
    db = db_session
    ids = org["ids"]
    text = "Pulmonology" if kind == "office" else ""
    row_id = _plant(db, org, kind, text=text, main="Pulmonology",
                    links=[("Pulmonology", True, 0, False), ("Cardiology", False, 1, False)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    assert len(before_links) == 2
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Cardiology", headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    assert _cols(db, org["org"].id, kind, row_id) == before_cols

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── ended links ────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["office", "practice", "provider", "subspecialty"])
def test_an_ended_link_drops_ended_and_comes_back_ended_on_undo(
        db_session, org, api, kind):
    """An ended link to the deleted row -- dropped ended, never main,
    and back ended (never main) on undo; the live main is untouched."""
    db = db_session
    ids = org["ids"]
    text = "Pulmonology" if kind == "office" else ""
    row_id = _plant(db, org, kind, text=text, main="Pulmonology",
                    links=[("Pulmonology", True, 0, False), ("Cardiology", False, 1, True)])
    before_links = _links(db, org["org"].id, kind, row_id)
    before_cols = _cols(db, org["org"].id, kind, row_id)
    assert before_links == [(ids["Cardiology"], False, 1, True),
                            (ids["Pulmonology"], True, 0, False)]
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Cardiology", headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()

    after_links = _links(db, org["org"].id, kind, row_id)
    assert [(l[0], l[1]) for l in after_links] == [(ids["Pulmonology"], True)]
    assert _cols(db, org["org"].id, kind, row_id) == before_cols

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, kind, row_id) == before_links
    assert _cols(db, org["org"].id, kind, row_id) == before_cols


# ─── create_specialty existing-name count ─────────────────────────────

def test_create_specialty_count_covers_text_and_live_links(db_session, org, api):
    """on an org with links on the existing-name count is the number of
    distinct offices with the text or a live link to the row."""
    db = db_session
    _plant(db, org, "office", tag="text only", text="Cardiology", main=None, links=[])
    _plant(db, org, "office", tag="linked only", text="Dermatology", main="Cardiology",
           links=[("Cardiology", True, 0, False)])
    _plant(db, org, "office", tag="both", text="Cardiology", main="Cardiology",
           links=[("Cardiology", True, 0, False)])
    _plant(db, org, "office", tag="ended only", text="Dermatology", main=None,
           links=[("Cardiology", False, 0, True)])

    resp = api.post("/specialties", json={"value": "cardiology"},
                    headers=_h(org, "steward"))
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["value"] == "Cardiology"
    assert body["id"] == org["ids"]["Cardiology"]
    assert body["count"] == 3


# ─── create_subspecialty with a parent ────────────────────────────

def test_subspecialty_parent_link_only_where_saves_write_links(
        db_session, org, api, held, held_api):
    """`create_subspecialty` with a parent writes the main
    `subspecialty_specialties` link through `set_specialty_ids` only when
    `save_paths_write_links`; a held clinic writes no link and its snapshot
    payload keeps dropping the empty key."""
    from app.models import SubspecialtySpecialty

    db = db_session
    # Links on: the parent link is written, main, through the link writer.
    # A new subspecialty is a standard name.
    resp = api.post("/subspecialties",
                    json={"value": "Breast Surgery",
                          "specialty_id": org["ids"]["Neurology"]},
                    headers=_h(org, "steward"))
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["id"]
    db.expire_all()
    links = db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == org["org"].id,
        SubspecialtySpecialty.subspecialty_id == new_id).all()
    assert [(l.specialty_id, l.is_main) for l in links] == [(org["ids"]["Neurology"], True)]
    row = db.query(Subspecialty).filter(Subspecialty.id == new_id).one()
    assert row.specialty_id == org["ids"]["Neurology"]

    # Held: no link row.
    resp = held_api.post("/subspecialties",
                         json={"value": "Cerebrovascular Disease",
                               "specialty_id": held["parent"].id},
                         headers=_h(held, "steward"))
    assert resp.status_code == 201, resp.text
    held_id = resp.json()["id"]
    db.expire_all()
    assert db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == held["org"].id,
        SubspecialtySpecialty.subspecialty_id == held_id).count() == 0

    # The held snapshot payload keeps dropping the empty link key.
    snap_resp = held_api.patch(
        "/specialties/rename",
        json={"old_value": "Fixture Parent Specialty",
              "new_value": "Dermatology"},
        headers=_h(held, "steward"))
    assert snap_resp.status_code == 200, snap_resp.text
    snaps = held_api.get("/snapshots", headers=_h(held, "owner")).json()
    payload = held_api.get(f"/snapshots/{snaps[0]['id']}",
                           headers=_h(held, "owner")).json()["payload"]
    assert "subspecialty_specialties" not in payload


# ─── a two-parent subspecialty keeps the other parent ───────────────────

def test_delete_of_one_parent_keeps_the_other(db_session, org, api):
    """A subspecialty under Neurology (main) and Otolaryngology -- delete
    Otolaryngology answers `parent: "kept"`, the Neurology link and
    `specialty_id` intact."""
    db = db_session
    ids = org["ids"]
    sub_id = _plant(db, org, "subspecialty", tag="scope", main="Neurology",
                    links=[("Neurology", True, 0, False), ("Otolaryngology", False, 1, False)])
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Otolaryngology", headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    scoped = resp.json()["left_as_is"]["scoped"]
    entry = next(e for e in scoped if e["id"] == sub_id)
    assert entry["parent"] == "kept", scoped
    db.expire_all()

    assert _links(db, org["org"].id, "subspecialty", sub_id) == [(ids["Neurology"], True, 0, False)]
    assert _cols(db, org["org"].id, "subspecialty", sub_id) == {"specialty_id": ids["Neurology"]}

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _links(db, org["org"].id, "subspecialty", sub_id) == [
        (ids["Neurology"], True, 0, False), (ids["Otolaryngology"], False, 1, False)]


# ─── touch stamps on a non-main-link row, restored on undo ─────────────

def test_touch_stamp_on_a_non_main_link_provider_is_restored_on_undo(
        db_session, org, api):
    """A provider holding the deleted row only as a non-main link is
    stamped `specialty` by the delete, and the stamp is restored on undo."""
    db = db_session
    oid = org["org"].id
    provider_id = _plant(db, org, "provider", main="Pulmonology",
                         links=[("Pulmonology", True, 0, False),
                                ("Cardiology", False, 1, False)])
    before = _touched(db, oid, "provider", provider_id)
    assert before == ({}, None)
    snaps = _snap_ids(api, org)

    resp = api.delete("/specialties/Cardiology", headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    stamped = _touched(db, oid, "provider", provider_id)
    assert "specialty" in stamped[0]

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _touched(db, oid, "provider", provider_id) == before


# ─── the text follows the live main link ─────────────────────

@pytest.mark.parametrize("op", ["plain", "replacement", "merge"])
def test_office_text_follows_the_live_main_link(db_session, org, api, op):
    """An office whose text is the deleted (or merged-away) name, whose
    live main link is another specialty and the deleted one a non-main link
    -- after delete (plain, with replacement) and merge, text,
    `specialty_id` and the live main link's name agree; an office with no
    links keeps today's exact-match result; undo restores all three."""
    db = db_session
    oid = org["org"].id
    ids = org["ids"]
    main_id = _plant(db, org, "office", tag="split", text="Cardiology", main="Pulmonology",
                     links=[("Pulmonology", True, 0, False), ("Cardiology", False, 1, False)])
    plain_id = _plant(db, org, "office", tag="nolink", text="Cardiology", main=None, links=[])
    before_main = (_links(db, oid, "office", main_id), _cols(db, oid, "office", main_id))
    before_plain = (_links(db, oid, "office", plain_id), _cols(db, oid, "office", plain_id))
    assert before_main[0] == [(ids["Cardiology"], False, 1, False),
                              (ids["Pulmonology"], True, 0, False)]
    snaps = _snap_ids(api, org)

    if op == "plain":
        resp = api.delete("/specialties/Cardiology", headers=_h(org, "steward"))
        plain_text = ""
    elif op == "replacement":
        resp = api.delete("/specialties/Cardiology", params={"replacement": "Oncology"},
                          headers=_h(org, "steward"))
        plain_text = "Oncology"
    else:
        resp = api.post("/specialties/merge",
                        json={"source_values": ["Cardiology"], "target_value": "Oncology"},
                        headers=_h(org, "steward"))
        plain_text = "Oncology"
    assert resp.status_code == 200, resp.text
    db.expire_all()

    assert _cols(db, oid, "office", main_id) == {"specialty_id": ids["Pulmonology"],
                                                "specialty": "Pulmonology"}
    assert _cols(db, oid, "office", plain_id) == {"specialty_id": None,
                                                 "specialty": plain_text}

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert (_links(db, oid, "office", main_id), _cols(db, oid, "office", main_id)) == before_main
    assert (_links(db, oid, "office", plain_id), _cols(db, oid, "office", plain_id)) == before_plain


def test_undo_keeps_specialty_id_on_offices_the_op_never_touched(
        db_session, org, api):
    """The restore's deletes use `synchronize_session="fetch"` because the
    restore route loads every office into the session before
    `restore_snapshot` runs (no commit in between): with the default session
    sync those already-loaded rows go stale and the put-back nulls
    `specialty_id` on offices the op never touched. A demo org with an
    office (`specialty_id` = Neurology, no link to the op's row) and a
    practice the same way -- rename Oncology to "Radiation Oncology", undo via
    the route -- both keep Neurology."""
    db = db_session
    oid = org["org"].id
    ids = org["ids"]
    office_id = _plant(db, org, "office", text="Neurology", main="Neurology", links=[])
    practice_id = _plant(db, org, "practice", main="Neurology", links=[])
    assert _links(db, oid, "office", office_id) == []
    assert _links(db, oid, "practice", practice_id) == []
    snaps = _snap_ids(api, org)

    resp = api.patch("/specialties/rename",
                     json={"old_value": "Oncology", "new_value": "Radiation Oncology"},
                     headers=_h(org, "steward"))
    assert resp.status_code == 200, resp.text
    db.expire_all()
    assert _cols(db, oid, "office", office_id) == {"specialty_id": ids["Neurology"],
                                                  "specialty": "Neurology"}
    assert _cols(db, oid, "practice", practice_id) == {"specialty_id": ids["Neurology"]}

    sid = _op_snapshot_id(api, org, snaps)
    r = api.post(f"/snapshots/{sid}/restore", headers=_h(org, "owner"))
    assert r.status_code == 200, r.text
    db.expire_all()
    assert _cols(db, oid, "office", office_id) == {"specialty_id": ids["Neurology"],
                                                  "specialty": "Neurology"}
    assert _cols(db, oid, "practice", practice_id) == {"specialty_id": ids["Neurology"]}


def test_held_catalog_ops_write_no_links_and_text_as_today(
        db_session, held, held_api):
    """Held clinics keep today's behavior exactly: catalog ops write no
    link rows and office text is today's exact-match result. Two catalog
    rows beside the fixture's parent, offices whose text is the
    deleted/source name, one scoped subspecialty each -- after plain
    delete, delete with replacement, merge and rename: 0 rows in all four
    link tables, text ""/replacement/target/new name, `specialty_id` as
    today, scoped `parent` "cleared"/"moved"; each undo answers 200 and
    restores the text."""
    from app.models import (
        OfficeSpecialty,
        PracticeSpecialty,
        ProviderSpecialty,
        SubspecialtySpecialty,
    )

    db = db_session
    hoid = held["org"].id
    parent_id = held["parent"].id

    def _held_links():
        for model in (OfficeSpecialty, PracticeSpecialty, ProviderSpecialty,
                      SubspecialtySpecialty):
            assert db.query(model).filter(model.org_id == hoid).count() == 0

    alpha = Specialty(org_id=hoid, name="Fixture Alpha")
    beta = Specialty(org_id=hoid, name="Fixture Beta")
    db.add_all([alpha, beta])
    db.flush()
    o_alpha = Office(org_id=hoid, provider_name="Fixture Alpha Office",
                     specialty="Fixture Alpha", specialty_id=alpha.id,
                     location="Fixture Town")
    o_beta = Office(org_id=hoid, provider_name="Fixture Beta Office",
                    specialty="Fixture Beta", specialty_id=beta.id,
                    location="Fixture Town")
    s_alpha = Subspecialty(org_id=hoid, name="Fixture Alpha Sub",
                           specialty_id=alpha.id)
    s_beta = Subspecialty(org_id=hoid, name="Fixture Beta Sub",
                          specialty_id=beta.id)
    db.add_all([o_alpha, o_beta, s_alpha, s_beta])
    db.commit()

    def _text(office_id):
        db.expire_all()
        return db.query(Office).filter(Office.id == office_id).one().specialty

    def _sid(office_id):
        db.expire_all()
        return db.query(Office).filter(Office.id == office_id).one().specialty_id

    def _scoped_parent(resp, sub_id):
        entry = next(e for e in resp.json()["left_as_is"]["scoped"] if e["id"] == sub_id)
        return entry["parent"]

    def _undo_ok(snaps_before, office_id, text):
        sid = _op_snapshot_id(held_api, held, snaps_before)
        r = held_api.post(f"/snapshots/{sid}/restore", headers=_h(held, "owner"))
        assert r.status_code == 200, r.text
        assert _text(office_id) == text

    # Plain delete: text cleared, id cleared, scoped parent "cleared".
    snaps = _snap_ids(held_api, held)
    resp = held_api.delete("/specialties/Fixture Alpha", headers=_h(held, "steward"))
    assert resp.status_code == 200, resp.text
    assert _text(o_alpha.id) == ""
    assert _sid(o_alpha.id) is None
    assert _scoped_parent(resp, s_alpha.id) == "cleared"
    _held_links()
    _undo_ok(snaps, o_alpha.id, "Fixture Alpha")

    # Delete with replacement: text and id move onto the survivor.
    snaps = _snap_ids(held_api, held)
    resp = held_api.delete("/specialties/Fixture Beta",
                           params={"replacement": "Fixture Parent Specialty"},
                           headers=_h(held, "steward"))
    assert resp.status_code == 200, resp.text
    assert _text(o_beta.id) == "Fixture Parent Specialty"
    assert _sid(o_beta.id) == parent_id
    assert _scoped_parent(resp, s_beta.id) == "moved"
    _held_links()
    _undo_ok(snaps, o_beta.id, "Fixture Beta")

    # Merge: text and id move onto the target.
    snaps = _snap_ids(held_api, held)
    resp = held_api.post("/specialties/merge",
                         json={"source_values": ["Fixture Alpha"],
                               "target_value": "Fixture Parent Specialty"},
                         headers=_h(held, "steward"))
    assert resp.status_code == 200, resp.text
    assert _text(o_alpha.id) == "Fixture Parent Specialty"
    assert _sid(o_alpha.id) == parent_id
    assert _scoped_parent(resp, s_alpha.id) == "moved"
    _held_links()
    _undo_ok(snaps, o_alpha.id, "Fixture Alpha")

    # Rename: text follows the new name, the id stays on the renamed row.
    snaps = _snap_ids(held_api, held)
    resp = held_api.patch("/specialties/rename",
                          json={"old_value": "Fixture Beta",
                                "new_value": "Rheumatology"},
                          headers=_h(held, "steward"))
    assert resp.status_code == 200, resp.text
    assert _text(o_beta.id) == "Rheumatology"
    assert _sid(o_beta.id) == db.query(Specialty).filter(
        Specialty.org_id == hoid, Specialty.name == "Rheumatology").one().id
    _held_links()
    _undo_ok(snaps, o_beta.id, "Fixture Beta")
