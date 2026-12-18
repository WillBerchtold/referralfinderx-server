"""A context office in `/directory/search` keeps the
`tags=` filter (needs the `_BLANKED_ATTRS` entry).

One place carries a service label for the searched specialty, so its offices
come back as context offices (specialty blanked). Two of them do not state the
specialty; only one holds the procedure Tag. With `tags=procedure:<X>` the
tagged office may be listed as a context office and the untagged one may not.
Fictional fixture data only.
"""
from __future__ import annotations

import pytest

from app.models import (
    DirectoryGroup,
    Facility,
    FacilityTag,
    Office,
    OfficeTag,
    Organization,
    Role,
    Tag,
    Town,
    User,
)

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

SPECIALTY = "Cardiology"
PICK = "procedure:Holter Monitoring"


@pytest.fixture()
def ctx(db_session):
    org = Organization(name="Ctx Tags Clinic", slug="ctx-tags-clinic")
    turn_on_specialty_links(org)
    db_session.add(org)
    db_session.flush()
    email = "ctxstaff@ctxtags.example.org"
    db_session.add(User(org_id=org.id, username="ctxstaff", email=email,
                        auth_email=email, role=Role.staff))
    town = Town(org_id=org.id, name="Ctx Town", state="WI")
    group = DirectoryGroup(org_id=org.id, name="Ctx Health System", kind="health_system")
    db_session.add_all([town, group])
    db_session.flush()
    place = Facility(org_id=org.id, group_id=group.id, name="Ctx Medical Building",
                     kind="site", address_line="1 Test Way", town_id=town.id, state="WI")
    db_session.add(place)
    db_session.flush()

    def office(name, specialty):
        return Office(org_id=org.id, provider_name=name, specialty=specialty,
                      location="Ctx Town", group_id=group.id,
                      facility_id=place.id, town_id=town.id)

    # Dermatology, not Radiology: Radiology is a reserved category, hidden at
    # read time; these are ordinary context offices of another
    # specialty.
    tagged = office("Ctx Tagged Imaging Office", "Dermatology")
    untagged = office("Ctx Untagged Imaging Office", "Dermatology")
    db_session.add_all([tagged, untagged])
    db_session.flush()

    service = Tag(org_id=org.id, tag_type="service", name=SPECIALTY)
    holter = Tag(org_id=org.id, tag_type="procedure", name="Holter Monitoring")
    db_session.add_all([service, holter])
    db_session.flush()
    db_session.add(FacilityTag(org_id=org.id, facility_id=place.id, tag_id=service.id,
                               source_url="https://ctx.example/place"))
    db_session.add(OfficeTag(org_id=org.id, office_id=tagged.id, tag_id=holter.id))
    db_session.commit()
    return {"staff": email}


def _nodes(entries):
    out = []
    for e in entries:
        for p in e.get("places", []):
            out.extend(p["offices"])
        out.extend(e.get("offices", []))
        if e.get("office"):
            out.append(e["office"])
    return out


def _context_names(client, email, **extra):
    resp = client.get("/directory/search", params={"specialty": SPECIALTY, **extra},
                      headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    return {o["name"] for o in _nodes(resp.json()) if o["context"]}


def test_context_offices_exist_without_tags(client, ctx):
    """Control: with no tags= both offices show as context offices."""
    names = _context_names(client, ctx["staff"])
    assert {"Ctx Tagged Imaging Office", "Ctx Untagged Imaging Office"} <= names


def test_context_office_keeps_the_tags_filter(client, ctx):
    names = _context_names(client, ctx["staff"], tags=PICK)
    assert "Ctx Tagged Imaging Office" in names
    assert "Ctx Untagged Imaging Office" not in names
