"""One small synthetic fixture for the directory search. Made-up names
only, two organizations. The directory search tests import
`build()`; the web app keeps a matching copy.

Usage::

    from tests import directory_fixture

    def test_x(db_session, tmp_path, monkeypatch):
        data = directory_fixture.build(db_session)
        directory_fixture.use_aliases_file(tmp_path, monkeypatch)
        ...
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from app import specialty_aliases
from app.models import (
    ContactLine,
    DirectoryGroup,
    DirectorySource,
    Facility,
    FacilityTag,
    GroupAlias,
    GroupTag,
    Office,
    OfficeProvider,
    OfficeSubspecialty,
    OfficeTag,
    Organization,
    Practice,
    PracticeTag,
    Provider,
    ProviderTag,
    Role,
    Specialty,
    Subspecialty,
    Tag,
    Town,
    User,
)

from ._specialty_links import turn_on_specialty_links


def _org(db, name: str, slug: str, kind: str = "tenant") -> Organization:
    org = Organization(name=name, slug=slug, kind=kind)
    db.add(org)
    db.flush()
    return org


def _user(db, org: Organization, username: str, role: Role = Role.staff) -> User:
    u = User(org_id=org.id, username=username, email=f"{username}@example.org",
              auth_email=f"{username}@example.org", role=role)
    db.add(u)
    db.flush()
    return u


def build(db) -> dict:
    """Builds the fixture in `db` (a `db_session`-style SQLAlchemy Session)
    and returns every row a test might want, keyed for readability. Commits
    once at the end."""
    org_a = _org(db, "Fixture Health System (org)", "fixture-health")
    # Org A uses specialty links, so its saves write links and its search
    # uses the widened names.
    turn_on_specialty_links(org_a)
    db.flush()
    org_b = _org(db, "Fixture Clinic (org)", "fixture-clinic")
    user_a = _user(db, org_a, "fixture_health_user")
    user_b = _user(db, org_b, "fixture_clinic_user")

    # --- Org A: the "master-shaped" organization -------------------------
    town_a = Town(org_id=org_a.id, name="Fixture Town", state="WI")
    db.add(town_a)
    db.flush()

    specialty_cardio_a = Specialty(org_id=org_a.id, name="Cardiology")
    specialty_ent_a = Specialty(org_id=org_a.id, name="Otolaryngology (ENT)")
    specialty_pt_a = Specialty(org_id=org_a.id, name="Physical Therapy")
    db.add_all([specialty_cardio_a, specialty_ent_a, specialty_pt_a])
    db.flush()

    group_a = DirectoryGroup(
        org_id=org_a.id, name="Fixture Health System", legal_name="Fixture Health System, Inc.",
        kind="health_system",
    )
    db.add(group_a)
    db.flush()

    # A former name (the "Larkmoor" role: matches by alias, never by the
    # legal name) and the legal-name alias, which name search must exclude.
    alias_former = GroupAlias(org_id=org_a.id, group_id=group_a.id, alias="Sunrise Health", kind="former_name")
    alias_legal = GroupAlias(
        org_id=org_a.id, group_id=group_a.id, alias="Fixture Health System, Inc.", kind="also_known_as")
    db.add_all([alias_former, alias_legal])
    db.flush()

    practice_cardio = Practice(org_id=org_a.id, group_id=group_a.id, name="Fixture Cardiology Group",
                                specialty_id=specialty_cardio_a.id)
    practice_ent = Practice(org_id=org_a.id, group_id=group_a.id, name="Fixture ENT Group",
                             specialty_id=specialty_ent_a.id)
    practice_rehab = Practice(org_id=org_a.id, group_id=group_a.id, name="Fixture Rehab Group",
                               specialty_id=None)
    db.add_all([practice_cardio, practice_ent, practice_rehab])
    db.flush()

    facility_building = Facility(org_id=org_a.id, group_id=group_a.id, name="Fixture Medical Building",
                                  kind="site", address_line="1 Example Way", town_id=town_a.id, state="WI")
    facility_hospital = Facility(org_id=org_a.id, group_id=group_a.id, name="Fixture Hospital Campus",
                                  kind="hospital", address_line="2 Example Way", town_id=town_a.id, state="WI")
    db.add_all([facility_building, facility_hospital])
    db.flush()

    # Tags (created after the rows they attach to exist).
    tag_pt_service = Tag(org_id=org_a.id, tag_type="service", name="Physical Therapy")
    tag_allergy_service_a = Tag(org_id=org_a.id, tag_type="service", name="Allergy")
    db.add_all([tag_pt_service, tag_allergy_service_a])
    db.flush()

    # Practice-only label: the practice carries "Physical
    # Therapy" but none of its own offices are labelled or tokened for it.
    db.add(PracticeTag(org_id=org_a.id, practice_id=practice_rehab.id, tag_id=tag_pt_service.id,
                        source_url="https://fixture.example/rehab"))

    # A place label on the hospital campus.
    db.add(FacilityTag(org_id=org_a.id, facility_id=facility_hospital.id, tag_id=tag_allergy_service_a.id,
                        source_url="https://fixture.example/hospital"))
    db.flush()

    # --- Offices: both shapes -------------------------------------------
    # Loader-shaped: specialty text set, location is the town name,
    # site_label is the building name.
    office_stage1 = Office(
        org_id=org_a.id, provider_name="Fixture Cardiology Office", specialty="Cardiology",
        location="Fixture Town", site_label="Fixture Medical Building", address_line="1 Example Way",
        group_id=group_a.id, practice_id=practice_cardio.id, facility_id=facility_building.id,
        town_id=town_a.id,
    )
    # Roster-shaped, linked: blank specialty text, location is the town
    # name -- its main specialty comes from the practice.
    office_roster_post_c12 = Office(
        org_id=org_a.id, provider_name="Fixture Cardiology Annex", specialty="",
        location="Fixture Town", address_line="1 Example Way",
        group_id=group_a.id, practice_id=practice_cardio.id, facility_id=facility_building.id,
        town_id=town_a.id,
    )
    # Roster-shaped, older form: location is the building name,
    # not the town, and unlinked -- behaves as an unlinked office does.
    office_roster_pre_c12 = Office(
        org_id=org_a.id, provider_name="Fixture Cardiology Satellite", specialty="",
        location="Fixture Medical Building",
    )
    db.add_all([office_stage1, office_roster_post_c12, office_roster_pre_c12])
    db.flush()

    # Allergy found only through an office label.
    office_label_allergy = Office(
        org_id=org_a.id, provider_name="Fixture ENT and Allergy Office", specialty="",
        location="Fixture Town", group_id=group_a.id, practice_id=practice_ent.id,
        facility_id=facility_building.id, town_id=town_a.id,
    )
    db.add(office_label_allergy)
    db.flush()
    db.add(OfficeTag(org_id=org_a.id, office_id=office_label_allergy.id, tag_id=tag_allergy_service_a.id,
                      source_url="https://fixture.example/ent-allergy"))

    # Allergy found only through a person label.
    office_person_allergy = Office(
        org_id=org_a.id, provider_name="Fixture ENT Associates", specialty="",
        location="Fixture Town", group_id=group_a.id, practice_id=practice_ent.id,
        facility_id=facility_building.id, town_id=town_a.id,
    )
    db.add(office_person_allergy)
    db.flush()
    provider_lee = Provider(org_id=org_a.id, full_name="Ana Lee, MD", first_name="Ana", last_name="Lee",
                             credentials="MD", specialty_id=specialty_ent_a.id)
    db.add(provider_lee)
    db.flush()
    db.add(OfficeProvider(org_id=org_a.id, office_id=office_person_allergy.id, provider_id=provider_lee.id))
    db.add(ProviderTag(org_id=org_a.id, provider_id=provider_lee.id, tag_id=tag_allergy_service_a.id,
                        source_url="https://fixture.example/dr-lee"))

    # The rehab practice's own two offices -- context only, never PT-marked.
    rehab_office_1 = Office(
        org_id=org_a.id, provider_name="Fixture Rehab Office North", specialty="",
        location="Fixture Town", group_id=group_a.id, practice_id=practice_rehab.id,
        facility_id=facility_building.id, town_id=town_a.id,
    )
    rehab_office_2 = Office(
        org_id=org_a.id, provider_name="Fixture Rehab Office South", specialty="",
        location="Fixture Town", group_id=group_a.id, practice_id=practice_rehab.id,
        facility_id=facility_building.id, town_id=town_a.id,
    )
    db.add_all([rehab_office_1, rehab_office_2])

    # A context office at the hospital campus, under the place label above.
    hospital_office = Office(
        org_id=org_a.id, provider_name="Fixture Hospital Office", specialty="Cardiology",
        location="Fixture Town", group_id=group_a.id, practice_id=practice_cardio.id,
        facility_id=facility_hospital.id, town_id=town_a.id,
    )
    db.add(hospital_office)
    db.flush()

    # An NPI citation from the national registry, for the person record.
    db.add(DirectorySource(
        org_id=org_a.id, provider_id=provider_lee.id, field="npi", value="9234567893",
        source_url="https://npiregistry.cms.hhs.gov/api/?number=9234567893",
        source_class="government", retrieved_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    ))
    provider_lee.npi = "9234567893"
    provider_lee.npi_matched_at = datetime(2026, 9, 1, tzinfo=timezone.utc)

    # --- Org B: the clinic, for the "Listed" (subspecialty-token) tier ---
    specialty_pt_b = Specialty(org_id=org_b.id, name="Physical Therapy")
    specialty_ot_b = Specialty(org_id=org_b.id, name="Occupational Therapy")
    specialty_speech_b = Specialty(org_id=org_b.id, name="Speech Therapy")
    specialty_allergy_b = Specialty(org_id=org_b.id, name="Allergy")
    db.add_all([specialty_pt_b, specialty_ot_b, specialty_speech_b, specialty_allergy_b])
    db.flush()

    subspecialty_allergy_b = Subspecialty(org_id=org_b.id, name="Allergy")
    db.add(subspecialty_allergy_b)
    db.flush()

    office_joint_ptot = Office(
        org_id=org_b.id, provider_name="Fixture Clinic PT/OT Office", specialty="PT/OT", location="",
    )
    office_plain_allergy = Office(
        org_id=org_b.id, provider_name="Fixture Clinic Allergy Office", specialty="Allergy", location="",
    )
    office_listed_speech = Office(
        org_id=org_b.id, provider_name="Fixture Clinic Speech Office", specialty="",
        subspecialty="Speech", location="",
    )
    office_listed_pt = Office(
        org_id=org_b.id, provider_name="Fixture Clinic PT Office", specialty="",
        subspecialty="PT", location="",
    )
    office_listed_allergy_sinus = Office(
        org_id=org_b.id, provider_name="Fixture Clinic Allergy Sinus Office", specialty="",
        subspecialty="Allergy, Sinus", location="",
    )
    db.add_all([
        office_joint_ptot, office_plain_allergy, office_listed_speech, office_listed_pt,
        office_listed_allergy_sinus,
    ])
    db.flush()
    db.add(OfficeSubspecialty(office_id=office_listed_allergy_sinus.id, subspecialty_id=subspecialty_allergy_b.id))

    db.commit()

    return {
        "org_a": org_a, "org_b": org_b, "user_a": user_a, "user_b": user_b,
        "town_a": town_a,
        "specialties_a": {"cardiology": specialty_cardio_a, "ent": specialty_ent_a, "pt": specialty_pt_a},
        "specialties_b": {
            "pt": specialty_pt_b, "ot": specialty_ot_b, "speech": specialty_speech_b,
            "allergy": specialty_allergy_b,
        },
        "subspecialty_allergy_b": subspecialty_allergy_b,
        "group_a": group_a, "aliases_a": {"former": alias_former, "legal": alias_legal},
        "practices_a": {"cardiology": practice_cardio, "ent": practice_ent, "rehab": practice_rehab},
        "facilities_a": {"building": facility_building, "hospital": facility_hospital},
        "tags_a": {"pt_service": tag_pt_service, "allergy_service": tag_allergy_service_a},
        "providers_a": {"lee": provider_lee},
        "offices_a": {
            "stage1": office_stage1, "roster_post_c12": office_roster_post_c12,
            "roster_pre_c12": office_roster_pre_c12, "office_label_allergy": office_label_allergy,
            "person_label_allergy": office_person_allergy, "rehab_1": rehab_office_1,
            "rehab_2": rehab_office_2, "hospital_office": hospital_office,
        },
        "offices_b": {
            "joint_ptot": office_joint_ptot, "plain_allergy": office_plain_allergy,
            "listed_speech": office_listed_speech, "listed_pt": office_listed_pt,
            "listed_allergy_sinus": office_listed_allergy_sinus,
        },
    }


def aliases_payload() -> dict:
    """The reviewed-list content this fixture's offices assume ("PT", "Speech",
    "OT", "PT/OT" and "Physiotherapy"; the same names, since they are
    standard vocabulary, not a clinic's)."""
    decided = "2026-09-24"
    return {
        "entries": [
            {"name": "PT", "stands_for": ["Physical Therapy"], "kind": "abbreviation",
             "read_by": "fixture", "decided": decided},
            {"name": "Speech", "stands_for": ["Speech Therapy"], "kind": "short_form",
             "read_by": "fixture", "decided": decided},
            {"name": "OT", "stands_for": ["Occupational Therapy"], "kind": "abbreviation",
             "read_by": "fixture", "decided": decided},
            {"name": "PT/OT", "stands_for": ["Physical Therapy", "Occupational Therapy"], "kind": "joint_name",
             "read_by": "fixture", "decided": decided},
            {"name": "Physiotherapy", "stands_for": ["Physical Therapy"], "kind": "other_name",
             "read_by": "fixture", "decided": decided},
        ],
        "not_same": [
            {"name": "Allergy Immunotherapy", "near": "Allergy", "why": "a treatment, not the specialty itself",
             "read_by": "fixture", "decided": decided},
        ],
    }


def use_aliases_file(tmp_path, monkeypatch) -> Path:
    """Writes this fixture's reviewed-list file to `tmp_path` and points
    `app.specialty_aliases` at it for the test (the loader's
    path is monkeypatched). Call after `build()`; `monkeypatch` reverts it
    at test teardown."""
    path = Path(tmp_path) / "specialty_aliases.json"
    path.write_text(json.dumps(aliases_payload()), encoding="utf-8")
    monkeypatch.setattr(specialty_aliases, "DEFAULT_PATH", path)
    # Narrow reads read the frozen held list, so a
    # test that stands in one reviewed list stands in both.
    monkeypatch.setattr(specialty_aliases, "HELD_DEFAULT_PATH", path)
    specialty_aliases.reset_cache_for_tests()
    return path
