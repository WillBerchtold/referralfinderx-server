"""Unit tests of the four inherited-tag readers against the fixture."""
from __future__ import annotations

from app import directory_tags

from . import directory_fixture


def test_office_tags_for_shows_own_office_and_person_facts(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    labelled_id = data["offices_a"]["office_label_allergy"].id
    person_id = data["offices_a"]["person_label_allergy"].id

    result = directory_tags.office_tags_for(db_session, org_id, [labelled_id, person_id])

    labelled_tags = {t.tag.name: t for t in result[labelled_id]}
    assert "Allergy" in labelled_tags
    origins = {o.level: o for o in labelled_tags["Allergy"].origins}
    assert "office" in origins
    assert origins["office"].source_url == "https://fixture.example/ent-allergy"

    person_tags = {t.tag.name: t for t in result[person_id]}
    assert "Allergy" in person_tags
    p_origins = {o.level: o for o in person_tags["Allergy"].origins}
    assert "person" in p_origins
    assert p_origins["person"].people == 1
    assert "Ana Lee, MD" in p_origins["person"].names
    # Person-level source_url is never "own level" for an office reader.
    assert p_origins["person"].source_url == ""


def test_office_tags_for_shows_closed_offices_own_tags(db_session):
    """A closed office still shows its own tags."""
    from app.models import Office
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    office = data["offices_a"]["office_label_allergy"]
    office.is_closed = True
    db_session.commit()

    result = directory_tags.office_tags_for(db_session, org_id, [office.id])
    assert any(t.tag.name == "Allergy" for t in result[office.id])


def test_place_tags_for_includes_own_and_descendant_facts(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    hospital_id = data["facilities_a"]["hospital"].id

    result = directory_tags.place_tags_for(db_session, org_id, [hospital_id])
    allergy = next(t for t in result[hospital_id] if t.tag.name == "Allergy")
    origins = {o.level: o for o in allergy.origins}
    assert "place" in origins
    assert origins["place"].source_url == "https://fixture.example/hospital"


def test_place_tags_for_closed_office_lends_nothing_upward(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    building_id = data["facilities_a"]["building"].id
    # Two offices at this place carry Allergy (one by office label, one by
    # person label); close both so the fact is actually gone, not just one
    # of its two carriers.
    office = data["offices_a"]["office_label_allergy"]
    other = data["offices_a"]["person_label_allergy"]

    before = directory_tags.place_tags_for(db_session, org_id, [building_id])
    before_names = {t.tag.name for t in before[building_id]}
    assert "Allergy" in before_names

    office.is_closed = True
    other.is_closed = True
    db_session.commit()

    after = directory_tags.place_tags_for(db_session, org_id, [building_id])
    after_names = {t.tag.name for t in after[building_id]}
    assert "Allergy" not in after_names


def test_practice_tags_for_never_reads_facility_tags(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    rehab_id = data["practices_a"]["rehab"].id
    ent_id = data["practices_a"]["ent"].id

    result = directory_tags.practice_tags_for(db_session, org_id, [rehab_id, ent_id])
    rehab_tags = {t.tag.name: t for t in result[rehab_id]}
    assert "Physical Therapy" in rehab_tags
    origins = {o.level: o for o in rehab_tags["Physical Therapy"].origins}
    assert "practice" in origins
    assert origins["practice"].source_url == "https://fixture.example/rehab"

    # The ENT practice's Allergy comes only from its offices (person/office
    # level), never from a facility_tags row it does not own.
    ent_tags = {t.tag.name: t for t in result[ent_id]}
    assert "Allergy" in ent_tags
    ent_origins = {o.level for o in ent_tags["Allergy"].origins}
    assert "place" not in ent_origins


def test_group_tags_for_aggregates_every_layer(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    group_id = data["group_a"].id

    result = directory_tags.group_tags_for(db_session, org_id, [group_id])
    tags_by_name = {t.tag.name: t for t in result[group_id]}
    allergy = tags_by_name["Allergy"]
    levels = {o.level for o in allergy.origins}
    # place (the hospital campus's facility_tags), office and person (the
    # ENT offices below), all folded into the group's aggregate.
    assert {"place", "office", "person"} <= levels
    # Only the group's own facts carry a source_url at the group level.
    place_origin = next(o for o in allergy.origins if o.level == "place")
    assert place_origin.source_url == ""

    pt = tags_by_name["Physical Therapy"]
    pt_levels = {o.level for o in pt.origins}
    assert "practice" in pt_levels


def test_inactive_tags_are_hidden(db_session):
    data = directory_fixture.build(db_session)
    org_id = data["org_a"].id
    office_id = data["offices_a"]["office_label_allergy"].id
    data["tags_a"]["allergy_service"].is_active = False
    db_session.commit()

    result = directory_tags.office_tags_for(db_session, org_id, [office_id])
    assert result[office_id] == []
