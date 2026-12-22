"""The specialty write guard: catalog routes take vocabulary names only, short forms
rank first, the specialty part of the pre-list undo refusal, and the
hidden-plan office write. Fictional fixture names only."""
import pytest

from app import vocabulary
from app.models import (
    ChangeRequest,
    InsurancePlan,
    Office,
    OfficeInsuranceStatus,
    Snapshot,
    Specialty,
    Subspecialty,
    Tag,
)
from app.snapshots import PRE_LIST_UNDO, create_snapshot

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")
STAFF = auth_headers("staff@example.org")
OWNER = auth_headers("owner@example.org")

# Not on the standard list, never held by a seeded office.
UNKNOWN = "Zq Synthetic Line"
UNKNOWN_SUB = "Zq Synthetic Focus"
ASK = "That name is not on the list. Pick one from the list, or ask for it to be added."
SAME = "Choose a different name to replace it with."
UNKNOWN_DETAIL = {"code": "unknown_specialty"}


def _counts(db):
    db.expire_all()
    return db.query(Specialty).count(), db.query(Subspecialty).count()


def _snapshots(db):
    db.expire_all()
    return db.query(Snapshot).count()


# ── Catalog routes take vocabulary names only ────────────────────────────

def test_post_specialty_unknown_name_is_409_and_adds_no_row(client, db_session):
    before = _counts(db_session)
    resp = client.post("/specialties", json={"value": UNKNOWN}, headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert UNKNOWN not in resp.text
    assert _counts(db_session) == before


def test_post_specialty_vocabulary_name_creates_a_keyed_row(client, db_session):
    resp = client.post("/specialties", json={"value": "gastroenterology"}, headers=STEWARD)
    assert resp.status_code == 201
    assert resp.headers["X-Add-Result"] == "created"
    row = db_session.get(Specialty, resp.json()["id"])
    assert row.vocab_key == "specialty:gastroenterology"
    assert row.name == "Gastroenterology"


def test_post_specialty_name_offices_hold_answers_existing_as_today(client):
    resp = client.post("/specialties", json={"value": "Cardiology"}, headers=STEWARD)
    assert resp.status_code == 201
    assert resp.headers["X-Add-Result"] == "existing"


def test_post_specialty_legacy_name_held_by_an_office_answers_existing(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].specialty = UNKNOWN
    db_session.commit()
    resp = client.post("/specialties", json={"value": UNKNOWN}, headers=STEWARD)
    assert resp.status_code == 201
    assert resp.headers["X-Add-Result"] == "existing"


def test_post_subspecialty_unknown_is_409_vocabulary_name_is_created(client, db_session):
    before = _counts(db_session)
    resp = client.post("/subspecialties", json={"value": UNKNOWN_SUB}, headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert _counts(db_session) == before

    resp = client.post("/subspecialties", json={"value": "breast surgery"}, headers=STEWARD)
    assert resp.status_code == 201
    row = db_session.get(Subspecialty, resp.json()["id"])
    assert row.name == "Breast Surgery"
    assert row.vocab_key == "subspecialty:breast-surgery"


def test_delete_specialty_unknown_survivor_is_409_and_changes_nothing(client, db_session, seeded):
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.delete("/specialties/Cardiology", params={"replacement": UNKNOWN}, headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Cardiology"


def test_delete_specialty_vocabulary_survivor_still_works(client):
    resp = client.delete("/specialties/Cardiology", params={"replacement": "Gastroenterology"}, headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2


def test_merge_specialty_unknown_target_is_409_and_changes_nothing(client, db_session):
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.post("/specialties/merge", json={"source_values": ["Cardiology"], "target_value": UNKNOWN},
                       headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps


def test_merge_specialty_vocabulary_target_still_works(client):
    resp = client.post("/specialties/merge",
                       json={"source_values": ["Cardiology"], "target_value": "Gastroenterology"},
                       headers=STEWARD)
    assert resp.status_code == 200


def test_subspecialty_delete_and_merge_refuse_a_new_unknown_target(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.delete("/subspecialties/Breast Surgery", params={"replacement": UNKNOWN_SUB}, headers=STEWARD)
    assert resp.status_code == 409
    resp = client.post("/subspecialties/merge",
                       json={"source_values": ["Breast Surgery"], "target_value": UNKNOWN_SUB}, headers=STEWARD)
    assert resp.status_code == 409
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Breast Surgery"


@pytest.mark.parametrize("replacement", ["Cardiology", "cardiology", " Cardiology "])
def test_delete_specialty_onto_itself_is_409_and_writes_no_undo_point(
        client, db_session, seeded, replacement):
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.delete("/specialties/Cardiology", params={"replacement": replacement}, headers=STEWARD)
    unknown = client.delete("/specialties/Cardiology", params={"replacement": UNKNOWN}, headers=STEWARD)
    assert resp.status_code == unknown.status_code == 409
    assert resp.json() == {"detail": SAME}
    assert unknown.json() == {"detail": ASK}
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Cardiology"


@pytest.mark.parametrize("replacement", ["Breast Surgery", "breast surgery"])
def test_delete_subspecialty_onto_itself_is_409_and_writes_no_undo_point(
        client, db_session, seeded, replacement):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.delete("/subspecialties/Breast Surgery", params={"replacement": replacement}, headers=STEWARD)
    unknown = client.delete("/subspecialties/Breast Surgery", params={"replacement": UNKNOWN_SUB}, headers=STEWARD)
    assert resp.status_code == unknown.status_code == 409
    assert resp.json() == {"detail": SAME}
    assert unknown.json() == {"detail": ASK}
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Breast Surgery"


def test_delete_subspecialty_onto_another_held_name_still_works(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    snaps = _snapshots(db_session)
    resp = client.delete("/subspecialties/Breast Surgery", params={"replacement": "Surgical Oncology"},
                         headers=STEWARD)
    assert resp.status_code == 200
    assert _snapshots(db_session) == snaps + 1


# ── Alias self-merge: a replacement that is the same
# specialty or subspecialty through the standard list is no survivor either ──

def _stamps(db, office_ids):
    db.expire_all()
    return {oid: (db.get(Office, oid).touched_fields, db.get(Office, oid).touched_at) for oid in office_ids}


def _cardiology_offices(seeded):
    return [seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id]


def _held_specialty(db, seeded, name, key):
    row = Specialty(org_id=seeded["org"].id, name=name, vocab_key=key)
    db.add(row)
    db.commit()
    return row.id


SAME_CARDIOLOGY = ["Cardiology", "cardiology", " Cardiology ", "cardio", " CARDIO ", "Cardiovascular Disease"]


def _assert_refused_as_itself(client, path, replacement, db, before, snaps, stamps):
    resp = client.delete(path, params={"replacement": replacement}, headers=STEWARD)
    unknown = client.delete(path, params={"replacement": UNKNOWN if "/specialties/" in path else UNKNOWN_SUB},
                            headers=STEWARD)
    assert resp.status_code == unknown.status_code == 409
    assert resp.json() == {"detail": SAME}
    assert unknown.json() == {"detail": ASK}
    assert _counts(db) == before
    assert _snapshots(db) == snaps
    assert _stamps(db, list(stamps)) == stamps


@pytest.mark.parametrize("replacement", SAME_CARDIOLOGY)
def test_delete_specialty_onto_its_text_only_alias_is_409_and_touches_nothing(
        client, db_session, seeded, replacement):
    """Offices carry the text, no catalog row: an alias would mint the row and rewrite the text to the alias."""
    offices = _cardiology_offices(seeded)
    before, snaps, stamps = _counts(db_session), _snapshots(db_session), _stamps(db_session, offices)
    _assert_refused_as_itself(client, "/specialties/Cardiology", replacement, db_session, before, snaps, stamps)
    assert [db_session.get(Office, oid).specialty for oid in offices] == ["Cardiology", "Cardiology"]


@pytest.mark.parametrize("key", ["specialty:cardiology", None])
@pytest.mark.parametrize("replacement", SAME_CARDIOLOGY)
def test_delete_specialty_onto_its_own_row_through_an_alias_is_409_and_keeps_the_key(
        client, db_session, seeded, replacement, key):
    row_id = _held_specialty(db_session, seeded, "Cardiology", key)
    offices = _cardiology_offices(seeded)
    before, snaps, stamps = _counts(db_session), _snapshots(db_session), _stamps(db_session, offices)
    _assert_refused_as_itself(client, "/specialties/Cardiology", replacement, db_session, before, snaps, stamps)
    row = db_session.get(Specialty, row_id)
    assert (row.name, row.vocab_key) == ("Cardiology", key)
    assert [db_session.get(Office, oid).specialty for oid in offices] == ["Cardiology", "Cardiology"]


def test_delete_specialty_keyed_under_the_aliases_entry_is_refused_too(client, db_session, seeded):
    """A row carrying Cardiology's key under another spelling is the same specialty: the delete would drop the key."""
    seeded["offices"]["cardio_pdvc"].specialty = "Heart Center"
    db_session.commit()
    row_id = _held_specialty(db_session, seeded, "Heart Center", "specialty:cardiology")
    before, snaps = _counts(db_session), _snapshots(db_session)
    stamps = _stamps(db_session, [seeded["offices"]["cardio_pdvc"].id])
    _assert_refused_as_itself(client, "/specialties/Heart Center", "cardio", db_session, before, snaps, stamps)
    assert db_session.get(Specialty, row_id).vocab_key == "specialty:cardiology"


def test_delete_specialty_variant_row_onto_the_standard_name_still_merges(client, db_session, seeded):
    """A variant maps to the master name. A keyless "Cardio" row is another row, so it merges."""
    seeded["offices"]["cardio_pdvc"].specialty = "Cardio"
    db_session.commit()
    _held_specialty(db_session, seeded, "Cardio", None)
    kept = _held_specialty(db_session, seeded, "Cardiology", "specialty:cardiology")
    resp = client.delete("/specialties/Cardio", params={"replacement": "Cardiology"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    names = [(r.id, r.name, r.vocab_key) for r in db_session.query(Specialty).filter_by(org_id=seeded["org"].id)]
    assert names == [(kept, "Cardiology", "specialty:cardiology")]


def test_delete_specialty_alias_held_under_another_keyed_row_merges_into_it(client, db_session, seeded):
    """Same rule as subspecialties: an alias resolves to the row keyed to its entry. A keyless "Cardiology" with
    "Heart Center" holding the key is another row, so "cardio" merges into "Heart Center" (nothing is minted)."""
    _held_specialty(db_session, seeded, "Cardiology", None)
    keyed = _held_specialty(db_session, seeded, "Heart Center", "specialty:cardiology")
    resp = client.delete("/specialties/Cardiology", params={"replacement": "cardio"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    rows = [(r.id, r.name, r.vocab_key) for r in db_session.query(Specialty).filter_by(org_id=seeded["org"].id)]
    assert rows == [(keyed, "Heart Center", "specialty:cardiology")]
    # The offices carry the survivor's stored name, never the alias.
    assert [db_session.get(Office, oid).specialty for oid in _cardiology_offices(seeded)] == ["Heart Center"] * 2


def _held_subspecialties(client, db_session, seeded, *names):
    for name in names:
        assert client.post("/subspecialties", json={"value": name}, headers=STEWARD).status_code == 201
    db_session.expire_all()
    return {r.name: r.id for r in db_session.query(Subspecialty).filter_by(org_id=seeded["org"].id)}


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("replacement", ["Pulmonology", "pulmonology", "Pulm", " pulm "])
def test_delete_subspecialty_onto_its_own_alias_is_409_and_touches_nothing(
        client, db_session, seeded, replacement, held):
    ids = _held_subspecialties(client, db_session, seeded, "Pulmonology") if held else {}
    office = seeded["offices"]["cardio_pdvc"]
    office.subspecialty = "Pulmonology"
    db_session.commit()
    before, snaps, stamps = _counts(db_session), _snapshots(db_session), _stamps(db_session, [office.id])
    _assert_refused_as_itself(client, "/subspecialties/Pulmonology", replacement, db_session, before, snaps, stamps)
    assert db_session.get(Office, office.id).subspecialty == "Pulmonology"
    if held:
        assert db_session.get(Subspecialty, ids["Pulmonology"]).vocab_key == "subspecialty:pulmonology"


def test_delete_subspecialty_alias_held_under_another_keyed_row_merges_into_it(client, db_session, seeded):
    """The keyless "Pulmonology" row with "Pulm Clinic" holding the key: "pulm" names the keyed row, another row."""
    ids = _held_subspecialties(client, db_session, seeded, "Pulmonology")
    db_session.get(Subspecialty, ids["Pulmonology"]).vocab_key = None
    db_session.add(Subspecialty(org_id=seeded["org"].id, name="Pulm Clinic", vocab_key="subspecialty:pulmonology"))
    seeded["offices"]["cardio_pdvc"].subspecialty = "Pulmonology"
    db_session.commit()
    resp = client.delete("/subspecialties/Pulmonology", params={"replacement": "pulm"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    rows = [(r.name, r.vocab_key) for r in db_session.query(Subspecialty).filter_by(org_id=seeded["org"].id)]
    assert rows == [("Pulm Clinic", "subspecialty:pulmonology")]
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Pulm Clinic"


@pytest.mark.parametrize("replacement", ["Pulmonology", "pulm", " PULM "])
def test_delete_subspecialty_onto_an_alias_of_another_held_one_maps_to_it(
        client, db_session, seeded, replacement):
    """An alias resolves to the held subspecialty as its standard name does: its row survives and takes the links,
    and the offices carry its stored spelling, never the alias."""
    ids = _held_subspecialties(client, db_session, seeded, "Breast Surgery", "Pulmonology")
    office = seeded["offices"]["cardio_pdvc"]
    office.subspecialty = "Breast Surgery, Sleep Medicine"
    tag = Tag(org_id=seeded["org"].id, tag_type="subspecialty", name="Breast Surgery",
              subspecialty_id=ids["Breast Surgery"])
    db_session.add(tag)
    db_session.commit()
    tag_id = tag.id
    resp = client.delete("/subspecialties/Breast Surgery", params={"replacement": replacement}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 1
    db_session.expire_all()
    rows = {r.name: (r.id, r.vocab_key) for r in db_session.query(Subspecialty).filter_by(org_id=seeded["org"].id)}
    assert rows == {"Pulmonology": (ids["Pulmonology"], "subspecialty:pulmonology")}
    assert db_session.get(Tag, tag_id).subspecialty_id == ids["Pulmonology"]
    assert db_session.get(Office, office.id).subspecialty == "Pulmonology, Sleep Medicine"
    assert db_session.get(Snapshot, resp.json()["change_id"]).description == "'Breast Surgery' -> 'Pulmonology'"


def test_rename_specialty_to_an_unknown_name_is_409_and_changes_nothing(client, db_session, seeded):
    """The guard closes minting by rename."""
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": UNKNOWN},
                        headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert UNKNOWN not in resp.text
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Cardiology"


def test_rename_specialty_to_a_standard_or_held_name_still_works(client, db_session, seeded):
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Gastroenterology"},
                        headers=STEWARD)
    assert resp.status_code == 200
    # A legacy name the clinic already holds: a case-only rename is not a new name.
    seeded["offices"]["cardio_pdvc"].specialty = UNKNOWN
    db_session.commit()
    resp = client.patch("/specialties/rename", json={"old_value": UNKNOWN, "new_value": UNKNOWN.upper()},
                        headers=STEWARD)
    assert resp.status_code == 200


def test_rename_specialty_onto_off_list_office_text_is_409(client, db_session, seeded):
    """A rename onto a name only office text holds would spread an off-list
    name (a merge target takes vocabulary names only)."""
    seeded["offices"]["cardio_pdvc"].specialty = UNKNOWN.lower()
    db_session.commit()
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": UNKNOWN},
                        headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK


DIFFERENT = "That name is already on your list as a different specialty."


def _keyed(db, model, name, key):
    db.add(model(org_id=db.query(Office).first().org_id, name=name, vocab_key=key))
    db.commit()


def test_rename_onto_a_variant_stores_the_standard_spelling(client, db_session, seeded):
    """The guard finds the entry, the write stores entry.canonical, never the variant."""
    office = seeded["offices"]["cardio_pdvc"]
    office.specialty = "Heart Doctors Zq"   # a legacy keyless name
    db_session.commit()
    resp = client.patch("/specialties/rename", json={"old_value": "Heart Doctors Zq", "new_value": "cardio"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, office.id).specialty == "Cardiology"
    names = {r.name for r in db_session.query(Specialty).all()}
    assert "cardio" not in names and "Cardio" not in names


def test_rename_of_a_keyed_row_onto_another_specialty_on_the_list_is_409(client, db_session, seeded):
    """The keyed Dermatology row renamed to a variant of a specialty already on the list."""
    _keyed(db_session, Specialty, "Dermatology", "specialty:dermatology")
    office = seeded["offices"]["cardio_cranston"]
    office.specialty = "Dermatology"
    db_session.commit()
    if not db_session.query(Specialty).filter(Specialty.name == "Cardiology").first():
        _keyed(db_session, Specialty, "Cardiology", "specialty:cardiology")
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.patch("/specialties/rename", json={"old_value": "Dermatology", "new_value": "Cardio"},
                        headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == DIFFERENT
    assert _counts(db_session) == before and _snapshots(db_session) == snaps
    assert db_session.get(Office, office.id).specialty == "Dermatology"


def test_rename_of_a_keyed_row_to_a_standard_name_off_the_list_takes_its_key(client, db_session, seeded):
    """A rename to a standard name the clinic does not hold yet keeps the row's key in step with its name."""
    _keyed(db_session, Specialty, "Dermatology", "specialty:dermatology")
    seeded["offices"]["cardio_cranston"].specialty = "Dermatology"
    db_session.commit()
    resp = client.patch("/specialties/rename", json={"old_value": "Dermatology", "new_value": "nephrology"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    row = db_session.query(Specialty).filter(Specialty.vocab_key == "specialty:nephrology").one()
    assert row.name == "Nephrology"
    assert db_session.query(Specialty).filter(Specialty.vocab_key == "specialty:dermatology").count() == 0


def test_rename_subspecialty_onto_a_variant_stores_the_standard_spelling(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Zq Legacy Focus"
    db_session.commit()
    resp = client.patch("/subspecialties/rename",
                        json={"old_value": "Zq Legacy Focus", "new_value": "breast surgery"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Breast Surgery"


def test_rename_of_a_keyed_subspecialty_onto_another_on_the_list_is_409(client, db_session, seeded):
    _keyed(db_session, Subspecialty, "Breast Surgery", "subspecialty:breast-surgery")
    _keyed(db_session, Subspecialty, "Sleep Medicine", vocabulary.lookup_token("sleep medicine")[0].key)
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    resp = client.patch("/subspecialties/rename",
                        json={"old_value": "Breast Surgery", "new_value": "sleep medicine"}, headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "That name is already on your list as a different subspecialty."


def test_rename_subspecialty_to_an_unknown_name_is_409_and_changes_nothing(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    before, snaps = _counts(db_session), _snapshots(db_session)
    resp = client.patch("/subspecialties/rename", json={"old_value": "Breast Surgery", "new_value": UNKNOWN_SUB},
                        headers=STEWARD)
    assert resp.status_code == 409
    assert resp.json()["detail"] == ASK
    assert UNKNOWN_SUB not in resp.text
    assert _counts(db_session) == before
    assert _snapshots(db_session) == snaps
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Breast Surgery"


def test_rename_subspecialty_to_a_standard_name_still_works(client, db_session, seeded):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Breast Surgery"
    db_session.commit()
    resp = client.patch("/subspecialties/rename",
                        json={"old_value": "Breast Surgery", "new_value": "Sleep Medicine"}, headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["affected"] == 1


# ── Office save, change-request submit, bulk edit ────────────────────────

def test_office_update_refuses_a_new_unknown_name_without_echo(client, db_session, seeded):
    oid = seeded["offices"]["cardio_pdvc"].id
    before = _counts(db_session)
    resp = client.patch(f"/offices/{oid}", json={"specialty": UNKNOWN}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}
    assert UNKNOWN not in resp.text
    resp = client.patch(f"/offices/{oid}", json={"specialties": ["Cardiology", UNKNOWN]}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialties"}
    assert _counts(db_session) == before
    assert db_session.get(Office, oid).specialty == "Cardiology"


def test_office_update_name_the_office_already_holds_passes_unchanged(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    office.specialty = UNKNOWN
    db_session.commit()
    resp = client.patch(f"/offices/{office.id}", json={"specialty": UNKNOWN, "notes": "x"}, headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["specialty"] == UNKNOWN


def test_office_update_vocabulary_name_passes(client, seeded):
    oid = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(f"/offices/{oid}", json={"specialty": "Gastroenterology"}, headers=STEWARD)
    assert resp.status_code == 200


def test_office_create_refuses_an_unknown_name(client, db_session):
    n = db_session.query(Office).count()
    resp = client.post("/offices", json={"provider_name": "Fixture Office", "specialty": UNKNOWN,
                                         "location": "Waukesha"}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}
    db_session.expire_all()
    assert db_session.query(Office).count() == n


def test_change_request_update_refuses_new_unknown_and_passes_held(client, db_session, seeded):
    o1 = seeded["offices"]["cardio_pdvc"]
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o1.id, "payload": {"specialty": UNKNOWN}}, headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}
    assert UNKNOWN not in resp.text

    o1.specialty = UNKNOWN
    db_session.commit()
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o1.id, "payload": {"specialty": UNKNOWN}}, headers=STAFF)
    assert resp.status_code == 201


def test_change_request_add_office_refuses_unknown(client):
    resp = client.post("/change-requests", json={
        "change_type": "add_office",
        "payload": {"provider_name": "Fixture Office", "specialty": UNKNOWN, "location": "Waukesha"}},
        headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}


def test_bulk_edit_refuses_unless_every_office_holds_the_name(client, db_session, seeded):
    o1, o2 = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    o1.specialty = UNKNOWN
    db_session.commit()
    body = {"change_type": "bulk_update", "office_ids": [o1.id, o2.id], "payload": {"specialty": UNKNOWN}}
    resp = client.post("/change-requests", json=body, headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}

    o2.specialty = UNKNOWN
    db_session.commit()
    assert client.post("/change-requests", json=body, headers=STAFF).status_code == 201

    ok = {"change_type": "bulk_update", "office_ids": [o1.id, o2.id], "payload": {"specialty": "Cardiology"}}
    assert client.post("/change-requests", json=ok, headers=STAFF).status_code == 201


def test_request_submitted_before_the_guard_approves_as_before(client, db_session, seeded):
    o1 = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                       change_type="update", office_id=o1.id, payload={"specialty": UNKNOWN},
                       changes_summary="", status="Pending")
    db_session.add(cr)
    db_session.commit()
    before = _counts(db_session)
    resp = client.post(f"/change-requests/{cr.id}/approve", json={}, headers=STEWARD)
    assert resp.status_code == 200
    assert db_session.get(Office, o1.id).specialty == UNKNOWN
    assert _counts(db_session) == before



def _pending(db, seeded, payload):
    cr = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                       change_type="update", office_id=seeded["offices"]["cardio_pdvc"].id, payload=payload,
                       changes_summary="", status="Pending")
    db.add(cr)
    db.commit()
    return cr


def test_approve_remap_onto_an_unknown_specialty_is_refused(client, db_session, seeded):
    """A steward's remap is a new name, held to the guard as submit is."""
    cr = _pending(db_session, seeded, {"specialty": "Gastroenterology"})
    resp = client.post(f"/change-requests/{cr.id}/approve", json={"remap": {"specialty": UNKNOWN}}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {**UNKNOWN_DETAIL, "field": "specialty"}
    assert UNKNOWN not in resp.text
    db_session.expire_all()
    assert db_session.get(ChangeRequest, cr.id).status == "Pending"
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Cardiology"


def test_approve_remap_onto_an_unknown_subspecialty_is_refused(client, db_session, seeded):
    cr = _pending(db_session, seeded, {"subspecialty": "Breast Surgery"})
    resp = client.post(f"/change-requests/{cr.id}/approve", json={"remap": {"subspecialty": UNKNOWN_SUB}},
                       headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "unknown_subspecialty"


def test_approve_remap_onto_a_standard_name_or_the_stored_value_passes(client, db_session, seeded):
    cr = _pending(db_session, seeded, {"specialty": "Gastroenterology"})
    resp = client.post(f"/change-requests/{cr.id}/approve", json={"remap": {"specialty": "Nephrology"}},
                       headers=STEWARD)
    assert resp.status_code == 200, resp.text
    # A remap equal to the stored payload value approves as before.
    old = _pending(db_session, seeded, {"specialty": UNKNOWN})
    resp = client.post(f"/change-requests/{old.id}/approve", json={"remap": {"specialty": UNKNOWN}},
                       headers=STEWARD)
    assert resp.status_code == 200, resp.text


# ── Short forms rank first ──────────────────────────────────────────────

@pytest.mark.parametrize("q, key", [
    ("ENT", "specialty:otolaryngology-ent"),
    ("ent", "specialty:otolaryngology-ent"),
    ("PT", "specialty:physical-therapy"),
    ("GI", "specialty:gastroenterology"),
    ("OBGYN", "specialty:obstetrics-and-gynecology"),
    ("OB/GYN", "specialty:obstetrics-and-gynecology"),
])
def test_short_form_ranks_first(q, key):
    vocabulary.reset_cache_for_tests()
    found = vocabulary.suggest("specialty", q, 8)
    assert found and found[0][0].key == key


def test_pt_then_its_joints():
    vocabulary.reset_cache_for_tests()
    keys = [e.key for e, _ in vocabulary.suggest("specialty", "PT", 8)]
    assert keys[0] == "specialty:physical-therapy"
    assert set(keys[1:3]) == {"joint:pt-ot", "joint:ot-pt"}


def test_suggest_route_ranks_ent_first(client):
    resp = client.get("/vocabulary/suggest", params={"kind": "specialty", "q": "ENT"}, headers=STAFF)
    assert resp.status_code == 200
    assert resp.json()["matches"][0]["key"] == "specialty:otolaryngology-ent"


# ── A specialty that is neither on the list nor present ─────────────────

def _undo_point_with_row(db_session, seeded, model, name, before_the_lists=True):
    org_id = seeded["org"].id
    row = model(org_id=org_id, name=name)
    db_session.add(row)
    db_session.flush()
    snap = create_snapshot(db_session, org_id, "fixture", "", seeded["users"]["owner"].id)
    if before_the_lists:
        # An undo point written before the mark existed carries no mark.
        snap.payload = {k: v for k, v in snap.payload.items() if k != "standard_lists"}
    db_session.commit()
    db_session.delete(row)
    db_session.commit()
    return snap


@pytest.mark.parametrize("model", [Specialty, Subspecialty])
def test_restore_refuses_a_gone_row_not_on_the_list(client, db_session, seeded, model):
    snap = _undo_point_with_row(db_session, seeded, model, UNKNOWN)
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 409
    assert resp.json()["detail"] == PRE_LIST_UNDO
    db_session.expire_all()
    assert db_session.query(model).filter(model.name == UNKNOWN).count() == 0


@pytest.mark.parametrize("model", [Specialty, Subspecialty])
def test_restore_of_an_undo_point_from_the_lists_era_puts_back_an_off_list_row(client, db_session, seeded, model):
    """A steward deletes or merges away an off-list name after the guard: its undo still applies."""
    snap = _undo_point_with_row(db_session, seeded, model, UNKNOWN, before_the_lists=False)
    assert snap.payload["standard_lists"] == 1
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.query(model).filter(model.name == UNKNOWN).count() == 1


def test_restore_puts_back_a_gone_row_on_the_list(client, db_session, seeded):
    snap = _undo_point_with_row(db_session, seeded, Specialty, "Gastroenterology")
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200
    db_session.expire_all()
    assert db_session.query(Specialty).filter(Specialty.name == "Gastroenterology").count() == 1


def test_restore_of_a_present_legacy_row_still_applies(client, db_session, seeded):
    org_id = seeded["org"].id
    row = Specialty(org_id=org_id, name=UNKNOWN)
    db_session.add(row)
    db_session.flush()
    snap = create_snapshot(db_session, org_id, "fixture", "", seeded["users"]["owner"].id)
    db_session.commit()
    resp = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert resp.status_code == 200


# ── a status for a hidden plan ────────────────────────────────────

def _hide(db_session, seeded, name="Ashcombe Health"):
    plan = db_session.get(InsurancePlan, seeded["plans"][name].id)
    plan.hidden = True
    db_session.commit()
    return plan


def test_office_update_refuses_a_hidden_plan_not_answered_for_the_office(client, db_session, seeded):
    plan = _hide(db_session, seeded)
    o2 = seeded["offices"]["cardio_cranston"]  # no row for the first insurer
    resp = client.patch(f"/offices/{o2.id}", json={"insurance": {"Ashcombe Health": "accepted"}}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {"code": "hidden_plan", "field": "insurance"}
    assert "Ashcombe Health" not in resp.text
    db_session.expire_all()
    assert db_session.query(OfficeInsuranceStatus).filter_by(office_id=o2.id, plan_id=plan.id).count() == 0


def test_office_update_keeps_today_for_a_hidden_plan_already_answered(client, db_session, seeded):
    plan = _hide(db_session, seeded)
    o1 = seeded["offices"]["cardio_pdvc"]  # the first insurer accepted
    resp = client.patch(f"/offices/{o1.id}", json={"insurance": {"Ashcombe Health": "declined"}}, headers=STEWARD)
    assert resp.status_code == 200
    db_session.expire_all()
    row = db_session.query(OfficeInsuranceStatus).filter_by(office_id=o1.id, plan_id=plan.id).one()
    assert row.status.value == "declined"


def test_office_create_refuses_a_hidden_plan(client, db_session, seeded):
    _hide(db_session, seeded)
    resp = client.post("/offices", json={"provider_name": "Fixture Office", "specialty": "Cardiology",
                                         "location": "Waukesha", "insurance": {"Ashcombe Health": "accepted"}},
                       headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {"code": "hidden_plan", "field": "insurance"}


def test_change_request_refuses_a_hidden_plan_not_answered(client, db_session, seeded):
    _hide(db_session, seeded)
    o1, o2 = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o2.id, "payload": {"Ashcombe Health": "accepted"}}, headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == {"code": "hidden_plan", "field": "insurance"}
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o1.id, "payload": {"Ashcombe Health": "declined"}}, headers=STAFF)
    assert resp.status_code == 201


# ── the approval path ───────────────────────────────────────
# An approval refuses a new hidden answer before anything is written.

def test_approval_refuses_a_new_answer_for_a_plan_hidden_since_filing(client, db_session, seeded):
    o2 = seeded["offices"]["cardio_cranston"]  # no row for the first insurer
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o2.id, "payload": {"Ashcombe Health": "accepted"}}, headers=STAFF)
    assert resp.status_code == 201
    plan = _hide(db_session, seeded)
    done = client.post(f"/change-requests/{resp.json()['id']}/approve", json={}, headers=STEWARD)
    assert done.status_code == 400
    assert done.json()["detail"] == {"code": "hidden_plan", "field": "insurance"}
    db_session.expire_all()
    assert db_session.query(OfficeInsuranceStatus).filter_by(office_id=o2.id, plan_id=plan.id).count() == 0
    assert db_session.get(ChangeRequest, resp.json()["id"]).status == "Pending"


def test_approval_keeps_today_for_a_hidden_plan_already_answered(client, db_session, seeded):
    o1 = seeded["offices"]["cardio_pdvc"]  # the first insurer accepted
    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": o1.id, "payload": {"Ashcombe Health": "declined"}}, headers=STAFF)
    _hide(db_session, seeded)
    done = client.post(f"/change-requests/{resp.json()['id']}/approve", json={}, headers=STEWARD)
    assert done.status_code == 200, done.text


# ── the guard covers subspecialties (any tag kind) ─────────────────

SUB_DETAIL = {"code": "unknown_subspecialty", "field": "subspecialty"}


def test_office_update_refuses_a_new_unknown_subspecialty_without_echo(client, db_session, seeded):
    oid = seeded["offices"]["cardio_pdvc"].id
    before = _counts(db_session)
    resp = client.patch(f"/offices/{oid}", json={"subspecialty": f"Breast Surgery, {UNKNOWN_SUB}"}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == SUB_DETAIL
    assert UNKNOWN_SUB not in resp.text
    assert _counts(db_session) == before
    assert db_session.get(Office, oid).subspecialty in (None, "")


def test_office_update_standard_tokens_of_any_kind_pass(client, seeded):
    oid = seeded["offices"]["cardio_pdvc"].id
    # A subspecialty and a service-kind token.
    resp = client.patch(f"/offices/{oid}", json={"subspecialty": "Breast Surgery, Allergy"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text


def test_office_update_a_tag_the_office_already_holds_passes(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    office.subspecialty = UNKNOWN_SUB
    db_session.commit()
    resp = client.patch(f"/offices/{office.id}", json={"subspecialty": f"{UNKNOWN_SUB}, Breast Surgery"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text


def test_office_create_refuses_an_unknown_subspecialty(client):
    resp = client.post("/offices", json={"provider_name": "Fixture Office", "specialty": "Cardiology",
                                         "subspecialty": UNKNOWN_SUB, "location": "Waukesha"}, headers=STEWARD)
    assert resp.status_code == 400
    assert resp.json()["detail"] == SUB_DETAIL


def test_change_request_and_bulk_edit_refuse_a_new_unknown_subspecialty(client, db_session, seeded):
    o1, o2 = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    one = {"change_type": "update", "office_id": o1.id, "payload": {"subspecialty": UNKNOWN_SUB}}
    resp = client.post("/change-requests", json=one, headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == SUB_DETAIL
    o1.subspecialty = UNKNOWN_SUB
    db_session.commit()
    assert client.post("/change-requests", json=one, headers=STAFF).status_code == 201
    bulk = {"change_type": "bulk_update", "office_ids": [o1.id, o2.id], "payload": {"subspecialty": UNKNOWN_SUB}}
    resp = client.post("/change-requests", json=bulk, headers=STAFF)
    assert resp.status_code == 400
    assert resp.json()["detail"] == SUB_DETAIL


def test_request_with_an_unknown_subspecialty_filed_before_the_guard_approves(client, db_session, seeded):
    o1 = seeded["offices"]["cardio_pdvc"]
    cr = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
                       change_type="update", office_id=o1.id, payload={"subspecialty": UNKNOWN_SUB},
                       changes_summary="", status="Pending")
    db_session.add(cr)
    db_session.commit()
    resp = client.post(f"/change-requests/{cr.id}/approve", json={}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert db_session.get(Office, o1.id).subspecialty == UNKNOWN_SUB
