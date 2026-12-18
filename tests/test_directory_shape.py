"""The directory shape's guarantees, enforced by the database itself.

SQLite runs with foreign keys on (conftest.py), so the composite keys and the
portable checks behave here as they do in Postgres: a link into another
organization, a practice from a different group, a contact line with no number
or two owners, a second copy of one core row, an NPI without the date the
public file matched -- each is refused by the database, not by application
code that might forget.
"""
from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import (
    ContactLine,
    DirectoryAuditRow,
    DirectoryGroup,
    DirectorySource,
    Facility,
    FacilityTag,
    GroupTag,
    Office,
    OfficeProvider,
    OfficeTag,
    Organization,
    Practice,
    PracticeTag,
    Provider,
    ProviderAffiliation,
    ProviderLicense,
    ProviderTag,
    Specialty,
    Tag,
    Town,
)

from ._specialty_links import turn_on_specialty_links

NOW = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def two_orgs(db_session):
    core = Organization(name="ReferralFinderX core", slug="rfx-core", kind="core")
    clinic = Organization(name="A Clinic", slug="a-clinic")
    db_session.add_all([core, clinic])
    db_session.flush()

    def shape(org, tag):
        specialty = Specialty(org_id=org.id, name=f"{tag} Cardiology")
        group = DirectoryGroup(org_id=org.id, name=f"{tag} Health", kind="health_system")
        db_session.add_all([specialty, group])
        db_session.flush()
        practice = Practice(org_id=org.id, group_id=group.id, specialty_id=specialty.id,
                            name=f"{tag} Health Cardiology")
        facility = Facility(org_id=org.id, group_id=group.id, address_line="1 Example St")
        provider = Provider(org_id=org.id, full_name=f"{tag} Jane Doe")
        program = Tag(org_id=org.id, tag_type="service", name=f"{tag} Cardiac Rehab")
        db_session.add_all([practice, facility, provider, program])
        db_session.flush()
        office = Office(org_id=org.id, provider_name=f"{tag} Health Cardiology", group_id=group.id,
                        practice_id=practice.id, facility_id=facility.id)
        db_session.add(office)
        db_session.flush()
        return {"org": org, "specialty": specialty, "group": group, "practice": practice,
                "facility": facility, "provider": provider, "program": program, "office": office}

    a, b = shape(core, "Core"), shape(clinic, "Clinic")
    db_session.commit()
    return a, b


def _refused(db_session, *rows):
    db_session.add_all(rows)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_a_link_into_another_organization_is_refused(db_session, two_orgs):
    a, b = two_orgs
    org = a["org"].id
    _refused(db_session, OfficeProvider(org_id=org, office_id=a["office"].id, provider_id=b["provider"].id))
    _refused(db_session, Practice(org_id=org, group_id=b["group"].id, name="Stray"))
    _refused(db_session, Practice(org_id=org, group_id=a["group"].id, specialty_id=b["specialty"].id,
                                  name="Stray specialty"))
    _refused(db_session, ProviderAffiliation(org_id=org, provider_id=a["provider"].id,
                                             kind="health_system", group_id=b["group"].id))
    _refused(db_session, ProviderLicense(org_id=org, provider_id=b["provider"].id, state="WI", number="MD1"))
    _refused(db_session, OfficeTag(org_id=org, office_id=a["office"].id, tag_id=b["program"].id))
    _refused(db_session, FacilityTag(org_id=org, facility_id=b["facility"].id, tag_id=a["program"].id))
    _refused(db_session, PracticeTag(org_id=org, practice_id=b["practice"].id, tag_id=a["program"].id))
    _refused(db_session, GroupTag(org_id=org, group_id=b["group"].id, tag_id=a["program"].id))
    _refused(db_session, ContactLine(org_id=org, office_id=b["office"].id, label="Stray", phone="262-555-0100"))
    _refused(db_session, ContactLine(org_id=org, office_id=a["office"].id, label="Stray program",
                                     phone="262-555-0100", tag_id=b["program"].id))


def test_an_office_cannot_join_a_practice_or_place_of_another_group(db_session, two_orgs):
    a, _ = two_orgs
    other = DirectoryGroup(org_id=a["org"].id, name="Independent Group")
    db_session.add(other)
    db_session.commit()
    _refused(db_session, Office(org_id=a["org"].id, provider_name="Mismatch", group_id=other.id,
                                practice_id=a["practice"].id))
    _refused(db_session, Office(org_id=a["org"].id, provider_name="Mismatch", group_id=other.id,
                                facility_id=a["facility"].id))


def test_a_practice_or_place_link_needs_its_group(db_session, two_orgs):
    """A composite key with a null column is not checked, so the check closes
    the hole a practice link without a group would open."""
    a, _ = two_orgs
    _refused(db_session, Office(org_id=a["org"].id, provider_name="No group", practice_id=a["practice"].id))


def test_two_offices_of_one_practice_may_share_a_place(db_session, two_orgs):
    """Two suites, or two buildings of one campus: one practice option can be
    at one facility more than once."""
    a, _ = two_orgs
    db_session.add(Office(org_id=a["org"].id, provider_name="Core Health Cardiology, Suite 200",
                          group_id=a["group"].id, practice_id=a["practice"].id, facility_id=a["facility"].id))
    db_session.commit()
    same_place = db_session.query(Office).filter_by(
        org_id=a["org"].id, practice_id=a["practice"].id, facility_id=a["facility"].id)
    assert same_place.count() == 2


def test_there_is_only_one_core(db_session, two_orgs):
    _refused(db_session, Organization(name="Second core", slug="second-core", kind="core"))


def test_two_groups_may_share_an_advertised_name_but_not_a_business_record(db_session, two_orgs):
    """Groups are named as advertised, and two unrelated
    independents can advertise the same name. The state business record is
    what identifies an organization, so it belongs to one group only."""
    a, b = two_orgs
    org = a["org"].id
    db_session.add_all([
        DirectoryGroup(org_id=org, name="Family Medicine Associates", legal_name="FMA of New Berlin, Inc.",
                       business_record_state="WI", business_record_id="000123456"),
        DirectoryGroup(org_id=org, name="Family Medicine Associates", legal_name="FMA Twin Lakes LLC",
                       business_record_state="WI", business_record_id="000654321"),
        # No record found yet: blank records do not collide.
        DirectoryGroup(org_id=org, name="Family Medicine Associates"),
        DirectoryGroup(org_id=org, name="Another Practice"),
    ])
    db_session.commit()
    _refused(db_session, DirectoryGroup(org_id=org, name="A Renamed Practice", business_record_state="WI",
                                        business_record_id="000123456"))
    # Another organization keeps its own directory, record and all.
    db_session.add(DirectoryGroup(org_id=b["org"].id, name="Family Medicine Associates",
                                  business_record_state="WI", business_record_id="000123456"))
    db_session.commit()


def test_one_tenant_row_per_core_row(db_session, two_orgs):
    """uq_<table>_org_core_source: a sync from the core must find exactly one
    tenant row for each core row. Rows a tenant made itself carry no core row
    and never collide."""
    core, clinic = two_orgs
    org = clinic["org"].id
    # Hold-back: only an organization with specialty links
    # may hold rows copied from the core.
    turn_on_specialty_links(clinic["org"])
    db_session.commit()
    copies = [
        (Office, core["office"].id, {"provider_name": "Copied office"}),
        (Provider, core["provider"].id, {"full_name": "Copied provider"}),
        (DirectoryGroup, core["group"].id, {"name": "Copied group"}),
        (Practice, core["practice"].id, {"group_id": clinic["group"].id, "name": "Copied practice"}),
        (Facility, core["facility"].id, {"group_id": clinic["group"].id, "name": "Copied place"}),
    ]
    for model, core_id, fields in copies:
        db_session.add(model(org_id=org, core_source_id=core_id, **fields))
        db_session.commit()
        second = {k: (f"{v} again" if isinstance(v, str) else v) for k, v in fields.items()}
        _refused(db_session, model(org_id=org, core_source_id=core_id, **second))
    # Two rows of the tenant's own, neither copied from the core.
    db_session.add_all([Office(org_id=org, provider_name="Own office 1"),
                        Office(org_id=org, provider_name="Own office 2")])
    db_session.commit()


def test_an_npi_needs_the_date_the_public_file_matched(db_session, two_orgs):
    a, _ = two_orgs
    _refused(db_session, Provider(org_id=a["org"].id, full_name="No match date", npi="9234567893"))
    ok = Provider(org_id=a["org"].id, full_name="Matched", npi="9234567893", npi_matched_at=NOW,
                  npi_source="NPPES weekly 2026-09-14")
    db_session.add(ok)
    db_session.commit()
    _refused(db_session, Provider(org_id=a["org"].id, full_name="Same NPI twice", npi="9234567893",
                                  npi_matched_at=NOW))


def test_a_license_is_recorded_once_per_state_and_number(db_session, two_orgs):
    a, _ = two_orgs
    org, provider = a["org"].id, a["provider"].id
    db_session.add_all([
        ProviderLicense(org_id=org, provider_id=provider, state="WI", number="MD12345", status="active",
                        checked_at=NOW, source_url="https://health.example.org/licenses", source_class="government"),
        # The same number in another state is another license.
        ProviderLicense(org_id=org, provider_id=provider, state="MA", number="MD12345"),
    ])
    db_session.commit()
    _refused(db_session, ProviderLicense(org_id=org, provider_id=provider, state="WI", number="MD12345",
                                         status="inactive"))
    _refused(db_session, ProviderLicense(org_id=org, provider_id=provider, state="CT", number="C-1",
                                         status="lapsed"))
    _refused(db_session, ProviderLicense(org_id=org, provider_id=provider, state="CT", number="C-1",
                                         source_class="healthgrades"))


def test_a_tag_is_typed_and_may_live_on_a_person_or_any_layer(db_session, two_orgs):
    """A tag lives on the provider wherever the page ties it to one; where it
    names no person, it lives on the layer the page ties it to instead --
    an office, a place, a practice or a group. A tag on each layer is accepted."""
    a, _ = two_orgs
    org = a["org"].id
    _refused(db_session, Tag(org_id=org, tag_type="specialty", name="Not a tag type"))
    tag = Tag(org_id=org, tag_type="procedure", name="Cardiac catheterization")
    db_session.add(tag)
    db_session.commit()
    db_session.add(ProviderTag(org_id=org, provider_id=a["provider"].id, tag_id=tag.id))
    db_session.add(OfficeTag(org_id=org, office_id=a["office"].id, tag_id=a["program"].id,
                             source_url="https://core.example/locations/main", source_class="official-site"))
    db_session.add(FacilityTag(org_id=org, facility_id=a["facility"].id, tag_id=tag.id))
    db_session.add(PracticeTag(org_id=org, practice_id=a["practice"].id, tag_id=tag.id))
    db_session.add(GroupTag(org_id=org, group_id=a["group"].id, tag_id=tag.id))
    db_session.commit()
    _refused(db_session, Tag(org_id=org, tag_type="procedure", name="cardiac CATHETERIZATION"))


def test_a_contact_line_has_one_owner_and_a_number(db_session, two_orgs):
    """A program's own line under an office, or a practice-wide fax: exactly
    one of office and practice, and at least one of phone and fax."""
    a, _ = two_orgs
    org = a["org"].id
    _refused(db_session, ContactLine(org_id=org, label="Nobody's", phone="262-555-0100"))
    _refused(db_session, ContactLine(org_id=org, office_id=a["office"].id, practice_id=a["practice"].id,
                                     label="Both", phone="262-555-0100"))
    _refused(db_session, ContactLine(org_id=org, office_id=a["office"].id, label="No number"))
    db_session.add_all([
        ContactLine(org_id=org, office_id=a["office"].id, label="Cardiac rehab", phone="262-555-0150",
                    tag_id=a["program"].id),
        ContactLine(org_id=org, practice_id=a["practice"].id, label="Referral fax", fax="262-555-0199"),
    ])
    db_session.commit()
    # One line per label under one owner.
    _refused(db_session, ContactLine(org_id=org, office_id=a["office"].id, label="CARDIAC REHAB",
                                     phone="262-555-0151"))


def test_a_town_name_repeats_across_states_but_not_within_one(db_session, two_orgs):
    """Jefferson, WI and Jefferson, OR are two towns; a second Jefferson, WI is not.
    A town whose state is still blank behaves as before a state was recorded:
    its name alone is unique."""
    a, b = two_orgs
    org = a["org"].id
    db_session.add_all([
        Town(org_id=org, name="Jefferson", state="WI", county="Jefferson County"),
        Town(org_id=org, name="Jefferson", state="OR", county="Madison County"),
        Town(org_id=org, name="Caledonia"),
    ])
    db_session.commit()
    _refused(db_session, Town(org_id=org, name="JEFFERSON", state="WI"))
    _refused(db_session, Town(org_id=org, name="caledonia"))
    # Another organization keeps its own vocabulary.
    db_session.add(Town(org_id=b["org"].id, name="Jefferson", state="WI"))
    db_session.commit()


def test_a_citation_names_exactly_one_row_and_an_allowed_class(db_session, two_orgs):
    a, _ = two_orgs
    base = dict(org_id=a["org"].id, field="phone", value="2625550100", source_url="https://x.example")
    _refused(db_session, DirectorySource(**base, source_class="official-site"))
    _refused(db_session, DirectorySource(**base, source_class="official-site",
                                         group_id=a["group"].id, office_id=a["office"].id))
    _refused(db_session, DirectorySource(**base, source_class="healthgrades", office_id=a["office"].id))
    _refused(db_session, DirectorySource(**base, source_class="official-site", page_kind="rating_site",
                                         office_id=a["office"].id))
    db_session.add(DirectorySource(**base, source_class="org-social", page_kind="social", office_id=a["office"].id))
    db_session.commit()


def test_audit_outcomes_and_resolutions(db_session, two_orgs):
    a, _ = two_orgs
    org = a["org"].id
    _refused(db_session, DirectoryAuditRow(org_id=org, entity="office", outcome="maybe"))
    _refused(db_session, DirectoryAuditRow(org_id=org, entity="office", outcome="apply",
                                           resolution="accepted", resolved_at=NOW))
    _refused(db_session, DirectoryAuditRow(org_id=org, entity="office", outcome="exception",
                                           resolution="accepted"))
    _refused(db_session, DirectoryAuditRow(org_id=org, entity="specialty", outcome="apply"))
    db_session.add_all([
        DirectoryAuditRow(org_id=org, entity="office", outcome="exception",
                          resolution="accepted", resolved_at=NOW, resolved_by="owner"),
        DirectoryAuditRow(org_id=org, entity="contact_line", outcome="apply"),
        DirectoryAuditRow(org_id=org, entity="license", outcome="drop"),
        DirectoryAuditRow(org_id=org, entity="office_tag", outcome="apply"),
    ])
    db_session.commit()


