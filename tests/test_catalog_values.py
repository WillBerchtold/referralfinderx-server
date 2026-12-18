"""Adding specialties and subspecialties to the catalog without an office.

The vocabulary used to be implicit: a value existed because some office row
carried it, so the only way to introduce one was to submit an office using it
and hope the spelling stuck. A steward can now agree the spelling first, and
staff pick from the list rather than typing a near-miss.
"""
from app.models import Office, Specialty, Subspecialty

from .conftest import auth_headers

STEWARD = "steward@example.org"
STAFF = "staff@example.org"
LITE = "lite@example.org"


def values(client, kind, who=STAFF):
    return {v["value"]: v["count"] for v in
            client.get(f"/{kind}", headers=auth_headers(who)).json()}


# --- creating ---------------------------------------------------------------

def test_steward_can_add_a_specialty_no_office_uses(client, seeded, db_session):
    r = client.post("/specialties", json={"value": "Sleep Medicine"},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 201
    # The body carries the catalog row's id.
    row = db_session.query(Specialty).filter_by(name="Sleep Medicine").one()
    assert r.json() == {"value": "Sleep Medicine", "count": 0, "id": row.id, "office_id": None}


def test_a_catalog_only_value_appears_in_the_list_with_a_zero_count(client, seeded):
    client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(STEWARD))
    listed = values(client, "specialties")
    assert listed["Sleep Medicine"] == 0
    # And the values offices actually use are still counted.
    assert listed["Cardiology"] == 2


def test_staff_can_select_it_when_creating_an_office(client, seeded):
    """The point of the feature: it has to reach the entry form.

    The wizard's specialty picker is fed by this endpoint, so a value being
    listed here is what makes it selectable.
    """
    client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(STEWARD))
    assert "Sleep Medicine" in values(client, "specialties", who=STAFF)


def test_staff_and_lite_cannot_add_to_the_catalog(client, seeded):
    for who in (STAFF, LITE):
        r = client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(who))
        assert r.status_code == 403


def test_subspecialty_can_be_scoped_to_a_parent_specialty(client, seeded, db_session):
    parent = Specialty(org_id=seeded["org"].id, name="Cardiology")
    db_session.add(parent)
    db_session.commit()

    r = client.post("/subspecialties", json={"value": "Electrophysiology",
                                             "specialty_id": parent.id},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 201
    row = db_session.query(Subspecialty).filter_by(name="Electrophysiology").one()
    assert row.specialty_id == parent.id


def test_an_unscoped_subspecialty_is_allowed(client, seeded, db_session):
    """Genuinely cross-cutting values have no single parent, and recording one
    would be inventing a fact."""
    r = client.post("/subspecialties", json={"value": "Massage Therapy"},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 201
    assert db_session.query(Subspecialty).filter_by(name="Massage Therapy").one().specialty_id is None


# --- guards -----------------------------------------------------------------

def test_a_blank_name_is_refused(client, seeded):
    assert client.post("/specialties", json={"value": "   "},
                       headers=auth_headers(STEWARD)).status_code == 400


def test_a_duplicate_is_not_added_twice_regardless_of_case(client, seeded, db_session):
    """A duplicate answers with the existing value (its stored spelling and id)
    instead of a 409; nothing is added. 201 + `X-Add-Result: existing`."""
    first = client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(STEWARD))
    r = client.post("/specialties", json={"value": "sleep medicine"}, headers=auth_headers(STEWARD))
    assert r.status_code == 201 and r.headers["X-Add-Result"] == "existing"
    assert r.json() == {"value": "Sleep Medicine", "count": 0, "id": first.json()["id"], "office_id": None}
    assert db_session.query(Specialty).filter(Specialty.org_id == seeded["org"].id).count() == 1


def test_a_value_already_used_by_an_office_is_not_added(client, seeded, db_session):
    """Otherwise the picker offers Cardiology twice under two spellings, which
    is the near-duplicate this catalog exists to prevent. A duplicate answers
    with the office's spelling and no catalog row (id null): 201 +
    `X-Add-Result: existing`."""
    r = client.post("/specialties", json={"value": "cardiology"}, headers=auth_headers(STEWARD))
    assert r.status_code == 201 and r.headers["X-Add-Result"] == "existing"
    # An office-only duplicate names the first office carrying it.
    assert r.json() == {"value": "Cardiology", "count": 2, "id": None,
                        "office_id": seeded["offices"]["cardio_pdvc"].id}
    assert db_session.query(Specialty).filter(Specialty.org_id == seeded["org"].id).count() == 0


def test_a_subspecialty_may_not_contain_a_comma(client, seeded):
    """Subspecialties are stored comma-joined on the office, so a comma inside
    one value would split it into two on the next read."""
    r = client.post("/subspecialties", json={"value": "Sleep, Adult"},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 400


def test_an_unknown_parent_specialty_is_refused(client, seeded):
    r = client.post("/subspecialties", json={"value": "Electrophysiology", "specialty_id": 99999},
                    headers=auth_headers(STEWARD))
    assert r.status_code == 404


# --- the catalog stays in step ---------------------------------------------

def test_renaming_moves_the_catalog_entry_too(client, seeded, db_session):
    client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(STEWARD))
    client.patch("/specialties/rename",
                 json={"old_value": "Sleep Medicine", "new_value": "Pulmonology"},
                 headers=auth_headers(STEWARD))
    listed = values(client, "specialties")
    assert "Pulmonology" in listed
    assert "Sleep Medicine" not in listed, "the old spelling must not linger in the picker"


def test_deleting_removes_the_catalog_entry(client, seeded):
    client.post("/specialties", json={"value": "Sleep Medicine"}, headers=auth_headers(STEWARD))
    client.delete("/specialties/Sleep%20Medicine", headers=auth_headers(STEWARD))
    assert "Sleep Medicine" not in values(client, "specialties")


def test_merging_removes_the_sources_from_the_catalog(client, seeded):
    # Catalog names and a fresh merge target are standard names (a joint such
    # as "Pulm/Sleep" is not one catalog row).
    for name in ("Sleep Medicine", "Allergy"):
        client.post("/specialties", json={"value": name}, headers=auth_headers(STEWARD))
    client.post("/specialties/merge",
                json={"source_values": ["Sleep Medicine", "Allergy"], "target_value": "Pulmonology"},
                headers=auth_headers(STEWARD))
    listed = values(client, "specialties")
    assert "Sleep Medicine" not in listed and "Allergy" not in listed


def test_a_value_used_by_offices_is_not_duplicated_by_a_catalog_row(client, seeded, db_session):
    """The catalog is not guaranteed to be a superset of what offices use, so
    the listing merges the two -- and must not show the value twice."""
    db_session.add(Specialty(org_id=seeded["org"].id, name="Cardiology"))
    db_session.commit()
    listed = client.get("/specialties", headers=auth_headers(STAFF)).json()
    cardio = [v for v in listed if v["value"].lower() == "cardiology"]
    assert len(cardio) == 1
    assert cardio[0]["count"] == 2, "the office count wins over the catalog's zero"
