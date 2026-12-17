"""Normalize-on-save.

A known spelling becomes the canonical name on save, the office's specialty
links and subspecialty/tag links follow, and a request can name several
specialties. Fictional fixture data only.
"""
from __future__ import annotations


import pytest
from sqlalchemy import func

from app import specialty_links
from app.models import (
    Office,
    OfficeSpecialty,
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
from ._specialty_links import turn_on_specialty_links


# ─── Fixtures ─────────────────────────────────────────────────────────────

def _grant(org) -> None:
    org.specialty_links = True


@pytest.fixture()
def orgs(db_session):
    """Org A is a clinic with specialty links on (save paths write links); org B is held
    (kind tenant, purpose clinic, no grant): the earlier behavior."""
    a = Organization(name="Fixture Normalize Health", slug="fixture-normalize-health")
    b = Organization(name="Fixture Normalize Held", slug="fixture-normalize-held")
    _grant(a)
    db_session.add_all([a, b])
    db_session.flush()
    users = {}
    for org, prefix in ((a, "n_a"), (b, "n_b")):
        for role in (Role.staff, Role.steward):
            u = User(
                org_id=org.id, username=f"{prefix}_{role.name}",
                email=f"{prefix}_{role.name}@example.org",
                auth_email=f"{prefix}_{role.name}@example.org", role=role)
            db_session.add(u)
            users[f"{prefix}_{role.name}"] = u
    db_session.flush()
    db_session.commit()
    return {"a": a, "b": b, "users": users}


def _mail(prefix, role):
    return f"{prefix}_{role}@example.org"


def _links(db, org_id, office_id):
    return (
        db.query(OfficeSpecialty)
        .filter(OfficeSpecialty.org_id == org_id, OfficeSpecialty.office_id == office_id)
        .order_by(OfficeSpecialty.position).all()
    )


def _link_names(db, org_id, office_id):
    rows = _links(db, org_id, office_id)
    names = {}
    for link in rows:
        spec = db.query(Specialty).filter(
            Specialty.org_id == org_id, Specialty.id == link.specialty_id).first()
        names[spec.name] = link
    return names


def _create(client, email, **fields):
    body = {"provider_name": "Fixture Normalize Office"}
    body.update(fields)
    resp = client.post("/offices", json=body, headers=auth_headers(email))
    assert resp.status_code == 201, resp.text
    return resp.json()


def _hold(db, office_id, text):
    """Make the office already hold `text` (a name off the
    standard list passes a save only then), with no link written."""
    db.expire_all()
    db.query(Office).filter(Office.id == office_id).update({Office.specialty: text})
    db.commit()


def _submit(client, email, change_type, payload, office_id=None, office_ids=None):
    body = {"change_type": change_type, "payload": payload}
    if office_id is not None:
        body["office_id"] = office_id
    if office_ids is not None:
        body["office_ids"] = office_ids
    resp = client.post("/change-requests", json=body, headers=auth_headers(email))
    assert resp.status_code == 201, resp.text
    return resp.json()


def _approve(client, email, request_id, remap=None):
    resp = client.post(
        f"/change-requests/{request_id}/approve", json={"remap": remap or {}},
        headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sub_links(db, office_id):
    return (
        db.query(OfficeSubspecialty).filter(OfficeSubspecialty.office_id == office_id).all())


def _tag_links(db, org_id, office_id):
    return (
        db.query(OfficeTag)
        .filter(OfficeTag.org_id == org_id, OfficeTag.office_id == office_id).all())


# ─── normalize_office_fields unit shape ────────────────────────────────────

def test_normalize_known_spelling_resolves_canonical(db_session, orgs):
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    n = normalize.normalize_office_fields(db_session, org.id, {"specialty": "OBGYN"})
    assert n.fields["specialty"] == "Obstetrics and Gynecology"
    assert n.main_only == "Obstetrics and Gynecology"
    assert n.specialty_ids is None
    assert n.appended_ids == []
    assert n.unknown == [] and n.reserved == []
    row = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Obstetrics and Gynecology").first()
    assert row is not None and row.vocab_key == "specialty:obstetrics-and-gynecology"


def test_normalize_unknown_is_kept_typed_and_never_created(db_session, orgs):
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    n = normalize.normalize_office_fields(db_session, org.id, {"specialty": "Zanadu Care"})
    assert n.fields["specialty"] == "Zanadu Care"
    assert n.unknown == [{"field": "specialty", "value": "Zanadu Care"}]
    assert n.reserved == []
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Zanadu Care").first() is None


@pytest.mark.usefixtures("filled_reserved_list")
def test_normalize_reserved_is_kept_typed_never_created_or_linked(db_session, orgs):
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    n = normalize.normalize_office_fields(db_session, org.id, {"specialty": "Radiology"})
    assert n.fields["specialty"] == "Radiology"
    assert n.reserved == [{"field": "specialty", "value": "Radiology"}]
    assert n.unknown == []
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Radiology").first() is None


def test_normalize_joint_expands_main_first(db_session, orgs):
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    n = normalize.normalize_office_fields(db_session, org.id, {"specialty": "PT/OT"})
    assert n.fields["specialty"] == "Physical Therapy"
    assert n.main_only == "Physical Therapy"
    assert len(n.appended_ids) == 1
    second = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.id == n.appended_ids[0]).first()
    assert second.name == "Occupational Therapy"


def test_kept_terms_is_empty(db_session, orgs):
    normalize = pytest.importorskip("app.normalize_office")
    assert normalize.kept_terms(db_session, orgs["a"].id) == set()


# ─── Direct routes ────────────────────────────────────────────────────────

def test_create_maps_known_spelling_to_canonical_with_link(client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"), specialty="OBGYN")
    assert out["specialty"] == "Obstetrics and Gynecology"
    db_session.expire_all()
    org = orgs["a"]
    row = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Obstetrics and Gynecology").first()
    assert row is not None and row.vocab_key == "specialty:obstetrics-and-gynecology"
    links = _link_names(db_session, org.id, out["id"])
    assert set(links) == {"Obstetrics and Gynecology"}
    assert links["Obstetrics and Gynecology"].is_main is True


def test_create_unknown_kept_typed_no_row_no_link(client, db_session, orgs):
    """A new office naming a specialty off the
    standard list is refused (field only); still no row is minted. The save
    path's kept-as-typed rule itself is covered below through a name the office
    already holds."""
    resp = client.post("/offices", json={"provider_name": "Fixture Normalize Office", "specialty": "Zanadu Care"},
                       headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 400
    assert resp.json()["detail"] == {"code": "unknown_specialty", "field": "specialty"}
    db_session.expire_all()
    org = orgs["a"]
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Zanadu Care").first() is None


@pytest.mark.usefixtures("filled_reserved_list")
def test_create_reserved_kept_typed_no_row_no_link(client, db_session, orgs):
    org = orgs["a"]
    db_session.add(Specialty(org_id=org.id, name="Radiology"))
    db_session.commit()
    out = _create(client, _mail("n_a", "steward"), specialty="Radiology")
    assert out["specialty"] == "Radiology"
    db_session.expire_all()
    assert _links(db_session, org.id, out["id"]) == []


def test_update_is_idempotent_including_empty_replaces_canonical(
        client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"),
                  specialty="OBGYN", subspecialty="Consultative Cardiology")
    office_id = out["id"]
    for _ in range(2):
        resp = client.patch(
            f"/offices/{office_id}",
            json={"specialty": "Obstetrics and Gynecology",
                  "subspecialty": "Consultative Cardiology"},
            headers=auth_headers(_mail("n_a", "steward")))
        assert resp.status_code == 200, resp.text
    db_session.expire_all()
    org = orgs["a"]
    office = db_session.query(Office).filter(
        Office.id == office_id, Office.org_id == org.id).first()
    assert office.specialty == "Obstetrics and Gynecology"
    assert office.subspecialty == "Consultative Cardiology"
    links = _links(db_session, org.id, office_id)
    assert len(links) == 1 and links[0].is_main is True
    assert len(_sub_links(db_session, office_id)) == 1


def test_update_joint_sets_first_main_and_appends_rest(client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"), provider_name="Fixture Joint Office")
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialty": "PT/OT"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Physical Therapy"
    assert resp.json()["provider_name"] == "Fixture Joint Office"
    db_session.expire_all()
    links = _link_names(db_session, orgs["a"].id, out["id"])
    assert set(links) == {"Physical Therapy", "Occupational Therapy"}
    assert links["Physical Therapy"].is_main is True
    assert links["Occupational Therapy"].is_main is False


def test_create_with_specialties_list_sets_both_main_first(client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"),
                  specialties=["Oncology", "Hematology"])
    assert out["specialty"] == "Oncology"
    db_session.expire_all()
    links = _link_names(db_session, orgs["a"].id, out["id"])
    assert set(links) == {"Oncology", "Hematology"}
    assert links["Oncology"].is_main is True
    assert links["Hematology"].is_main is False


def test_old_build_single_specialty_keeps_other_links(client, db_session, orgs):
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"), specialties=["Cardiology", "Pulmonology"])
    office_id = out["id"]
    db_session.expire_all()
    # A second link found by the data engine stays when an older client names only the main.
    resp = client.patch(
        f"/offices/{office_id}", json={"specialty": "Oncology"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    # The main is replaced; every other link (Pulmonology included) is kept.
    links = _link_names(db_session, org.id, office_id)
    assert set(links) == {"Oncology", "Pulmonology"}
    assert links["Oncology"].is_main is True


def test_removing_a_specialty_from_the_list_deletes_its_link(client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"),
                  specialties=["Oncology", "Hematology"])
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialties": ["Oncology"]},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    links = _link_names(db_session, orgs["a"].id, out["id"])
    assert set(links) == {"Oncology"}
    assert links["Oncology"].is_main is True


def test_main_must_be_first_in_the_list(client, db_session, orgs):
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    resp = client.patch(
        f"/offices/{out['id']}",
        json={"specialty": "Hematology", "specialties": ["Oncology", "Hematology"]},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "The main specialty must be the first in the list."
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.specialty == "Cardiology"


# ─── Subspecialty cell: tokens, tags, sources ─────────────────────────────

def test_subspecialty_rebuild_sets_subspecialty_id_and_cleans_up(client, db_session, orgs, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="Consultative Cardiology, Heart Failure")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.subspecialty == "Consultative Cardiology, Heart Failure"
    sub_row = db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id,
        Subspecialty.name == "Consultative Cardiology").first()
    assert sub_row is not None
    assert {link.subspecialty_id for link in _sub_links(db_session, out["id"])} == {sub_row.id}
    tag_links = _tag_links(db_session, org.id, out["id"])
    assert len(tag_links) == 1
    tag = db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.id == tag_links[0].tag_id).first()
    assert tag.tag_type == "subspecialty"
    assert tag.subspecialty_id == sub_row.id
    # Heart Failure is unknown: no catalog row was invented for it.
    assert db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id, Subspecialty.name == "Heart Failure").first() is None
    assert db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.name == "Heart Failure").first() is None

    resp = client.patch(
        f"/offices/{out['id']}", json={"subspecialty": "Heart Failure"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert _sub_links(db_session, out["id"]) == []
    assert _tag_links(db_session, org.id, out["id"]) == []


def test_echo_mapped_keeps_heart_failure(client, db_session, orgs, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    from app import vocabulary
    from app.vocabulary import Entry
    real_token = vocabulary.lookup_token

    def _echo_mapped(text):
        if vocabulary.normalise(text) == "echo":
            return [Entry(key="test:echocardiography", kind="test",
                          canonical="Echocardiography")]
        return real_token(text)

    monkeypatch.setattr(vocabulary, "lookup_token", _echo_mapped)
    org = orgs["a"]
    heart_failure = Subspecialty(org_id=org.id, name="Heart Failure")
    db_session.add(heart_failure)
    db_session.commit()
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="Echo, Heart Failure")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.subspecialty == "Echocardiography, Heart Failure"
    # The existing Heart Failure row's link is kept ...
    assert {link.subspecialty_id for link in _sub_links(db_session, out["id"])} == \
        {heart_failure.id}
    # ... and an Echocardiography tag link is made.
    echo_tag = db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.name == "Echocardiography").first()
    assert echo_tag is not None
    assert {link.tag_id for link in _tag_links(db_session, org.id, out["id"])} == \
        {echo_tag.id}


def test_harvest_tag_with_a_source_survives_an_unmentioned_save(
        client, db_session, orgs, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    db_session.expire_all()
    tag = Tag(org_id=org.id, tag_type="test", name="Harvest Only Panel")
    db_session.add(tag)
    db_session.flush()
    db_session.add(OfficeTag(
        org_id=org.id, office_id=out["id"], tag_id=tag.id,
        source_url="https://example.org/panel", source_class="health-system"))
    db_session.commit()
    # A save that rebuilds the tags (subspecialty sent) but never mentions
    # the engine-sourced tag leaves its sourced link alone.
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialty": "Oncology", "subspecialty": "Heart Failure"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert {link.tag_id for link in _tag_links(db_session, org.id, out["id"])} == \
        {tag.id}


def test_kept_token_is_not_rewritten(client, db_session, orgs, monkeypatch):
    normalize = pytest.importorskip("app.normalize_office")
    monkeypatch.setattr(normalize, "kept_terms", lambda db, org_id: {"my kept thing"})
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="My Kept Thing")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.subspecialty == "My Kept Thing"


def test_search_no_longer_finds_office_by_removed_token(client, db_session, orgs):
    from app.directory_search import _office_label_match
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="Consultative Cardiology")
    db_session.expire_all()
    found = db_session.query(Office).filter(
        Office.id == out["id"],
        _office_label_match(org.id, {"consultative cardiology"})).all()
    assert [o.id for o in found] == [out["id"]]
    resp = client.patch(
        f"/offices/{out['id']}", json={"subspecialty": ""},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    found = db_session.query(Office).filter(
        Office.id == out["id"],
        _office_label_match(org.id, {"consultative cardiology"})).all()
    assert found == []


# ─── Change-request paths ─────────────────────────────────────────────────

def test_cr_submit_validates_specialties_in_plain_400s(client, db_session, orgs):
    office = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    for bad in ({"specialties": "Oncology"},
                {"specialties": ["Oncology", ""]},
                {"specialties": ["Oncology"] * 11},
                {"specialties": ["O" * 201]},
                {"specialty": "Hematology", "specialties": ["Oncology", "Hematology"]}):
        resp = client.post(
            "/change-requests",
            json={"change_type": "update", "office_id": office["id"], "payload": bad},
            headers=auth_headers(_mail("n_a", "staff")))
        assert resp.status_code == 400, (bad, resp.text)
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office["id"],
              "payload": {"specialty": "Hematology",
                          "specialties": ["Oncology", "Hematology"]}},
        headers=auth_headers(_mail("n_a", "staff")))
    assert resp.json()["detail"] == "The main specialty must be the first in the list."


def test_cr_approve_update_normalizes(client, db_session, orgs):
    org = orgs["a"]
    office = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    cr = _submit(client, _mail("n_a", "staff"), "update",
                 {"specialty": "OBGYN"}, office_id=office["id"])
    _approve(client, _mail("n_a", "steward"), cr["id"])
    db_session.expire_all()
    updated = db_session.query(Office).filter(Office.id == office["id"]).first()
    assert updated.specialty == "Obstetrics and Gynecology"
    assert set(_link_names(db_session, org.id, office["id"])) == {"Obstetrics and Gynecology"}


def test_cr_approve_add_office_normalizes(client, db_session, orgs):
    org = orgs["a"]
    cr = _submit(client, _mail("n_a", "staff"), "add_office",
                 {"provider_name": "Fixture Added Office", "specialty": "OBGYN"})
    out = _approve(client, _mail("n_a", "steward"), cr["id"])
    office_id = out["office_id"]
    db_session.expire_all()
    added = db_session.query(Office).filter(Office.id == office_id).first()
    assert added.specialty == "Obstetrics and Gynecology"
    assert set(_link_names(db_session, org.id, office_id)) == {"Obstetrics and Gynecology"}


def test_cr_approve_add_offices_normalizes_each_site(client, db_session, orgs):
    org = orgs["a"]
    cr = _submit(client, _mail("n_a", "staff"), "add_offices",
                 {"provider_name": "Fixture Two Site Office", "specialty": "OBGYN",
                  "locations": [{"location": "Fixture Town A", "region": "Fixture Region"},
                                {"location": "Fixture Town B", "region": "Fixture Region"}]})
    out = _approve(client, _mail("n_a", "steward"), cr["id"])
    assert len(out["office_ids"]) == 2
    db_session.expire_all()
    for office_id in out["office_ids"]:
        office = db_session.query(Office).filter(Office.id == office_id).first()
        assert office.specialty == "Obstetrics and Gynecology"
        assert set(_link_names(db_session, org.id, office_id)) == {"Obstetrics and Gynecology"}


def test_specialties_is_a_field_never_an_insurance_plan(client, db_session, orgs):
    org = orgs["a"]
    office = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    cr = _submit(client, _mail("n_a", "staff"), "update",
                 {"specialties": ["Oncology", "Hematology"]}, office_id=office["id"])
    listing = client.get("/change-requests", headers=auth_headers(_mail("n_a", "steward")))
    assert listing.status_code == 200, listing.text
    row = next(r for r in listing.json() if r["id"] == cr["id"])
    assert row["new_values"], row
    assert all(v["kind"] != "insurance" or v["field"] != "specialties"
               for v in row["new_values"]), row["new_values"]
    assert {v["value"] for v in row["new_values"] if v["field"] == "specialties"} == \
        {"Oncology", "Hematology"}
    _approve(client, _mail("n_a", "steward"), cr["id"])
    db_session.expire_all()
    links = _link_names(db_session, org.id, office["id"])
    assert set(links) == {"Oncology", "Hematology"}
    assert links["Oncology"].is_main is True
    history = client.get(f"/offices/{office['id']}/history",
                         headers=auth_headers(_mail("n_a", "steward")))
    assert history.status_code == 200, history.text
    kinds = [c["kind"] for entry in history.json()["events"]
             for c in entry["changes"] if c["field"] == "specialties"]
    assert kinds and all(k == "field" for k in kinds)


# ─── Held clinic: unchanged behavior, byte for byte ────────────────────────

def test_held_clinic_direct_edit_keeps_typed_text_and_writes_no_links(
        client, db_session, orgs):
    org = orgs["b"]
    assert specialty_links.save_paths_write_links(db_session, org.id) is False
    out = _create(client, _mail("n_b", "steward"), specialty="Cardiology")
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialty": "OBGYN"},
        headers=auth_headers(_mail("n_b", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "OBGYN"
    db_session.expire_all()
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id).all() == []
    assert _links(db_session, org.id, out["id"]) == []


def test_held_clinic_create_and_approve_keep_earlier_behavior(client, db_session, orgs):
    org = orgs["b"]
    out = _create(client, _mail("n_b", "steward"), specialty="OBGYN")
    assert out["specialty"] == "OBGYN"
    db_session.expire_all()
    assert _links(db_session, org.id, out["id"]) == []
    assert db_session.query(Specialty).filter(Specialty.org_id == org.id).all() == []
    office = _create(client, _mail("n_b", "steward"), specialty="Cardiology")
    cr = _submit(client, _mail("n_b", "staff"), "update",
                 {"specialty": "OBGYN"}, office_id=office["id"])
    _approve(client, _mail("n_b", "steward"), cr["id"])
    db_session.expire_all()
    updated = db_session.query(Office).filter(Office.id == office["id"]).first()
    assert updated.specialty == "OBGYN"
    assert _links(db_session, org.id, office["id"]) == []
    cr = _submit(client, _mail("n_b", "staff"), "add_office",
                 {"provider_name": "Fixture Held Addition", "specialty": "OBGYN"})
    added_out = _approve(client, _mail("n_b", "steward"), cr["id"])
    db_session.expire_all()
    added = db_session.query(Office).filter(Office.id == added_out["office_id"]).first()
    assert added.specialty == "OBGYN"
    assert _links(db_session, org.id, added.id) == []


# ─── Tenancy ──────────────────────────────────────────────────────────────

def test_other_org_catalog_and_links_never_touched(client, db_session, orgs):
    org_a, org_b = orgs["a"], orgs["b"]
    other = Specialty(org_id=org_b.id, name="Cardiology")
    db_session.add(other)
    db_session.flush()
    other_office = Office(org_id=org_b.id, provider_name="Fixture Other Office",
                          specialty="Cardiology")
    db_session.add(other_office)
    db_session.commit()
    _create(client, _mail("n_a", "steward"), specialty="OBGYN")
    db_session.expire_all()
    same_name = db_session.query(Specialty).filter(
        Specialty.org_id == org_b.id, Specialty.name == "Cardiology").all()
    assert len(same_name) == 1 and same_name[0].vocab_key is None
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org_b.id,
        Specialty.name == "Obstetrics and Gynecology").first() is None
    assert _links(db_session, org_b.id, other_office.id) == []


# ─── search and save switches, renames and partial resends ────────────────────────────

def test_one_switch_moves_save_with_search(client, db_session, orgs, monkeypatch):
    """Flipping `release1_search_applies` to True for the held
    org makes OBGYN save as Obstetrics and Gynecology with a link -- one
    switch moves save and search together."""
    from app import specialty_links as _sl
    org = orgs["b"]
    assert _sl.save_paths_write_links(db_session, org.id) is False
    monkeypatch.setattr(
        _sl, "release1_search_applies", lambda db, org_id: True)
    out = _create(client, _mail("n_b", "steward"), specialty="OBGYN")
    assert out["specialty"] == "Obstetrics and Gynecology"
    db_session.expire_all()
    assert set(_link_names(db_session, org.id, out["id"])) == \
        {"Obstetrics and Gynecology"}


def test_steward_rename_wins_over_vocabulary_spelling(client, db_session, orgs):
    """A steward's rename of the keyed Cardiology row to
    "Heart Care" wins -- an old-build `specialty` save and a `specialties`
    save both keep the link with the row's own name."""
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  specialty="Cardiovascular Disease")
    db_session.expire_all()
    row = db_session.query(Specialty).filter(
        Specialty.org_id == org.id,
        Specialty.vocab_key == "specialty:cardiology").first()
    assert row is not None
    row.name = "Heart Care"
    db_session.commit()
    # Old build: only `specialty` -- the main link is never dropped.
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialty": "Cardiovascular Disease"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Heart Care"
    db_session.expire_all()
    assert set(_link_names(db_session, org.id, out["id"])) == {"Heart Care"}
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.specialty_id == row.id
    # New build: the `specialties` list saves the row's own name too.
    resp = client.patch(
        f"/offices/{out['id']}", json={"specialties": ["Cardiovascular Disease"]},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Heart Care"
    db_session.expire_all()
    assert set(_link_names(db_session, org.id, out["id"])) == {"Heart Care"}


def test_unchanged_specialty_resend_reports_no_specialties_touch(
        client, db_session, orgs):
    """Resending an unchanged specialty with a new subspecialty
    reports only `tags` -- no new `specialties` stamp to shield the field
    from data-engine upkeep."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    n = normalize.normalize_office_fields(
        db_session, org.id,
        {"specialty": "Cardiology",
         "subspecialty": "Consultative Cardiology"})
    assert normalize.apply_office_vocabulary(
        db_session, org.id, office, n) == {"tags"}
    db_session.rollback()


def test_fully_unchanged_resend_reports_no_touch(client, db_session, orgs):
    """Resending every field unchanged reports nothing."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  specialty="Cardiology",
                  subspecialty="Consultative Cardiology")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    n = normalize.normalize_office_fields(
        db_session, org.id,
        {"specialty": "Cardiology",
         "subspecialty": "Consultative Cardiology"})
    assert normalize.apply_office_vocabulary(
        db_session, org.id, office, n) == set()
    db_session.rollback()


def test_unrelated_sourceless_tag_survives_a_save(client, db_session, orgs, monkeypatch):
    """A tag link without a source that was never in the cell
    survives a save, while the removed token's own link goes."""
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed before the guard existed, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="Consultative Cardiology")
    db_session.expire_all()
    lone = Tag(org_id=org.id, tag_type="test", name="Lone Panel")
    db_session.add(lone)
    db_session.flush()
    db_session.add(OfficeTag(
        org_id=org.id, office_id=out["id"], tag_id=lone.id))
    db_session.commit()
    resp = client.patch(
        f"/offices/{out['id']}", json={"subspecialty": "Heart Failure"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert {link.tag_id for link in _tag_links(
        db_session, org.id, out["id"])} == {lone.id}
    assert _sub_links(db_session, out["id"]) == []


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_subspecialty_token_kept_as_typed(client, db_session, orgs):
    """A reserved subspecialty spelling is kept as typed -- never
    rewritten to its canonical, never linked."""
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  subspecialty="interventional radiology")
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.subspecialty == "interventional radiology"
    assert _sub_links(db_session, out["id"]) == []
    assert _tag_links(db_session, org.id, out["id"]) == []
    assert db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id,
        Subspecialty.name == "Interventional Radiology").first() is None


def test_held_clinic_specialties_only_saves_first_name_as_typed(
        client, db_session, orgs):
    """On a held clinic a `specialties`-only request saves the
    first name as typed with no links -- exactly as an old `specialty`
    save would."""
    org = orgs["b"]
    out = _create(client, _mail("n_b", "steward"),
                  specialties=["Oncology", "Hematology"])
    assert out["specialty"] == "Oncology"
    db_session.expire_all()
    assert _links(db_session, org.id, out["id"]) == []
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id).all() == []
    office = _create(client, _mail("n_b", "steward"), specialty="Cardiology")
    # A name off the list passes only when the office already holds it.
    _hold(db_session, office["id"], "Zanadu Care")
    resp = client.patch(
        f"/offices/{office['id']}",
        json={"specialties": ["Zanadu Care", "Hematology"]},
        headers=auth_headers(_mail("n_b", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Zanadu Care"
    db_session.expire_all()
    assert _links(db_session, org.id, office["id"]) == []


def test_held_clinic_approve_specialties_only_saves_first_name(
        client, db_session, orgs):
    """At the change-request door: approving a `specialties`-only
    update on a held clinic writes the first name as typed, with no links."""
    org = orgs["b"]
    office = _create(client, _mail("n_b", "steward"), specialty="Cardiology")
    cr = _submit(client, _mail("n_b", "staff"), "update",
                 {"specialties": ["Oncology", "Hematology"]},
                 office_id=office["id"])
    _approve(client, _mail("n_b", "steward"), cr["id"])
    db_session.expire_all()
    updated = db_session.query(Office).filter(Office.id == office["id"]).first()
    assert updated.specialty == "Oncology"
    assert _links(db_session, org.id, office["id"]) == []


# ─── first name is the main ──────────

def _assert_unresolved_first(client, db_session, org, office_id, typed):
    """Typed first name, no main link, later Cardiology as a NON-main link."""
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == office_id).first()
    assert office.specialty == typed
    assert office.specialty_id is None
    links = _link_names(db_session, org.id, office_id)
    assert set(links) == {"Cardiology"}
    assert links["Cardiology"].is_main is False
    assert [l for l in _links(db_session, org.id, office_id) if l.is_main] == []


def test_first_name_unknown_create_update_approve(client, db_session, orgs):
    """`["Zanadu Care", "Cardiology"]` keeps the typed text with
    no main link; Cardiology follows as a non-main link."""
    org = orgs["a"]
    # A new office cannot name it (400, field only); an office that already
    # holds the name keeps the behavior below.
    resp = client.post("/offices", json={"provider_name": "Fixture Normalize Office",
                                         "specialties": ["Zanadu Care", "Cardiology"]},
                       headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 400
    assert resp.json()["detail"] == {"code": "unknown_specialty", "field": "specialties"}
    # Update of an office already linked only to the later specialty.
    office = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    _hold(db_session, office["id"], "Zanadu Care")
    resp = client.patch(
        f"/offices/{office['id']}",
        json={"specialties": ["Zanadu Care", "Cardiology"]},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Zanadu Care"
    _assert_unresolved_first(client, db_session, org, office["id"], "Zanadu Care")
    # Change-request approval.
    target = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    _hold(db_session, target["id"], "Zanadu Care")
    cr = _submit(client, _mail("n_a", "staff"), "update",
                 {"specialties": ["Zanadu Care", "Cardiology"]},
                 office_id=target["id"])
    _approve(client, _mail("n_a", "steward"), cr["id"])
    db_session.expire_all()
    updated = db_session.query(Office).filter(Office.id == target["id"]).first()
    assert updated.specialty == "Zanadu Care"
    _assert_unresolved_first(client, db_session, org, target["id"], "Zanadu Care")


@pytest.mark.usefixtures("filled_reserved_list")
def test_first_name_reserved_create_and_update(client, db_session, orgs):
    """`["Radiology", "Cardiology"]` (Radiology reserved) keeps
    the typed text with no main link; Cardiology follows as non-main."""
    org = orgs["a"]
    out = _create(client, _mail("n_a", "steward"),
                  specialties=["Radiology", "Cardiology"])
    assert out["specialty"] == "Radiology"
    _assert_unresolved_first(client, db_session, org, out["id"], "Radiology")
    assert db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Radiology").first() is None
    office = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    resp = client.patch(
        f"/offices/{office['id']}",
        json={"specialties": ["Radiology", "Cardiology"]},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "Radiology"
    _assert_unresolved_first(client, db_session, org, office["id"], "Radiology")


# ─── duplicate keyless rows ──────

def _add_duplicate_specialties(db_session, org_id):
    db_session.add_all([
        Specialty(org_id=org_id, name="Cardiology"),
        Specialty(org_id=org_id, name="Cardiology"),
    ])
    db_session.commit()


def test_duplicate_keyless_specialty_links_nothing(client, db_session, orgs):
    """Two keyless same-name rows -- create nothing, link
    nothing, keep the typed text, flag it as unknown."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    _add_duplicate_specialties(db_session, org.id)
    n = normalize.normalize_office_fields(db_session, org.id, {"specialty": "Cardiology"})
    assert n.fields["specialty"] == "Cardiology"
    assert n.unknown == [{"field": "specialty", "value": "Cardiology"}]
    rows = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Cardiology").all()
    assert len(rows) == 2 and all(r.vocab_key is None for r in rows)
    db_session.rollback()
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    assert out["specialty"] == "Cardiology"
    db_session.expire_all()
    assert _links(db_session, org.id, out["id"]) == []
    rows = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Cardiology").all()
    assert len(rows) == 2 and all(r.vocab_key is None for r in rows)


def test_duplicate_keyless_specialty_in_list_links_nothing(client, db_session, orgs):
    """List path: `["Cardiology"]` with duplicate rows keeps
    the text with no main link."""
    org = orgs["a"]
    _add_duplicate_specialties(db_session, org.id)
    out = _create(client, _mail("n_a", "steward"), specialties=["Cardiology"])
    assert out["specialty"] == "Cardiology"
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.specialty_id is None
    assert _links(db_session, org.id, out["id"]) == []


def test_duplicate_keyless_subspecialty_links_nothing(client, db_session, orgs):
    """Two keyless same-name subspecialty rows -- the cell stays
    typed, no sub link, no tag, nothing created."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    db_session.add_all([
        Subspecialty(org_id=org.id, name="Consultative Cardiology"),
        Subspecialty(org_id=org.id, name="Consultative Cardiology"),
    ])
    db_session.commit()
    n = normalize.normalize_office_fields(
        db_session, org.id, {"subspecialty": "Consultative Cardiology"})
    assert n.fields["subspecialty"] == "Consultative Cardiology"
    assert n.unknown == [{"field": "subspecialty", "value": "Consultative Cardiology"}]
    rows = db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id,
        Subspecialty.name == "Consultative Cardiology").all()
    assert len(rows) == 2 and all(r.vocab_key is None for r in rows)
    db_session.rollback()


def test_single_keyless_tag_still_keys_and_links(client, db_session, orgs):
    """Boundary: tags carry a unique (org, type, lower(name))
    index, so a duplicate pair cannot exist -- one keyless same-name row
    still keys and links as before."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    db_session.add(Tag(org_id=org.id, tag_type="service", name="Allergy"))
    db_session.commit()
    out = _create(client, _mail("n_a", "steward"), subspecialty="Allergy")
    db_session.expire_all()
    row = db_session.query(Tag).filter(
        Tag.org_id == org.id, Tag.tag_type == "service",
        func.lower(Tag.name) == "allergy").one()
    assert row.vocab_key == "service:allergy"
    assert [l.tag_id for l in _tag_links(db_session, org.id, out["id"])] == [row.id]


def test_first_name_resolved_with_unknown_second(client, db_session, orgs):
    """`["Cardiology", "Zanadu Care"]` links Cardiology as the
    main and names the catalog row's own name."""
    org = orgs["a"]
    normalize = pytest.importorskip("app.normalize_office")
    n = normalize.normalize_office_fields(
        db_session, org.id, {"specialties": ["Cardiology", "Zanadu Care"]})
    assert n.fields["specialty"] == "Cardiology"
    assert n.specialty_main_id is not None
    assert n.specialty_ids[0] == n.specialty_main_id
    db_session.rollback()
    # Through the route, an office that already holds the second name.
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    _hold(db_session, out["id"], "Zanadu Care")
    resp = client.patch(f"/offices/{out['id']}", json={"specialties": ["Cardiology", "Zanadu Care"]},
                        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["specialty"] == "Cardiology"
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.specialty_id is not None
    links = _link_names(db_session, org.id, out["id"])
    assert set(links) == {"Cardiology"}
    assert links["Cardiology"].is_main is True


def test_history_specialties_current_is_live_link_names(
        client, db_session, orgs):
    """A two-name list no longer reads "no longer applies" --
    `current` is the office's live link names, main first."""
    org = orgs["a"]
    office = _create(client, _mail("n_a", "steward"),
                     specialties=["Oncology", "Hematology"])
    cr = _submit(client, _mail("n_a", "staff"), "update",
                 {"specialties": ["Oncology", "Hematology"]},
                 office_id=office["id"])
    _approve(client, _mail("n_a", "steward"), cr["id"])
    history = client.get(f"/offices/{office['id']}/history",
                         headers=auth_headers(_mail("n_a", "steward")))
    assert history.status_code == 200, history.text
    rows = [c for entry in history.json()["events"] for c in entry["changes"]
            if c["field"] == "specialties"]
    assert rows, history.json()
    assert rows[-1]["current"] == "Oncology, Hematology"
    assert rows[-1]["still_applies"] is True


# ─── list path saves the ROW's name ──────────

def test_list_first_name_uses_catalog_row_name(client, db_session, orgs):
    """A first name matching a catalog row case-insensitively (not
    via the vocabulary) is saved with the ROW's name as the text; the old
    single-field path keeps text as typed."""
    normalize = pytest.importorskip("app.normalize_office")
    org = orgs["a"]
    db_session.add(Specialty(org_id=org.id, name="Zanadu Care"))
    db_session.commit()
    n = normalize.normalize_office_fields(
        db_session, org.id, {"specialties": ["zanadu care", "Cardiology"]})
    assert n.fields["specialties"][0] == "Zanadu Care"
    assert n.fields["specialty"] == "Zanadu Care"
    row = db_session.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Zanadu Care").one()
    assert n.specialty_main_id == row.id
    db_session.rollback()
    # A catalog row off the standard list is not a standard name, so the routes
    # take it only from an office that already holds it.
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    _hold(db_session, out["id"], "zanadu care")
    resp = client.patch(f"/offices/{out['id']}", json={"specialties": ["zanadu care", "Cardiology"]},
                        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["specialty"] == "Zanadu Care"
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == out["id"]).first()
    assert office.specialty_id == row.id
    links = _link_names(db_session, org.id, out["id"])
    assert links["Zanadu Care"].is_main is True
    # Old single-field path: the text stays as typed.
    single = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    _hold(db_session, single["id"], "zanadu care")
    resp = client.patch(f"/offices/{single['id']}", json={"specialty": "zanadu care", "notes": "x"},
                        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    assert resp.json()["specialty"] == "zanadu care"
    resp = client.post("/offices", json={"provider_name": "Fixture Normalize Office",
                                         "specialties": ["zanadu care", "Cardiology"]},
                       headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 400


# ─── duplicate keyless rows keep the link ────

def test_duplicate_keyless_subspecialty_keeps_matching_link(
        client, db_session, orgs, monkeypatch):
    """A word with two keyless same-name rows keeps the office's
    existing link whose name matches the word's canonical name."""
    from app import vocabulary
    from app.vocabulary import Entry
    real_token = vocabulary.lookup_token

    def _echo_sub(text):
        if vocabulary.normalise(text) == "echo":
            return [Entry(key="subspecialty:echocardiography",
                          kind="subspecialty",
                          canonical="Echocardiography")]
        return real_token(text)

    monkeypatch.setattr(vocabulary, "lookup_token", _echo_sub)
    org = orgs["a"]
    dup1 = Subspecialty(org_id=org.id, name="Echocardiography")
    dup2 = Subspecialty(org_id=org.id, name="Echocardiography")
    db_session.add_all([dup1, dup2])
    db_session.commit()
    out = _create(client, _mail("n_a", "steward"), specialty="Cardiology")
    db_session.add(OfficeSubspecialty(
        office_id=out["id"], subspecialty_id=dup1.id))
    db_session.commit()
    resp = client.patch(
        f"/offices/{out['id']}", json={"subspecialty": "Echo"},
        headers=auth_headers(_mail("n_a", "steward")))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert resp.json()["subspecialty"] == "Echo"
    assert {link.subspecialty_id for link in _sub_links(db_session, out["id"])} == \
        {dup1.id}
