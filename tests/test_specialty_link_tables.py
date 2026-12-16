"""The three specialty link tables,
`ended_at` on all four, `vocab_key` on the three catalog tables, and the
four-kind link writer.

Fictional fixture data only. SQLite throughout (the suite's `db_session`
builds every table from the models, foreign keys on).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app import specialty_links
from app.db import get_db
from app.main import app
from app.models import (
    DirectoryGroup,
    Office,
    OfficeSpecialty,
    Organization,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderSpecialty,
    Role,
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
    User,
)
from app.snapshots import build_snapshot_payload, create_snapshot, restore_snapshot

from .conftest import auth_headers
from ._specialty_links import turn_on_specialty_links


AT = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def data(db_session):
    """One organization with a catalog, one row of each kind, and users."""
    db = db_session
    org = Organization(name="Fixture Link Clinic", slug="fixture-link-clinic")
    turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    users = {}
    for name, role in (("staff", Role.staff), ("steward", Role.steward), ("owner", Role.owner)):
        users[name] = User(org_id=org.id, username=f"sn_{name}", email=f"sn_{name}@example.org",
                           auth_email=f"sn_{name}@example.org", role=role)
        db.add(users[name])
    specs = {}
    for name in ("Cardiology", "Pulmonology", "Oncology", "Hematology"):
        specs[name] = Specialty(org_id=org.id, name=name)
        db.add(specs[name])
    db.flush()
    office = Office(org_id=org.id, provider_name="Fixture Link Office", specialty="", location="Fixture Town")
    group = DirectoryGroup(org_id=org.id, name="Fixture Group")
    db.add_all([office, group])
    db.flush()
    practice = Practice(org_id=org.id, group_id=group.id, name="Fixture Practice")
    provider = Provider(org_id=org.id, full_name="Fixture Provider")
    sub = Subspecialty(org_id=org.id, name="Fixture Subspecialty")
    db.add_all([practice, provider, sub])
    db.flush()
    db.commit()
    return {"org": org, "users": users, "specs": specs,
            "ids": {name: row.id for name, row in specs.items()},
            "office": office, "practice": practice, "provider": provider, "sub": sub}


@pytest.fixture()
def api(db_session, data):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _h(data, who):
    return auth_headers(data["users"][who].email)


# ─── The writer, one row kind at a time ─────────────────────────────────────

def test_a_practice_gets_links_with_one_main(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    out = specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"], ids["Pulmonology"]],
                                            main_id=ids["Cardiology"])
    db.commit()
    assert out == [ids["Cardiology"], ids["Pulmonology"]]
    db.refresh(practice)
    assert practice.specialty_id == ids["Cardiology"]
    links = specialty_links.links_for(db, org.id, practice)
    assert [(l.specialty_id, l.is_main) for l in links] == [(ids["Cardiology"], True), (ids["Pulmonology"], False)]


def test_a_provider_and_a_subspecialty_each_get_links(db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["provider"], [ids["Oncology"]], main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, data["sub"], [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    db.commit()
    db.refresh(data["provider"])
    db.refresh(data["sub"])
    assert data["provider"].specialty_id == ids["Oncology"]
    assert data["sub"].specialty_id == ids["Hematology"]
    assert [(l.specialty_id, l.is_main)
            for l in specialty_links.links_for(db, org.id, data["sub"])] == [
               (ids["Hematology"], True), (ids["Oncology"], False)]


def test_a_second_main_is_refused_by_the_index(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"]], main_id=ids["Cardiology"])
    db.commit()
    db.add(PracticeSpecialty(org_id=org.id, practice_id=practice.id, specialty_id=ids["Pulmonology"],
                             is_main=True, position=1))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_an_ended_link_cannot_be_main(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    db.add(PracticeSpecialty(org_id=org.id, practice_id=practice.id, specialty_id=ids["Cardiology"],
                             is_main=True, position=0, ended_at=AT))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_readding_an_ended_specialty_reopens_the_same_row(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    db.commit()
    assert specialty_links.end_links(db, org.id, practice, [ids["Pulmonology"]], at=AT) == 1
    db.commit()
    assert len(specialty_links.links_for(db, org.id, practice, include_ended=True)) == 2
    assert specialty_links.add_specialty_id(db, org.id, practice, ids["Pulmonology"]) is True
    db.commit()
    rows = specialty_links.links_for(db, org.id, practice, include_ended=True)
    assert len(rows) == 2  # no second row
    reopened = next(r for r in rows if r.specialty_id == ids["Pulmonology"])
    assert reopened.ended_at is None and reopened.is_main is False
    assert specialty_links.add_specialty_id(db, org.id, practice, ids["Pulmonology"]) is False


def test_end_links_on_the_main_moves_main_and_specialty_id(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    db.commit()
    assert specialty_links.end_links(db, org.id, practice, [ids["Cardiology"]], at=AT) == 1
    db.commit()
    db.refresh(practice)
    assert practice.specialty_id == ids["Pulmonology"]
    links = specialty_links.links_for(db, org.id, practice, include_ended=True)
    by_spec = {l.specialty_id: l for l in links}
    assert by_spec[ids["Pulmonology"]].is_main is True
    assert by_spec[ids["Cardiology"]].ended_at is not None
    assert by_spec[ids["Cardiology"]].is_main is False


def test_ending_every_link_clears_the_main_column(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"]], main_id=ids["Cardiology"])
    db.commit()
    assert specialty_links.end_links(db, org.id, practice, [ids["Cardiology"]], at=AT) == 1
    db.commit()
    db.refresh(practice)
    assert practice.specialty_id is None


def test_links_for_hides_ended_links_by_default(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, practice, [ids["Pulmonology"]], at=AT)
    db.commit()
    assert [l.specialty_id for l in specialty_links.links_for(db, org.id, practice)] == [ids["Cardiology"]]
    assert len(specialty_links.links_for(db, org.id, practice, include_ended=True)) == 2


def test_add_with_main_if_none_takes_the_main_when_there_is_none(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    assert specialty_links.add_specialty_id(db, org.id, practice, ids["Cardiology"], main_if_none=True) is True
    db.commit()
    db.refresh(practice)
    assert practice.specialty_id == ids["Cardiology"]
    assert specialty_links.links_for(db, org.id, practice)[0].is_main is True
    # A second append stays non-main: one live main only.
    assert specialty_links.add_specialty_id(db, org.id, practice, ids["Pulmonology"], main_if_none=True) is True
    db.commit()
    assert [(l.specialty_id, l.is_main) for l in specialty_links.links_for(db, org.id, practice)] == [
        (ids["Cardiology"], True), (ids["Pulmonology"], False)]


@pytest.mark.parametrize("kind,row_key,model", [
    ("office", "office_id", OfficeSpecialty),
    ("practice", "practice_id", PracticeSpecialty),
    ("provider", "provider_id", ProviderSpecialty),
    ("sub", "subspecialty_id", SubspecialtySpecialty),
])
def test_another_orgs_row_and_catalog_ids_are_refused(db_session, data, kind, row_key, model):
    """The composite keys `(org_id, <row>_id)` and `(org_id, specialty_id)`
    make a cross-organization link impossible, in every link table."""
    db = db_session
    other = Organization(name="Fixture Other Clinic", slug="fixture-other-clinic")
    db.add(other)
    db.flush()
    row_id = getattr(data[{"office": "office", "practice": "practice",
                           "provider": "provider", "sub": "sub"}[kind]], "id")
    other_spec = Specialty(org_id=other.id, name="Other Cardiology")
    db.add(other_spec)
    db.flush()
    with pytest.raises(IntegrityError):
        db.add(model(org_id=data["org"].id, **{row_key: 99999, "specialty_id": data["ids"]["Cardiology"]}))
        db.flush()
    db.rollback()
    with pytest.raises(IntegrityError):
        db.add(model(org_id=data["org"].id, **{row_key: row_id, "specialty_id": other_spec.id}))
        db.flush()
    db.rollback()


def test_set_specialty_ids_skips_unknown_ids(db_session, data):
    db = db_session
    org, practice, ids = data["org"], data["practice"], data["ids"]
    out = specialty_links.set_specialty_ids(db, org.id, practice, [ids["Cardiology"], 99999],
                                            main_id=ids["Cardiology"])
    db.commit()
    assert out == [ids["Cardiology"]]


# ─── Readers: an ended link is invisible ────────────────────────────────────

def _search_offices(api, data, who, **params):
    resp = api.get("/directory/search", params={"limit": 200, **params}, headers=_h(data, who))
    assert resp.status_code == 200, resp.text
    out = {}
    for entry in resp.json():
        nodes = [entry["office"]] if entry["office"] else []
        nodes += entry["offices"]
        nodes += [o for place in entry["places"] for o in place["offices"]]
        for node in nodes:
            out[node["name"]] = node
    return out


def test_an_office_whose_only_oncology_link_is_ended_is_not_found(api, db_session, data):
    db = db_session
    org, office, ids = data["org"], data["office"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, office, [ids["Oncology"]], main_id=ids["Oncology"])
    db.commit()
    assert "Fixture Link Office" in _search_offices(api, data, "staff", specialty="Oncology")
    specialty_links.end_links(db, org.id, office, [ids["Oncology"]], at=AT)
    db.commit()
    assert "Fixture Link Office" not in _search_offices(api, data, "staff", specialty="Oncology")


def test_an_ended_link_is_not_counted_in_the_options(api, db_session, data):
    db = db_session
    org, office, ids = data["org"], data["office"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, office, [ids["Oncology"]], main_id=ids["Oncology"])
    db.commit()
    resp = api.get("/specialties", headers=_h(data, "staff"))
    assert resp.status_code == 200, resp.text
    assert {r["value"]: r["count"] for r in resp.json()}["Oncology"] == 1
    specialty_links.end_links(db, org.id, office, [ids["Oncology"]], at=AT)
    db.commit()
    resp = api.get("/specialties", headers=_h(data, "staff"))
    assert {r["value"]: r["count"] for r in resp.json()}["Oncology"] == 0


def test_a_live_link_still_finds_and_counts(api, db_session, data):
    db = db_session
    org, office, ids = data["org"], data["office"], data["ids"]
    specialty_links.set_specialties(db, org.id, office, ["Oncology"], main="Oncology")
    db.commit()
    found = _search_offices(api, data, "staff", specialty="Oncology")
    assert found["Fixture Link Office"]["match"]["tier"] == 0
    assert {r["value"]: r["count"] for r in api.get("/specialties", headers=_h(data, "staff")).json()}[
        "Oncology"] == 1


# ─── Catalog: merge moves, delete drops, vocab_key carries ──────────────────

def _practice_links(db, org_id, practice_id):
    return [(r.specialty_id, bool(r.is_main))
            for r in db.query(PracticeSpecialty)
            .filter(PracticeSpecialty.org_id == org_id, PracticeSpecialty.practice_id == practice_id)
            .order_by(PracticeSpecialty.position).all()]


def test_merge_moves_practice_provider_and_subspecialty_links(api, db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    # The survivor already links Pulmonology; the doomed Cardiology row is
    # every test row's main (the practice's Pulmonology link is not).
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, data["provider"], [ids["Cardiology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, data["sub"], [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Pulmonology"])
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Cardiology"], "target_value": "Pulmonology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    # Survivor de-duplicated (one Pulmonology link), main kept: the practice
    # whose Cardiology main was dropped keeps a main.
    assert _practice_links(db, org.id, data["practice"].id) == [(ids["Pulmonology"], True)]
    assert [(r.specialty_id, bool(r.is_main)) for r in db.query(ProviderSpecialty).filter(
        ProviderSpecialty.org_id == org.id, ProviderSpecialty.provider_id == data["provider"].id).all()] == [
               (ids["Pulmonology"], True)]
    assert [(r.specialty_id, bool(r.is_main)) for r in db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == org.id,
        SubspecialtySpecialty.subspecialty_id == data["sub"].id).order_by(
            SubspecialtySpecialty.position).all()] == [(ids["Pulmonology"], True)]
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Pulmonology"]


def test_a_plain_delete_drops_links_and_moves_the_main(api, db_session, data):
    # A plain delete refuses while a practice or provider still names the row
    # as its main specialty (live 409), so this runs on an office: its
    # dropped main link moves the main -- link, text and id -- to the next
    # live link.
    db = db_session
    org, ids = data["org"], data["ids"]
    office_id = data["office"].id
    specialty_links.set_specialty_ids(db, org.id, data["office"], [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    db.commit()
    resp = api.delete("/specialties/Cardiology", headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = [(r.specialty_id, bool(r.is_main)) for r in db.query(OfficeSpecialty).filter(
        OfficeSpecialty.org_id == org.id, OfficeSpecialty.office_id == office_id).all()]
    assert got == [(ids["Pulmonology"], True)]
    office = db.query(Office).filter(Office.id == office_id).one()
    assert (office.specialty, office.specialty_id) == ("Pulmonology", ids["Pulmonology"])


def test_a_plain_delete_drops_practice_links(api, db_session, data):
    # A practice linked (but not main-pointed) to the deleted row loses the
    # link; its surviving main is kept.
    db = db_session
    org, ids = data["org"], data["ids"]
    practice_id = data["practice"].id
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Pulmonology"], ids["Cardiology"]],
                                      main_id=ids["Pulmonology"])
    db.commit()
    resp = api.delete("/specialties/Cardiology", headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _practice_links(db, org.id, practice_id) == [(ids["Pulmonology"], True)]


def test_merge_carries_vocab_key_with_no_unique_index_error(api, db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    data["specs"]["Cardiology"].vocab_key = "specialty:cardiology"
    data["specs"]["Pulmonology"].vocab_key = "specialty:pulmonology"
    db.commit()
    # Survivor keeps its own key.
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Cardiology"], "target_value": "Pulmonology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    survivor = db.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Pulmonology").one()
    assert survivor.vocab_key == "specialty:pulmonology"
    # A fresh target takes the first source's key. The fresh target is a
    # standard name whose keyed row is a source under its own spelling.
    data["specs"]["Oncology"].vocab_key = "specialty:oncology"
    data["specs"]["Oncology"].name = "Fixture Onc"
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Fixture Onc", "Hematology"], "target_value": "Oncology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    fresh = db.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Oncology").one()
    assert fresh.vocab_key == "specialty:oncology"


def test_merge_subspecialties_moves_subspecialty_links(api, db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    joined = Subspecialty(org_id=org.id, name="Fixture Joined Sub")
    target = Subspecialty(org_id=org.id, name="Fixture Target Sub")
    db.add_all([joined, target])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, joined, [ids["Cardiology"]], main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, target, [ids["Pulmonology"]], main_id=ids["Pulmonology"])
    db.commit()
    joined_id, target_id = joined.id, target.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Joined Sub"], "target_value": "Fixture Target Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = [(r.specialty_id, bool(r.is_main)) for r in db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == org.id, SubspecialtySpecialty.subspecialty_id == target_id).order_by(
            SubspecialtySpecialty.position).all()]
    assert {s for s, _ in got} == {ids["Cardiology"], ids["Pulmonology"]}
    assert sum(1 for _, m in got if m) == 1  # one main only
    assert db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == org.id,
        SubspecialtySpecialty.subspecialty_id == joined_id).count() == 0


def _all_practice_links(db, org_id, practice_id):
    return [(r.specialty_id, bool(r.is_main), r.ended_at is not None)
            for r in db.query(PracticeSpecialty)
            .filter(PracticeSpecialty.org_id == org_id, PracticeSpecialty.practice_id == practice_id)
            .order_by(PracticeSpecialty.position).all()]


def test_merge_moves_an_ended_link_ended_never_revived_nor_main(api, db_session, data):
    """Merge: `move_links` never revives an ended link and never makes
    an ended link main -- the moved copy keeps its ended state."""
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"],
                                      [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Pulmonology"]], at=AT)
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Pulmonology"], "target_value": "Oncology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = _all_practice_links(db, org.id, data["practice"].id)
    assert got == [(ids["Cardiology"], True, False), (ids["Oncology"], False, True)]
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Cardiology"]


def test_merge_onto_an_ended_survivor_link_reopens_it_as_main(api, db_session, data):
    """Merge: a live main merged onto an ended
    survivor link reopens the survivor as the row's live main -- the main
    column follows."""
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"],
                                      [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Pulmonology"]], at=AT)
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Cardiology"], "target_value": "Pulmonology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = _all_practice_links(db, org.id, data["practice"].id)
    assert got == [(ids["Pulmonology"], True, False)]
    assert specialty_links.links_for(db, org.id, data["practice"]) != []
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Pulmonology"]


def _sub_links_all(db, org_id, subspecialty_id):
    return [(r.specialty_id, bool(r.is_main), r.ended_at is not None)
            for r in db.query(SubspecialtySpecialty)
            .filter(SubspecialtySpecialty.org_id == org_id,
                    SubspecialtySpecialty.subspecialty_id == subspecialty_id)
            .order_by(SubspecialtySpecialty.position).all()]


def test_subspecialty_merge_with_ended_links_keeps_one_live_main(api, db_session, data):
    """Merge: a subspecialty `_repoint` over ended links never gives
    two mains or an ended main."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Ended Source Sub")
    survivor = Subspecialty(org_id=org.id, name="Fixture Ended Survivor Sub")
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source, [ids["Oncology"], ids["Cardiology"]],
                                      main_id=ids["Oncology"])
    specialty_links.end_links(db, org.id, source, [ids["Cardiology"]], at=AT)
    # The survivor already links the source's main (not main) and has its
    # own live main: dropping the source's main must not promote the
    # duplicate while another live main holds the slot (two mains), and the
    # ended link moves ended, never main.
    specialty_links.set_specialty_ids(db, org.id, survivor, [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    db.commit()
    source_id, survivor_id = source.id, survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Ended Source Sub"],
                          "target_value": "Fixture Ended Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = _sub_links_all(db, org.id, survivor_id)
    live_mains = [(s, m) for s, m, _ in got if m]
    assert live_mains == [(ids["Hematology"], True)]
    assert not any(m and ended for _, m, ended in got), got  # no ended main
    assert {s for s, _, ended in got if ended} == {ids["Cardiology"]}
    assert db.query(SubspecialtySpecialty).filter(
        SubspecialtySpecialty.org_id == org.id,
        SubspecialtySpecialty.subspecialty_id == source_id).count() == 0


def test_subspecialty_merge_from_another_parent_fills_the_survivor_specialty_id(api, db_session, data):
    """Merge: a multi-parent subspecialty merge fills
    `Subspecialty.specialty_id` when the survivor gains a main -- and a
    dropped live main promotes a live duplicate only."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Multi Source Sub",
                          specialty_id=ids["Cardiology"])
    survivor = Subspecialty(org_id=org.id, name="Fixture Multi Survivor Sub",
                            specialty_id=ids["Pulmonology"])
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source, [ids["Oncology"]], main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, survivor,
                                      [ids["Oncology"], ids["Hematology"]], main_id=None)
    db.commit()
    survivor_id = survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Multi Source Sub"],
                          "target_value": "Fixture Multi Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = _sub_links_all(db, org.id, survivor_id)
    assert [(s, m) for s, m, ended in got if not ended] == [
        (ids["Oncology"], True), (ids["Hematology"], False)]
    db.refresh(survivor)
    assert survivor.specialty_id == ids["Oncology"]


# ─── Snapshots: all four kinds round-trip ───────────────────────────────────

def test_snapshot_payload_carries_all_four_kinds_with_ended_at(db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["office"], [ids["Oncology"]], main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Cardiology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, data["provider"], [ids["Pulmonology"]],
                                      main_id=ids["Pulmonology"])
    specialty_links.set_specialty_ids(db, org.id, data["sub"], [ids["Hematology"]], main_id=ids["Hematology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Cardiology"]], at=AT)
    db.commit()
    payload = build_snapshot_payload(db, org.id)
    for key in ("office_specialties", "practice_specialties", "provider_specialties",
                "subspecialty_specialties"):
        assert key in payload, key
    office_rows = payload["office_specialties"]
    assert office_rows == [{"office_id": data["office"].id, "specialty_id": ids["Oncology"],
                            "is_main": True, "position": 0, "ended_at": None}]
    # The practice's only link was ended (its main moved nowhere, so it is
    # no longer main either); the row still carries `ended_at`.
    practice_rows = payload["practice_specialties"]
    assert len(practice_rows) == 1
    assert practice_rows[0]["practice_id"] == data["practice"].id
    assert practice_rows[0]["specialty_id"] == ids["Cardiology"]
    assert practice_rows[0]["is_main"] is False
    assert datetime.fromisoformat(practice_rows[0]["ended_at"]).replace(tzinfo=None) == AT.replace(tzinfo=None)


def test_undo_restores_all_four_kinds_with_ended_at_and_mains(db_session, data):
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["office"], [ids["Oncology"], ids["Hematology"]],
                                      main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, data["provider"], [ids["Pulmonology"]],
                                      main_id=ids["Pulmonology"])
    specialty_links.set_specialty_ids(db, org.id, data["sub"], [ids["Hematology"]], main_id=ids["Hematology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Pulmonology"]], at=AT)
    db.commit()
    snap = create_snapshot(db, org.id, "fixture", "four kinds", data["users"]["owner"].id)
    before = {k: build_snapshot_payload(db, org.id)[k] for k in (
        "office_specialties", "practice_specialties", "provider_specialties", "subspecialty_specialties")}
    # Wreck every kind, then undo.
    specialty_links.end_links(db, org.id, data["office"], [ids["Oncology"]], at=AT)
    db.query(PracticeSpecialty).filter(PracticeSpecialty.org_id == org.id).delete()
    db.query(ProviderSpecialty).filter(ProviderSpecialty.org_id == org.id).delete()
    db.query(SubspecialtySpecialty).filter(SubspecialtySpecialty.org_id == org.id).delete()
    db.commit()
    restore_snapshot(db, org.id, snap)
    db.commit()
    after = {k: build_snapshot_payload(db, org.id)[k] for k in (
        "office_specialties", "practice_specialties", "provider_specialties", "subspecialty_specialties")}
    assert after == before
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Cardiology"]


def test_a_payload_without_the_new_keys_is_refused_when_links_moved_on(db_session, data):
    """A payload without the new link keys,
    restored on an org that now holds links of that kind on a named row, is
    refused with the exact 409 and writes nothing. The earlier "leaves those
    links alone" rule now applies only when no link of that kind sits on a
    named row."""
    from fastapi import HTTPException

    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Cardiology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.set_specialty_ids(db, org.id, data["office"], [ids["Oncology"]], main_id=ids["Oncology"])
    db.commit()
    snap = create_snapshot(db, org.id, "fixture", "old payload", data["users"]["owner"].id)
    payload = dict(snap.payload)
    for key in ("practice_specialties", "provider_specialties", "subspecialty_specialties"):
        payload.pop(key, None)
    # Move the practice link away, then restore the old payload: the
    # guard refuses.
    specialty_links.set_specialty_ids(db, org.id, data["practice"], [ids["Pulmonology"]],
                                      main_id=ids["Pulmonology"])
    specialty_links.end_links(db, org.id, data["office"], [ids["Oncology"]], at=AT)
    db.commit()
    snap.payload = payload
    db.commit()
    with pytest.raises(HTTPException) as exc:
        restore_snapshot(db, org.id, snap)
    assert exc.value.status_code == 409
    assert exc.value.detail == (
        "This undo point was saved before this clinic's specialties were linked. "
        "Undoing it now would leave them out of step, so make the change again by hand."
    )
    db.expire_all()
    assert [(l.specialty_id, l.is_main) for l in specialty_links.links_for(db, org.id, data["practice"])] == [
        (ids["Pulmonology"], True)]
    # Nothing was written: the office's ended link stays ended, not
    # restored live from the payload.
    assert specialty_links.links_for(db, org.id, data["office"]) == []
    assert [(l.specialty_id, l.is_main, l.ended_at is not None)
            for l in specialty_links.links_for(db, org.id, data["office"], include_ended=True)] == [
        (ids["Oncology"], False, True)]


def test_undo_restores_vocab_key_on_all_three_catalog_tables(db_session, data):
    """Snapshots carry `vocab_key` -- an Undo that puts catalog
    rows back keeps the shared vocabulary entry."""
    from app.models import Tag

    db = db_session
    org, ids = data["org"], data["ids"]
    data["specs"]["Cardiology"].vocab_key = "specialty:cardiology"
    data["sub"].vocab_key = "subspecialty:fixture"
    tag = Tag(org_id=org.id, name="Fixture Keyed Tag", tag_type="service")
    db.add(tag)
    db.flush()
    tag.vocab_key = "tag:fixture-keyed"
    db.commit()
    tag_id = tag.id
    snap = create_snapshot(db, org.id, "fixture", "vocab keys", data["users"]["owner"].id)
    payload = snap.payload
    assert [r for r in payload["specialties"] if r["name"] == "Cardiology"][0]["vocab_key"] == \
        "specialty:cardiology"
    assert [r for r in payload["subspecialties"] if r["id"] == data["sub"].id][0]["vocab_key"] == \
        "subspecialty:fixture"
    assert [r for r in payload["tags"] if r["id"] == tag_id][0]["vocab_key"] == "tag:fixture-keyed"
    # Wreck the keys, then undo.
    data["specs"]["Cardiology"].vocab_key = "specialty:changed"
    data["sub"].vocab_key = None
    db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).update(
        {Tag.vocab_key: "tag:changed"})
    db.commit()
    restore_snapshot(db, org.id, snap)
    db.commit()
    db.refresh(data["specs"]["Cardiology"])
    db.refresh(data["sub"])
    assert data["specs"]["Cardiology"].vocab_key == "specialty:cardiology"
    assert data["sub"].vocab_key == "subspecialty:fixture"
    assert db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).one().vocab_key == \
        "tag:fixture-keyed"


def test_a_payload_without_vocab_key_leaves_keys_alone(db_session, data):
    """A payload written before snapshots carried `vocab_key`
    restores without touching the keys."""
    from app.models import Tag

    db = db_session
    org = data["org"]
    data["specs"]["Cardiology"].vocab_key = "specialty:cardiology"
    tag = Tag(org_id=org.id, name="Fixture Old Tag", tag_type="service",
              vocab_key="tag:old")
    db.add(tag)
    db.commit()
    tag_id = tag.id
    snap = create_snapshot(db, org.id, "fixture", "old keys", data["users"]["owner"].id)
    payload = dict(snap.payload)
    for row in payload["specialties"]:
        row.pop("vocab_key", None)
    for row in payload["tags"]:
        row.pop("vocab_key", None)
    data["specs"]["Cardiology"].vocab_key = "specialty:changed"
    db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).update(
        {Tag.vocab_key: "tag:changed"})
    db.commit()
    snap.payload = payload
    restore_snapshot(db, org.id, snap)
    db.commit()
    db.refresh(data["specs"]["Cardiology"])
    assert data["specs"]["Cardiology"].vocab_key == "specialty:changed"
    assert db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).one().vocab_key == \
        "tag:changed"


def test_a_held_clinic_drops_each_empty_link_key(db_session):
    db = db_session
    org = Organization(name="Fixture Held Clinic", slug="fixture-held-clinic")
    db.add(org)
    db.flush()
    db.commit()
    payload = build_snapshot_payload(db, org.id)
    for key in ("office_specialties", "practice_specialties", "provider_specialties",
                "subspecialty_specialties"):
        assert key not in payload, key


# ─── names_for with a fixture alias file ────────────────────────────────────

def _joint_payload():
    return {
        "entries": [
            {"name": "Hematology and Oncology", "stands_for": ["Hematology", "Oncology"],
             "kind": "joint_name", "read_by": "test", "decided": "2026-10-04"},
            {"name": "Heme", "stands_for": ["Hematology"],
             "kind": "abbreviation", "read_by": "test", "decided": "2026-10-04"},
        ],
        "not_same": [],
    }


def _joint_alias_file(tmp_path, monkeypatch):
    import json as _json

    from app import specialty_aliases

    path = tmp_path / "aliases.json"
    path.write_text(_json.dumps(_joint_payload()), encoding="utf-8")
    monkeypatch.setattr(specialty_aliases, "DEFAULT_PATH", path)
    # Narrow reads read the frozen held list, so a
    # test that stands in one reviewed list stands in both.
    monkeypatch.setattr(specialty_aliases, "HELD_DEFAULT_PATH", path)
    specialty_aliases.reset_cache_for_tests()
    return specialty_aliases


def test_names_for_expands_a_joint_entry_and_its_aliases(tmp_path, monkeypatch):
    from app.directory_search import names_for

    specialty_aliases = _joint_alias_file(tmp_path, monkeypatch)
    try:
        assert names_for("Hematology and Oncology", widen=True) == {
            "Hematology and Oncology", "Hematology", "Oncology", "Heme"}
        assert names_for("Cardiology", widen=True) == {"Cardiology"}
    finally:
        specialty_aliases.reset_cache_for_tests()


def test_names_for_stays_narrow_unless_widened(tmp_path, monkeypatch):
    """The joint-entry expansion is links-on search behavior only --
    the default is the narrow set, so a held clinic answers byte for
    byte as before."""
    from app.directory_search import names_for

    specialty_aliases = _joint_alias_file(tmp_path, monkeypatch)
    try:
        assert names_for("Hematology and Oncology") == {"Hematology and Oncology"}
        assert names_for("Heme") == {"Heme"}
        assert names_for("Hematology") == {"Hematology", "Hematology and Oncology", "Heme"}
    finally:
        specialty_aliases.reset_cache_for_tests()


def test_release1_search_applies_matches_the_save_check(db_session, data):
    """The search check is the save check (one function, so
    widening it to every clinic is a one-line change) -- both
    settings."""
    from app.models import Organization

    db = db_session
    assert specialty_links.release1_search_applies(db, data["org"].id) is True  # purpose demo
    held = Organization(name="Fixture Held Gate Clinic", slug="fixture-held-gate-clinic")
    db.add(held)
    db.flush()
    assert specialty_links.release1_search_applies(db, held.id) is False
    assert specialty_links.release1_search_applies(db, "no-such-org") is False
    db.rollback()


def _joint_search_org(db_session, *, slug, purpose="demo", specialty_links=False):
    """An org with a joint-name catalog row and one office whose text is the
    joint entry's alias -- found only through the widened names."""
    from app.models import Office, Organization, Specialty

    db = db_session
    org = Organization(name=f"Fixture {slug}", slug=slug)
    org.specialty_links = specialty_links
    if specialty_links or purpose != "clinic":  # a demo or scan organization searched with links on
        turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    joint = Specialty(org_id=org.id, name="Hematology and Oncology")
    db.add(joint)
    db.flush()
    office = Office(org_id=org.id, provider_name=f"Fixture {slug} Office",
                    specialty="Heme", location="Fixture Town")
    db.add(office)
    db.commit()
    return org, office


def test_search_widens_only_where_links_apply(db_session, tmp_path, monkeypatch):
    """Both settings through the real search: an office carrying the
    alias "Heme" is found by "Hematology and Oncology" in a links-on org,
    not in a held clinic."""
    from app.directory_search import specialty_predicates

    specialty_aliases = _joint_alias_file(tmp_path, monkeypatch)
    try:
        db = db_session
        wide_org, wide_office = _joint_search_org(db_session, slug="fixture-wide-search")
        held_org, held_office = _joint_search_org(db_session, slug="fixture-held-search",
                                                 purpose="clinic", specialty_links=False)
        for org, office in ((wide_org, wide_office), (held_org, held_office)):
            widen = specialty_links.release1_search_applies(db, org.id)
            preds = specialty_predicates(org.id, "Hematology and Oncology", widen=widen)
            found = db.query(Office).filter(Office.id == office.id, preds.any_match).count()
            assert found == (1 if widen else 0), org.slug
        assert specialty_links.release1_search_applies(db, wide_org.id) is True
        assert specialty_links.release1_search_applies(db, held_org.id) is False
    finally:
        specialty_aliases.reset_cache_for_tests()


def test_option_counts_widen_only_where_links_apply(db_session, tmp_path, monkeypatch):
    """Both settings for the option counts: the joint-name option
    counts the alias-carrying office in a links-on org, not in a held
    clinic."""
    from app.routers.specialties import _specialty_option_counts

    specialty_aliases = _joint_alias_file(tmp_path, monkeypatch)
    try:
        db = db_session
        wide_org, _ = _joint_search_org(db_session, slug="fixture-wide-counts")
        held_org, _ = _joint_search_org(db_session, slug="fixture-held-counts",
                                        purpose="clinic", specialty_links=False)
        wide = {r["value"]: r["count"] for r in _specialty_option_counts(db, wide_org.id)}
        held = {r["value"]: r["count"] for r in _specialty_option_counts(db, held_org.id)}
        assert wide["Hematology and Oncology"] == 1
        assert held["Hematology and Oncology"] == 0
    finally:
        specialty_aliases.reset_cache_for_tests()


def test_left_behind_and_the_person_page_keep_the_narrow_names(db_session, tmp_path, monkeypatch):
    """`left_behind` and the person page never take the widened
    names, in any organization."""
    from app import label_follow
    from app.directory_search import _cited_specialties, names_for, person_record
    from app.models import DirectorySource, Provider

    specialty_aliases = _joint_alias_file(tmp_path, monkeypatch)
    try:
        db = db_session
        org, _ = _joint_search_org(db_session, slug="fixture-narrow-keep", specialty_links=True)
        assert specialty_links.release1_search_applies(db, org.id) is True
        assert names_for("Hematology and Oncology") == {"Hematology and Oncology"}
        group = label_follow.left_behind(db, org.id, ["Hematology and Oncology"])
        assert group.listed_names == []
        # The person page reads the narrow names even in a links-on org: a
        # cite of the alias "Heme" matches no catalog name narrowly.
        provider = Provider(org_id=org.id, full_name="Fixture Narrow Provider")
        db.add(provider)
        db.flush()
        db.add(DirectorySource(org_id=org.id, provider_id=provider.id, field="specialty",
                               value="Heme", source_url="https://example.org/bio",
                               source_class="official-site"))
        db.commit()
        assert _cited_specialties(db, org.id, provider.id) == ""
        assert person_record(db, org.id, provider.id)["specialty"] == ""
    finally:
        specialty_aliases.reset_cache_for_tests()


# ─── Touch keys ─────────────────────────────────────────────────────────────

def test_specialties_is_a_touch_key_for_offices_practices_and_providers():
    from app import touch

    assert "specialties" in touch.OFFICE_KEYS
    assert "specialties" in touch.PRACTICE_KEYS
    assert "specialties" in touch.PROVIDER_KEYS


# ─── Merge undo with keys, reopen ────────────────────────────────────────

def _snapshot_of(db, change_id):
    from app.models import Snapshot

    return db.query(Snapshot).filter(Snapshot.id == change_id).one()


def test_undo_of_a_key_carrying_specialty_merge_puts_both_keys_back(api, db_session, data):
    """Undoing a merge that carried a `vocab_key` puts the key
    back on the source and leaves the survivor's own key alone -- no UNIQUE
    crash."""
    db = db_session
    org, ids = data["org"], data["ids"]
    data["specs"]["Oncology"].vocab_key = "specialty:oncology"
    data["specs"]["Pulmonology"].vocab_key = "specialty:pulmonology"
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Oncology", "Cardiology"],
                          "target_value": "Pulmonology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    db.refresh(data["specs"]["Pulmonology"])
    assert data["specs"]["Pulmonology"].vocab_key == "specialty:pulmonology"
    restore_snapshot(db, org.id, _snapshot_of(db, resp.json()["change_id"]))
    db.commit()
    by_name = {s.name: s.vocab_key for s in db.query(Specialty).filter(
        Specialty.org_id == org.id).all()}
    assert by_name["Oncology"] == "specialty:oncology"
    assert by_name["Cardiology"] is None
    assert by_name["Pulmonology"] == "specialty:pulmonology"


def test_undo_of_a_key_carrying_fresh_target_merge_puts_the_key_back(api, db_session, data):
    """The fresh-target case -- the target took the source's
    key, so the undo re-INSERTs the source while the survivor still holds it
    (the UNIQUE crash)."""
    db = db_session
    org = data["org"]
    # A fresh target is a standard name. It carries the source's key when
    # the source is the clinic's keyed row of that name under its own spelling.
    data["specs"]["Oncology"].vocab_key = "specialty:oncology"
    data["specs"]["Oncology"].name = "Fixture Onc"
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Fixture Onc"], "target_value": "Oncology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    fresh = db.query(Specialty).filter(
        Specialty.org_id == org.id, Specialty.name == "Oncology").one()
    assert fresh.vocab_key == "specialty:oncology"
    restore_snapshot(db, org.id, _snapshot_of(db, resp.json()["change_id"]))
    db.commit()
    by_name = {s.name: s.vocab_key for s in db.query(Specialty).filter(
        Specialty.org_id == org.id).all()}
    assert by_name["Fixture Onc"] == "specialty:oncology"
    # The fresh target was created before the snapshot, so the undo keeps
    # the row -- but takes the carried key off it.
    assert by_name["Oncology"] is None


def test_undo_of_a_subspecialty_merge_puts_keys_back(api, db_session, data):
    """Same rule for subspecialties -- and a tag's key rides
    the merge and the undo."""
    from app.models import Tag

    db = db_session
    org, ids = data["org"], data["ids"]
    # The source's key is a standard one, so the undo point may name the row
    # after the merge removed it.
    source = Subspecialty(org_id=org.id, name="Fixture Keyed Source Sub",
                          specialty_id=ids["Cardiology"], vocab_key="subspecialty:breast-surgery")
    target = Subspecialty(org_id=org.id, name="Fixture Keyed Target Sub",
                          specialty_id=ids["Pulmonology"])
    db.add_all([source, target])
    db.flush()
    tag = Tag(org_id=org.id, name="Fixture Keyed Tag", tag_type="subspecialty",
              subspecialty_id=source.id, vocab_key="tag:keyed")
    db.add(tag)
    db.commit()
    tag_id, source_id = tag.id, source.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Keyed Source Sub"],
                          "target_value": "Fixture Keyed Target Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    db.refresh(target)
    assert target.vocab_key == "subspecialty:breast-surgery"
    assert db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).one().subspecialty_id == \
        target.id
    restore_snapshot(db, org.id, _snapshot_of(db, resp.json()["change_id"]))
    db.commit()
    by_name = {s.name: s.vocab_key for s in db.query(Subspecialty).filter(
        Subspecialty.org_id == org.id).all()}
    assert by_name["Fixture Keyed Source Sub"] == "subspecialty:breast-surgery"
    assert by_name["Fixture Keyed Target Sub"] is None
    back = db.query(Tag).filter(Tag.org_id == org.id, Tag.id == tag_id).one()
    assert (back.vocab_key, back.subspecialty_id) == ("tag:keyed", source_id)


def test_a_held_clinic_payload_carries_no_vocab_key_field(db_session):
    """A held clinic's snapshot payload is byte-identical to
    the earlier shape -- no `vocab_key` field anywhere."""
    import json

    from app.models import Tag

    db = db_session
    org = Organization(name="Fixture Held Keys Clinic", slug="fixture-held-keys-clinic")
    db.add(org)
    db.flush()
    spec = Specialty(org_id=org.id, name="Fixture Held Specialty")
    sub = Subspecialty(org_id=org.id, name="Fixture Held Sub")
    db.add_all([spec, sub])
    db.flush()
    db.add(Tag(org_id=org.id, name="Fixture Held Tag", tag_type="subspecialty",
               subspecialty_id=sub.id))
    db.commit()
    payload = build_snapshot_payload(db, org.id)
    assert "vocab_key" not in json.dumps(payload)
    assert [set(r) for r in payload["specialties"]] == [
        {"id", "name", "abbreviation", "sort_order", "is_active"}]
    assert [set(r) for r in payload["subspecialties"]] == [
        {"id", "name", "specialty_id", "sort_order", "is_active"}]
    assert [set(r) for r in payload["tags"]] == [{"id", "name", "subspecialty_id"}]


def test_merge_of_a_live_non_main_onto_an_ended_link_reopens_it_not_main(api, db_session, data):
    """A live non-main merged onto an ended survivor link
    reopens the survivor, but the row's live main stays the main."""
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"],
                                      [ids["Cardiology"], ids["Pulmonology"], ids["Oncology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Oncology"]], at=AT)
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Pulmonology"], "target_value": "Oncology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _all_practice_links(db, org.id, data["practice"].id) == [
        (ids["Cardiology"], True, False), (ids["Oncology"], False, False)]
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Cardiology"]


def test_merge_of_an_ended_link_onto_a_live_survivor_leaves_it_alone(api, db_session, data):
    """An ended link merged onto a live survivor link just
    drops the old link -- the live survivor is untouched."""
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"],
                                      [ids["Cardiology"], ids["Pulmonology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Pulmonology"]], at=AT)
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Pulmonology"], "target_value": "Cardiology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _all_practice_links(db, org.id, data["practice"].id) == [(ids["Cardiology"], True, False)]
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Cardiology"]


def test_merge_of_an_ended_link_onto_an_ended_survivor_stays_ended(api, db_session, data):
    """Ended onto ended -- the old link drops, the survivor
    stays ended."""
    db = db_session
    org, ids = data["org"], data["ids"]
    specialty_links.set_specialty_ids(db, org.id, data["practice"],
                                      [ids["Cardiology"], ids["Pulmonology"], ids["Oncology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, data["practice"], [ids["Pulmonology"], ids["Oncology"]],
                              at=AT)
    db.commit()
    resp = api.post("/specialties/merge",
                    json={"source_values": ["Pulmonology"], "target_value": "Oncology"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _all_practice_links(db, org.id, data["practice"].id) == [
        (ids["Cardiology"], True, False), (ids["Oncology"], False, True)]
    db.refresh(data["practice"])
    assert data["practice"].specialty_id == ids["Cardiology"]


def test_subspecialty_merge_of_a_live_link_onto_an_ended_duplicate_reopens_it(api, db_session, data):
    """A live parent link whose duplicate is ended reopens the
    duplicate -- not main while the survivor holds a live main."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Reopen Source Sub")
    survivor = Subspecialty(org_id=org.id, name="Fixture Reopen Survivor Sub",
                            specialty_id=ids["Hematology"])
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source, [ids["Oncology"]], main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, survivor,
                                      [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    specialty_links.end_links(db, org.id, survivor, [ids["Oncology"]], at=AT)
    db.commit()
    survivor_id = survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Reopen Source Sub"],
                          "target_value": "Fixture Reopen Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _sub_links_all(db, org.id, survivor_id) == [
        (ids["Hematology"], True, False), (ids["Oncology"], False, False)]
    db.refresh(survivor)
    assert survivor.specialty_id == ids["Hematology"]


def test_subspecialty_merge_of_a_live_main_onto_an_ended_duplicate_reopens_it_as_main(
        api, db_session, data):
    """The survivor has no live main, so the reopened duplicate
    becomes the main and `Subspecialty.specialty_id` follows it."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Reopen Main Source Sub")
    survivor = Subspecialty(org_id=org.id, name="Fixture Reopen Main Survivor Sub")
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source, [ids["Oncology"]], main_id=ids["Oncology"])
    specialty_links.set_specialty_ids(db, org.id, survivor,
                                      [ids["Cardiology"], ids["Oncology"]], main_id=None)
    specialty_links.end_links(db, org.id, survivor, [ids["Oncology"]], at=AT)
    db.commit()
    survivor_id = survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Reopen Main Source Sub"],
                          "target_value": "Fixture Reopen Main Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert _sub_links_all(db, org.id, survivor_id) == [
        (ids["Cardiology"], False, False), (ids["Oncology"], True, False)]
    db.refresh(survivor)
    assert survivor.specialty_id == ids["Oncology"]


def test_subspecialty_merge_of_an_ended_link_onto_a_live_duplicate_leaves_it_alone(
        api, db_session, data):
    """An ended parent link merged onto a live duplicate just
    drops -- the live duplicate is untouched."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Calm Source Sub")
    survivor = Subspecialty(org_id=org.id, name="Fixture Calm Survivor Sub",
                            specialty_id=ids["Hematology"])
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source,
                                      [ids["Cardiology"], ids["Oncology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, source, [ids["Oncology"]], at=AT)
    specialty_links.set_specialty_ids(db, org.id, survivor,
                                      [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    db.commit()
    survivor_id = survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Calm Source Sub"],
                          "target_value": "Fixture Calm Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    assert sorted(_sub_links_all(db, org.id, survivor_id)) == sorted([
        (ids["Hematology"], True, False), (ids["Oncology"], False, False),
        (ids["Cardiology"], False, False)])
    db.refresh(survivor)
    assert survivor.specialty_id == ids["Hematology"]


def test_subspecialty_merge_of_an_ended_link_onto_an_ended_duplicate_stays_ended(
        api, db_session, data):
    """Ended onto ended -- the old parent link drops, the
    duplicate stays ended."""
    db = db_session
    org, ids = data["org"], data["ids"]
    source = Subspecialty(org_id=org.id, name="Fixture Stay Ended Source Sub")
    survivor = Subspecialty(org_id=org.id, name="Fixture Stay Ended Survivor Sub",
                            specialty_id=ids["Hematology"])
    db.add_all([source, survivor])
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, source,
                                      [ids["Cardiology"], ids["Oncology"]],
                                      main_id=ids["Cardiology"])
    specialty_links.end_links(db, org.id, source, [ids["Oncology"]], at=AT)
    specialty_links.set_specialty_ids(db, org.id, survivor,
                                      [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    specialty_links.end_links(db, org.id, survivor, [ids["Oncology"]], at=AT)
    db.commit()
    survivor_id = survivor.id
    resp = api.post("/subspecialties/merge",
                    json={"source_values": ["Fixture Stay Ended Source Sub"],
                          "target_value": "Fixture Stay Ended Survivor Sub"},
                    headers=_h(data, "steward"))
    assert resp.status_code == 200, resp.text
    got = _sub_links_all(db, org.id, survivor_id)
    assert (ids["Oncology"], False, True) in got
    assert sorted((s, m) for s, m, ended in got if not ended) == sorted([
        (ids["Hematology"], True), (ids["Cardiology"], False)])
    db.refresh(survivor)
    assert survivor.specialty_id == ids["Hematology"]


def test_link_pointing_returns_a_bool(db_session, data):
    """`_link_pointing` returns True or False, never None."""
    from app import snapshots

    db = db_session
    org, ids = data["org"], data["ids"]
    assert snapshots._link_pointing(db, org.id, ids["Cardiology"], {}) is False


