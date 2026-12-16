"""Link readers over office, practice and
provider specialty links, gated by `release1_search_applies`.

Fictional fixture data only. SQLite throughout (the suite's `db_session`
builds every table from the models, foreign keys on).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import specialty_links
from app.db import get_db
from app.main import app
from app.models import (
    DirectoryGroup,
    Facility,
    Office,
    OfficeProvider,
    Organization,
    Practice,
    Provider,
    Role,
    Specialty,
    Status,
    Subspecialty,
    User,
)

from .conftest import auth_headers
from ._specialty_links import turn_on_specialty_links

AT = datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc)


def _client(db_session):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture()
def release1(db_session):
    """An org with specialty links on (demo purpose): catalog, group, practice, offices and
    people, with office/practice/provider links planted. Fictional names."""
    db = db_session
    org = Organization(name="Fixture Readers Demo", slug="fixture-readers-demo")
    turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    users = {}
    for name, role in (("staff", Role.staff), ("steward", Role.steward), ("owner", Role.owner)):
        users[name] = User(org_id=org.id, username=f"r2b_{name}", email=f"r2b_{name}@example.org",
                           auth_email=f"r2b_{name}@example.org", role=role)
        db.add(users[name])
    specs = {}
    for name in ("Hematology", "Oncology", "Cardiology", "Pediatric Cardiology", "Family Medicine"):
        specs[name] = Specialty(org_id=org.id, name=name)
        db.add(specs[name])
    db.flush()
    ids = {name: row.id for name, row in specs.items()}

    group = DirectoryGroup(org_id=org.id, name="Fixture Readers Group")
    db.add(group)
    db.flush()
    practice = Practice(org_id=org.id, group_id=group.id, name="Fixture Readers Practice")
    db.add(practice)
    db.flush()
    # The practice offers Hematology (main) + Oncology.
    specialty_links.set_specialty_ids(db, org.id, practice, [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])

    blank_office = Office(org_id=org.id, provider_name="Fixture Blank Office", specialty="",
                          practice_id=practice.id, group_id=group.id)
    text_office = Office(org_id=org.id, provider_name="Fixture Text Office", specialty="Cardiology",
                         practice_id=practice.id, group_id=group.id)
    linked_office = Office(org_id=org.id, provider_name="Fixture Linked Office", specialty="",
                           practice_id=practice.id, group_id=group.id)
    both_office = Office(org_id=org.id, provider_name="Fixture Both Office", specialty="",
                         practice_id=practice.id, group_id=group.id)
    db.add_all([blank_office, text_office, linked_office, both_office])
    db.flush()
    # The linked office offers Cardiology (main) + Pediatric Cardiology.
    specialty_links.set_specialty_ids(
        db, org.id, linked_office, [ids["Cardiology"], ids["Pediatric Cardiology"]],
        main_id=ids["Cardiology"])
    # A blank-text office offering Hematology (main) + Oncology itself.
    specialty_links.set_specialty_ids(
        db, org.id, both_office, [ids["Hematology"], ids["Oncology"]],
        main_id=ids["Hematology"])

    provider = Provider(org_id=org.id, full_name="Fixture Reader MD", first_name="Fixture",
                        last_name="Reader", credentials="MD", npi="9000000004",
                        npi_matched_at=AT, npi_source="fixture")
    db.add(provider)
    db.flush()
    specialty_links.set_specialty_ids(db, org.id, provider, [ids["Hematology"], ids["Oncology"]],
                                      main_id=ids["Hematology"])
    db.add(OfficeProvider(org_id=org.id, office_id=linked_office.id, provider_id=provider.id))
    db.commit()
    return {"org": org, "users": users, "specs": specs, "ids": ids, "group": group,
            "practice": practice, "blank_office": blank_office, "text_office": text_office,
            "linked_office": linked_office, "both_office": both_office, "provider": provider}


def _count_statements(db_session):
    counter = {"n": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        counter["n"] += 1

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _before)
    return counter, lambda: event.remove(engine, "before_cursor_execute", _before)


def _search_node(client, headers, specialty, office_name):
    resp = client.get("/directory/search", params={"specialty": specialty}, headers=headers)
    assert resp.status_code == 200, resp.text
    nodes = [o for e in resp.json() for p in e["places"] for o in p["offices"]]
    nodes += [o for e in resp.json() for o in e["offices"]]
    nodes += [e["office"] for e in resp.json() if e["office"]]
    return next((o for o in nodes if o["name"] == office_name), None)


@pytest.fixture()
def _gen_client(db_session):
    gen = _client(db_session)
    client = next(gen)
    try:
        yield client
    finally:
        try:
            next(gen)
        except StopIteration:
            pass


def test_blank_text_office_found_by_either_practice_link_at_tier_0(release1, db_session, _gen_client):
    headers = auth_headers("r2b_staff@example.org")
    for specialty in ("Hematology", "Oncology"):
        node = _search_node(_gen_client, headers, specialty, "Fixture Blank Office")
        assert node is not None, specialty
        assert node["match"]["tier"] == 0
        assert node["match"]["reason"] == "main"
        assert node["match"]["label"] == specialty


def test_practice_links_counted_under_both_specialties(release1, db_session, _gen_client):
    resp = _gen_client.get("/specialties", headers=auth_headers("r2b_staff@example.org"))
    assert resp.status_code == 200, resp.text
    counts = {row["value"]: row["count"] for row in resp.json()}
    assert counts["Hematology"] >= 1
    assert counts["Oncology"] >= 1
    # The blank-text office is found by both, so both counts cover it.
    assert counts["Hematology"] == counts["Oncology"]


def test_option_counts_equal_search_counts_including_alias(release1, db_session, _gen_client):
    # Each `/specialties` count equals its search. A blank-text
    # office under a practice linked to Physical Therapy is counted under PT
    # and found by both the catalog spelling and the alias.
    db = db_session
    org = release1["org"]
    ids = release1["ids"]
    physical = Specialty(org_id=org.id, name="Physical Therapy")
    db.add(physical)
    db.flush()
    specialty_links.set_specialty_ids(
        db, org.id, release1["practice"], [ids["Hematology"], ids["Oncology"], physical.id],
        main_id=ids["Hematology"])
    db.commit()

    headers = auth_headers("r2b_staff@example.org")
    resp = _gen_client.get("/specialties", headers=headers)
    assert resp.status_code == 200, resp.text
    for row in resp.json():
        found = _gen_client.get("/offices", params={"specialty": row["value"], "include_closed": "true"},
                                headers=headers)
        assert found.status_code == 200, row["value"]
        assert row["count"] == len({office["id"] for office in found.json()}), row
    for spelling in ("Physical Therapy", "PT"):
        found = _gen_client.get("/offices", params={"specialty": spelling, "include_closed": "true"},
                                headers=headers)
        assert found.status_code == 200, spelling
        assert {office["id"] for office in found.json()} == {release1["blank_office"].id}, spelling


def test_ended_practice_link_finds_nothing(release1, db_session, _gen_client):
    db = db_session
    org = release1["org"]
    practice = release1["practice"]
    ids = release1["ids"]
    specialty_links.end_links(db, org.id, practice, [ids["Hematology"], ids["Oncology"]], at=AT)
    db.commit()

    headers = auth_headers("r2b_staff@example.org")
    for specialty in ("Hematology", "Oncology"):
        node = _search_node(_gen_client, headers, specialty, "Fixture Blank Office")
        assert node is None, specialty
        # The office linked itself still matches through its own links.
        assert _search_node(_gen_client, headers, specialty, "Fixture Both Office") is not None
    resp = _gen_client.get("/specialties", headers=headers)
    counts = {row["value"]: row["count"] for row in resp.json()}
    assert counts["Hematology"] == 1
    assert counts["Oncology"] == 1


def test_another_orgs_practice_links_never_match(db_session, _gen_client):
    db = db_session
    org_a = Organization(name="Fixture Readers A", slug="fixture-readers-a")
    turn_on_specialty_links(org_a)
    org_b = Organization(name="Fixture Readers B", slug="fixture-readers-b")
    turn_on_specialty_links(org_b)
    db.add_all([org_a, org_b])
    db.flush()
    for org in (org_a, org_b):
        db.add(User(org_id=org.id, username=f"r2bx_{org.slug}", email=f"r2bx_{org.slug}@example.org",
                    auth_email=f"r2bx_{org.slug}@example.org", role=Role.staff))
        db.add(Specialty(org_id=org.id, name="Oncology"))
    db.flush()
    group_b = DirectoryGroup(org_id=org_b.id, name="Fixture B Group")
    db.add(group_b)
    db.flush()
    practice_b = Practice(org_id=org_b.id, group_id=group_b.id, name="Fixture B Practice")
    db.add(practice_b)
    db.flush()
    oncology_b = db.query(Specialty).filter(
        Specialty.org_id == org_b.id, Specialty.name == "Oncology").one()
    specialty_links.set_specialty_ids(db, org_b.id, practice_b, [oncology_b.id],
                                      main_id=oncology_b.id)
    group_a = DirectoryGroup(org_id=org_a.id, name="Fixture A Group")
    db.add(group_a)
    db.flush()
    practice_a = Practice(org_id=org_a.id, group_id=group_a.id, name="Fixture A Practice")
    db.add(practice_a)
    db.flush()
    office_a = Office(org_id=org_a.id, provider_name="Fixture A Office", specialty="",
                      practice_id=practice_a.id, group_id=group_a.id)
    db.add(office_a)
    db.commit()

    client = _gen_client
    user_a = next(u for u in db.query(User).filter(User.org_id == org_a.id).all())
    node = _search_node(client, {"X-Dev-User-Email": user_a.email}, "Oncology", "Fixture A Office")
    assert node is None


def test_links_on_search_page_query_count_bounded(release1, db_session, _gen_client):
    headers = auth_headers("r2b_staff@example.org")
    _gen_client.get("/directory/search", params={"specialty": "Hematology"}, headers=headers)
    counter, stop = _count_statements(db_session)
    try:
        resp = _gen_client.get("/directory/search", params={"specialty": "Hematology"}, headers=headers)
    finally:
        stop()
    assert resp.status_code == 200
    assert counter["n"] <= 40, counter["n"]


def test_links_on_option_counts_query_count_bounded(release1, db_session, _gen_client):
    headers = auth_headers("r2b_staff@example.org")
    counter, stop = _count_statements(db_session)
    try:
        resp = _gen_client.get("/specialties", headers=headers)
    finally:
        stop()
    assert resp.status_code == 200
    # 7 reads + the practice-link pass + the switch read.
    assert counter["n"] <= 12, counter["n"]


def _held_with_structure(db, with_links: bool) -> dict:
    """The golden clinic plus one group, practice and place (two offices
    assigned to them), optionally with office, practice, provider and
    subspecialty links planted -- live links redundant with the stored main
    values (so the stored text and main columns read exactly as without
    them), plus ended links. The blank-text office sits under the held
    practice, and the linked build plants a live non-main Podiatry practice
    link, so the blank-text practice tier is exercised (a held clinic
    keeps the narrow check, so every golden read still matches). Returns the
    golden `data` plus the new rows."""
    from . import clinic_golden

    from app.models import PracticeSpecialty, ProviderSpecialty, SubspecialtySpecialty
    from app.models import DirectoryGroup as DG
    from app.models import Facility as Fac
    from app.models import OfficeSpecialty as OS

    data = clinic_golden.build_clinic(db)
    org = data["org"]
    group = DG(org_id=org.id, name="Fixture Held Group")
    db.add(group)
    db.flush()
    practice = Practice(org_id=org.id, group_id=group.id, name="Fixture Held Practice")
    db.add(practice)
    db.flush()
    facility = Fac(org_id=org.id, group_id=group.id, name="Fixture Held Place",
                   address_line="1 Example Way")
    db.add(facility)
    db.flush()
    north = data["offices"]["cardio_north"]
    north.group_id = group.id
    north.practice_id = practice.id
    north.facility_id = facility.id
    # SQLite's CURRENT_TIMESTAMP has whole-second resolution, and the plain
    # and linked databases build one after the other: without this pin the
    # re-parenting update stamps a different `updated_at` per database and
    # the byte comparison flakes across a second boundary. An explicit value
    # overrides `onupdate`.
    north.updated_at = clinic_golden.FIXED
    blank = data["offices"]["blank"]
    blank.group_id = group.id
    blank.practice_id = practice.id
    blank.updated_at = clinic_golden.FIXED
    if with_links:
        cardio = data["specialties"]["Cardiology"]
        family = data["specialties"]["Family Medicine"]
        podiatry = data["specialties"]["Podiatry"]
        speech = data["specialties"]["Speech Therapy"]
        # Live links redundant with the stored mains (no visible change);
        # practice and provider links with no main (no main-column change);
        # ended links of every kind (count as no link). The live Podiatry
        # practice link is non-redundant with the blank office's empty text,
        # so a links-on org would match it at tier 0; the ended practice
        # link uses Speech Therapy (one live + one ended row per practice
        # specialty: the link tables key on it).
        specialty_links.set_specialty_ids(db, org.id, north, [cardio.id], main_id=cardio.id)
        db.add(OS(org_id=org.id, office_id=north.id, specialty_id=podiatry.id,
                  is_main=False, position=9, ended_at=AT))
        db.add(OS(org_id=org.id, office_id=north.id, specialty_id=family.id,
                  is_main=False, position=8, ended_at=AT))
        specialty_links.set_specialty_ids(db, org.id, practice, [cardio.id, podiatry.id],
                                          main_id=None)
        db.add(PracticeSpecialty(org_id=org.id, practice_id=practice.id, specialty_id=speech.id,
                                 is_main=False, position=9, ended_at=AT))
        person = data["person"]
        specialty_links.set_specialty_ids(db, org.id, person, [cardio.id], main_id=None)
        db.add(ProviderSpecialty(org_id=org.id, provider_id=person.id, specialty_id=podiatry.id,
                                 is_main=False, position=5, ended_at=AT))
        sleep = db.query(Subspecialty).filter(Subspecialty.org_id == org.id).first()
        specialty_links.set_specialty_ids(db, org.id, sleep, [cardio.id], main_id=cardio.id)
        db.add(SubspecialtySpecialty(org_id=org.id, subspecialty_id=sleep.id,
                                     specialty_id=podiatry.id,
                                     is_main=False, position=5, ended_at=AT))
    db.commit()
    data.update({"held_group": group, "held_practice": practice, "held_place": facility})
    return data


def test_held_clinic_with_planted_links_answers_golden_bytes_identical(tmp_path):
    # The golden capture includes writes (edits, account creates), so the
    # with/without comparison runs on two identical databases, not one twice.
    from . import clinic_golden

    db_plain = clinic_golden.make_session(str(tmp_path / "clinic-plain.db"))
    db_linked = clinic_golden.make_session(str(tmp_path / "clinic-linked.db"))
    try:
        plain = _held_with_structure(db_plain, with_links=False)
        linked = _held_with_structure(db_linked, with_links=True)
        from app.models import OfficeSpecialty as OS

        assert db_linked.query(OS).filter(OS.org_id == linked["org"].id).count() >= 2
        before = clinic_golden.capture(db_plain, plain)
        after = clinic_golden.capture(db_linked, linked)
        assert sorted(after) == sorted(before)
        for key in sorted(before):
            assert after[key]["url"] == before[key]["url"], key
            assert after[key]["status"] == before[key]["status"], key
            assert after[key]["headers"] == before[key]["headers"], key
            assert after[key]["body"] == before[key]["body"], key
    finally:
        db_plain.close()
        db_linked.close()


def test_held_clinic_with_links_hides_release1_keys_and_extra_reads(tmp_path):
    import json as _json

    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.main import app as main_app

    from . import clinic_golden

    def _read(db, data: dict) -> dict:
        def _get_db():
            yield db

        main_app.dependency_overrides[get_db] = _get_db
        try:
            with TestClient(main_app) as client:
                staff = {"X-Dev-User-Email": data["users"]["staff"].email}
                steward = {"X-Dev-User-Email": data["users"]["steward"].email}
                out = {}
                for key, headers, url in (
                    ("me", staff, "/me"),
                    ("group", staff, f"/directory/groups/{data['held_group'].id}"),
                    ("place", staff, f"/directory/places/{data['held_place'].id}"),
                ):
                    resp = client.get(url, headers=headers)
                    out[key] = (resp.status_code, resp.text)
                return out
        finally:
            main_app.dependency_overrides.clear()

    db_plain = clinic_golden.make_session(str(tmp_path / "clinic2-plain.db"))
    db_linked = clinic_golden.make_session(str(tmp_path / "clinic2-linked.db"))
    try:
        plain_data = _held_with_structure(db_plain, with_links=False)
        linked_data = _held_with_structure(db_linked, with_links=True)
        plain = _read(db_plain, plain_data)
        linked = _read(db_linked, linked_data)

        def _normalised(item):
            status, text = item
            try:
                body = _json.loads(text)
            except ValueError:
                return status, text
            if isinstance(body, dict):
                body.pop("id", None)  # random uuid per database, not a read
                # /me carries no clock in its body (the `Date` header does; tests/test_me.py), so nothing else
                # is popped.
            return status, _json.dumps(body, sort_keys=True)

        assert {k: _normalised(v) for k, v in plain.items()} == {
            k: _normalised(v) for k, v in linked.items()}
        assert "release1" not in _json.loads(plain["me"][1])
        # Direct: the held group/place records carry no `specialties` key and
        # their person refs carry no `npi` either (not just equality between
        # the two builds).
        group_body = _json.loads(linked["group"][1])
        assert group_body["practices"], "held group holds the held practice"
        assert all("specialties" not in practice for practice in group_body["practices"])
        place_body = _json.loads(linked["place"][1])
        assert place_body["offices"], "held place holds the held office"
        for office in place_body["offices"]:
            assert "specialties" not in office
            for person in office["people"]:
                assert "specialties" not in person
                assert "npi" not in person
    finally:
        db_plain.close()
        db_linked.close()


def test_presets_lead_with_children_for_non_main_pediatric_link(release1, db_session):
    from app import age_filter

    assert age_filter.presets_for("Cardiology", others=("Pediatric Cardiology",))[0] == "children_under_18"
    assert age_filter.presets_for("Cardiology")[0] == "all_ages"


def test_known_value_from_non_main_link_is_not_new(release1, db_session):
    from app import new_values

    known = new_values._known(db_session, release1["org"].id)
    assert "Oncology" in known["specialty"]
    assert "Pediatric Cardiology" in known["specialty"]
