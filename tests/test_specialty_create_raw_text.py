"""Specialties never store or echo raw request text.

- Both creates refuse a name that reads as markup, a path or control bytes
(422), keep their own 400s (blank, over 80 characters, a subspecialty
comma), answer a duplicate with the existing value and a new name with the
new row, and both bodies carry the catalog row's integer `id` (null when
only office text carries the value). Both answers are 201; `X-Add-Result` says
`existing` or `created`.
- Every history line (`Snapshot.description`) is built from the stored value
the lookup matched -- a catalog row or the office text -- never from the
text as typed. A lookup that matches nothing answers 404 and writes no
snapshot. The new values (`new_value`, `target_value`, `replacement`) pass
the identifier rules; the old value being looked up stays lenient, so an
existing odd name can still be renamed or removed.
- No HTML escaping: the app renders history text as text.
"""
import pytest

from app.models import DirectoryGroup, Office, Practice, Snapshot, Specialty, Subspecialty

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")
KINDS = ("specialties", "subspecialties")
SCRIPT = "<script>alert(1)</script>"

REFUSED_NAMES = [
    SCRIPT,
    "a>b",
    "back\\slash",
    "../../etc/passwd",
    "/custom-columns",
    "bell\x07here",
    "tab\there",
]


def _snapshots(db_session):
    db_session.expire_all()
    return db_session.query(Snapshot).order_by(Snapshot.id).all()


def _last_description(db_session):
    snaps = _snapshots(db_session)
    assert snaps, "a snapshot was expected"
    return snaps[-1].description


# --- creates: identifier rules -----------------------------------------

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", REFUSED_NAMES)
def test_create_refuses_markup_path_and_control_names(client, seeded, db_session, kind, name):
    resp = client.post(f"/{kind}", json={"value": name}, headers=STEWARD)
    assert resp.status_code == 422, resp.text
    # Nothing stored, and the refusal never echoes what was sent.
    model = Specialty if kind == "specialties" else Subspecialty
    db_session.expire_all()
    assert db_session.query(model).count() == 0
    assert name not in resp.text


@pytest.mark.parametrize("kind,name,stored", [
    ("specialties", "OB/GYN", "Obstetrics and Gynecology"),
    ("subspecialties", "Medicare A/B", None),
    ("specialties", "St. John's Heart", None),
])
def test_create_keeps_real_names_with_a_slash_or_quote(client, seeded, kind, name, stored):
    """A slash or a quote still passes the
    identifier rules (never 422); a standard name is stored with its standard
    spelling, any other name is refused by the list (409), not by the rules."""
    resp = client.post(f"/{kind}", json={"value": name}, headers=STEWARD)
    if stored is None:
        assert resp.status_code == 409, resp.text
        assert name not in resp.text
        return
    assert resp.status_code == 201, resp.text
    assert resp.json()["value"] == stored


@pytest.mark.parametrize("kind", KINDS)
def test_create_keeps_its_own_400s(client, seeded, kind):
    assert client.post(f"/{kind}", json={"value": "   "}, headers=STEWARD).status_code == 400
    assert client.post(f"/{kind}", json={"value": "x" * 81}, headers=STEWARD).status_code == 400
    if kind == "subspecialties":
        assert client.post(f"/{kind}", json={"value": "Sleep, Adult"}, headers=STEWARD).status_code == 400


# --- creates: `created` new, `existing` duplicate, with the row id ----

@pytest.mark.parametrize("kind", KINDS)
def test_new_value_is_201_with_the_catalog_row_id(client, seeded, db_session, kind):
    resp = client.post(f"/{kind}", json={"value": "Sleep Medicine"}, headers=STEWARD)
    assert resp.status_code == 201, resp.text
    assert resp.headers["X-Add-Result"] == "created"
    body = resp.json()
    model = Specialty if kind == "specialties" else Subspecialty
    db_session.expire_all()
    row = db_session.query(model).filter_by(name="Sleep Medicine").one()
    assert body == {"value": "Sleep Medicine", "count": 0, "id": row.id, "office_id": None}


@pytest.mark.parametrize("kind", KINDS)
def test_duplicate_create_is_existing_with_the_same_id(client, seeded, db_session, kind):
    first = client.post(f"/{kind}", json={"value": "Sleep Medicine"}, headers=STEWARD)
    again = client.post(f"/{kind}", json={"value": "sleep medicine "}, headers=STEWARD)
    assert first.status_code == 201
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing", again.text
    assert again.json()["id"] == first.json()["id"]
    # The stored spelling, not the one typed.
    assert again.json()["value"] == "Sleep Medicine"
    model = Specialty if kind == "specialties" else Subspecialty
    db_session.expire_all()
    assert db_session.query(model).count() == 1


def test_duplicate_of_office_text_is_existing_with_null_id(client, seeded, db_session):
    resp = client.post("/specialties", json={"value": "cardiology"}, headers=STEWARD)
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing", resp.text
    # An office-only duplicate also names the first office that
    # carries it (`office_id`), so two such names never answer the same body.
    assert resp.json() == {"value": "Cardiology", "count": 2, "id": None,
                           "office_id": seeded["offices"]["cardio_pdvc"].id}
    db_session.expire_all()
    assert db_session.query(Specialty).count() == 0


def test_duplicate_of_an_office_subspecialty_token_is_existing_with_null_id(client, seeded, db_session):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Pediatric, Lipid Clinic"
    db_session.commit()
    resp = client.post("/subspecialties", json={"value": "lipid clinic"}, headers=STEWARD)
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing", resp.text
    assert resp.json() == {"value": "Lipid Clinic", "count": 1, "id": None,
                           "office_id": seeded["offices"]["cardio_pdvc"].id}
    db_session.expire_all()
    assert db_session.query(Subspecialty).count() == 0


@pytest.mark.parametrize("kind", KINDS)
def test_zap_boolean_sequence_never_gives_original_equal_true(client, seeded, kind):
    """The SQL injection rule's shape: the original name (already stored), a "true" variant and
    a "false" variant. The original answers `existing` with its own id.
    Each variant is off the standard list, so
    both answer the same fixed 409 (never echoing the name) -- the original
    never equals the "true" variant."""
    client.post(f"/{kind}", json={"value": "Sleep Medicine"}, headers=STEWARD)
    original = client.post(f"/{kind}", json={"value": "Sleep Medicine"}, headers=STEWARD)
    true_ = client.post(f"/{kind}", json={"value": "Sleep Medicine' AND '1'='1"}, headers=STEWARD)
    false_ = client.post(f"/{kind}", json={"value": "Sleep Medicine' AND '1'='2"}, headers=STEWARD)
    assert original.status_code == 201 and original.headers["X-Add-Result"] == "existing"
    assert true_.status_code == false_.status_code == 409
    assert true_.json() == false_.json()
    assert "1'='1" not in true_.text
    assert original.status_code != true_.status_code
    assert original.json() != true_.json()


# --- new values pass the identifier rules -------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_rename_refuses_markup_in_new_value_and_writes_no_snapshot(client, seeded, db_session, kind):
    if kind == "subspecialties":
        seeded["offices"]["cardio_pdvc"].subspecialty = "Lipid Clinic"
        db_session.commit()
    old = "Cardiology" if kind == "specialties" else "Lipid Clinic"
    resp = client.patch(f"/{kind}/rename", json={"old_value": old, "new_value": SCRIPT}, headers=STEWARD)
    assert resp.status_code == 422, resp.text
    assert SCRIPT not in resp.text
    assert _snapshots(db_session) == []


@pytest.mark.parametrize("kind", KINDS)
def test_merge_refuses_markup_in_target_and_writes_no_snapshot(client, seeded, db_session, kind):
    if kind == "subspecialties":
        seeded["offices"]["cardio_pdvc"].subspecialty = "Lipid Clinic, Lipids"
        db_session.commit()
    sources = ["Cardiology"] if kind == "specialties" else ["Lipid Clinic", "Lipids"]
    resp = client.post(f"/{kind}/merge", json={"source_values": sources, "target_value": SCRIPT},
                       headers=STEWARD)
    assert resp.status_code == 422, resp.text
    assert SCRIPT not in resp.text
    assert _snapshots(db_session) == []


@pytest.mark.parametrize("kind", KINDS)
def test_delete_refuses_markup_in_replacement_and_writes_no_snapshot(client, seeded, db_session, kind):
    if kind == "subspecialties":
        seeded["offices"]["cardio_pdvc"].subspecialty = "Lipid Clinic"
        db_session.commit()
    old = "Cardiology" if kind == "specialties" else "Lipid Clinic"
    resp = client.delete(f"/{kind}/{old}", params={"replacement": SCRIPT}, headers=STEWARD)
    assert resp.status_code == 422, resp.text
    assert SCRIPT not in resp.text
    assert _snapshots(db_session) == []


# --- the old value stays lenient; history shows the stored value -------------

def test_an_old_specialty_with_markup_can_be_renamed_away(client, seeded, db_session):
    org = seeded["org"].id
    db_session.add(Specialty(org_id=org, name="<b>Odd"))
    seeded["offices"]["cardio_pdvc"].specialty = "<b>Odd"
    db_session.commit()

    resp = client.patch("/specialties/rename", json={"old_value": "<b>Odd", "new_value": "Dermatology"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 1
    # A rename's new name is a standard name.
    assert _last_description(db_session) == "'<b>Odd' -> 'Dermatology'"
    db_session.expire_all()
    assert {r.name for r in db_session.query(Specialty)} == {"Dermatology"}
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Dermatology"


def test_rename_history_shows_the_stored_spelling_not_the_typed_one(client, seeded, db_session):
    db_session.add(Specialty(org_id=seeded["org"].id, name="<i>Weird"))
    db_session.commit()
    resp = client.patch("/specialties/rename", json={"old_value": " <I>WEIRD ", "new_value": "Nephrology"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    description = _last_description(db_session)
    # A rename's new name is a standard name.
    assert description == "'<i>Weird' -> 'Nephrology'"
    assert "<I>WEIRD" not in description
    # Not escaped: the app renders it as React text.
    assert "&lt;" not in description


def test_an_old_specialty_with_markup_can_be_deleted(client, seeded, db_session):
    db_session.add(Specialty(org_id=seeded["org"].id, name="<b>Odd"))
    db_session.commit()
    resp = client.delete("/specialties/%3CB%3Eodd", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert _last_description(db_session) == "'<b>Odd' -> (cleared)"
    db_session.expire_all()
    assert db_session.query(Specialty).count() == 0


def test_merge_history_lists_the_stored_sources(client, seeded, db_session):
    db_session.add(Specialty(org_id=seeded["org"].id, name="<b>Odd"))
    db_session.commit()
    resp = client.post("/specialties/merge",
                       json={"source_values": ["<B>ODD", "Cardiology"], "target_value": "Sleep Medicine"},
                       headers=STEWARD)
    # A fresh merge target is a standard name.
    assert resp.status_code == 200, resp.text
    assert _last_description(db_session) == "['<b>Odd', 'Cardiology'] -> 'Sleep Medicine'"


def test_office_only_specialty_rename_still_works(client, seeded, db_session):
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Urology"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 2
    # A rename's new name is a standard name.
    assert _last_description(db_session) == "'Cardiology' -> 'Urology'"


def test_office_only_subspecialty_token_with_markup_can_be_renamed(client, seeded, db_session):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Pediatric, <odd>"
    db_session.commit()
    resp = client.patch("/subspecialties/rename", json={"old_value": "<ODD>", "new_value": "Electrophysiology"},
                        headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 1
    # A rename's new name is a standard name.
    assert _last_description(db_session) == "'<odd>' -> 'Electrophysiology'"
    db_session.expire_all()
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).subspecialty == "Pediatric, Electrophysiology"


def test_subspecialty_delete_and_merge_history_use_stored_values(client, seeded, db_session):
    db_session.add(Subspecialty(org_id=seeded["org"].id, name="Lipid Clinic"))
    seeded["offices"]["cardio_pdvc"].subspecialty = "Lipids, Echo"
    db_session.commit()
    resp = client.post("/subspecialties/merge",
                       json={"source_values": ["LIPID CLINIC", "lipids"], "target_value": "Breast Surgery"},
                       headers=STEWARD)
    # A target the clinic does not hold is a standard name.
    assert resp.status_code == 200, resp.text
    assert _last_description(db_session) == "['Lipid Clinic', 'Lipids'] -> 'Breast Surgery'"

    resp = client.delete("/subspecialties/ECHO", headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert _last_description(db_session) == "'Echo' -> (removed)"


# --- a lookup that matches nothing: 404, no snapshot --------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_unknown_old_value_is_404_with_no_snapshot(client, seeded, db_session, kind):
    probe = "Nothing Here <x>"
    calls = [
        lambda: client.patch(f"/{kind}/rename", json={"old_value": probe, "new_value": "Fine"}, headers=STEWARD),
        lambda: client.delete(f"/{kind}/{probe}", headers=STEWARD),
        lambda: client.delete(f"/{kind}/{probe}", params={"replacement": "Fine"}, headers=STEWARD),
        lambda: client.post(f"/{kind}/merge", json={"source_values": [probe], "target_value": "Fine"},
                            headers=STEWARD),
    ]
    for call in calls:
        resp = call()
        assert resp.status_code == 404, resp.text
        assert probe not in resp.text
    assert _snapshots(db_session) == []


def test_merge_with_one_unknown_source_is_404_with_no_snapshot(client, seeded, db_session):
    resp = client.post("/specialties/merge",
                       json={"source_values": ["Cardiology", "Nope"], "target_value": "Heart"},
                       headers=STEWARD)
    assert resp.status_code == 404, resp.text
    assert _snapshots(db_session) == []
    db_session.expire_all()
    assert db_session.get(Office, seeded["offices"]["cardio_pdvc"].id).specialty == "Cardiology"


# --- refusals never echo the typed old value ---------------------------------

def test_delete_refusal_names_the_stored_spelling(client, seeded, db_session):
    org = seeded["org"].id
    row = Specialty(org_id=org, name="Cardiology")
    group = DirectoryGroup(org_id=org, name="Downtown Health")
    db_session.add_all([row, group])
    db_session.flush()
    db_session.add(Practice(org_id=org, group_id=group.id, specialty_id=row.id, name="Dunholt Cardiology"))
    db_session.commit()
    resp = client.delete("/specialties/CARDIOLOGY", headers=STEWARD)
    assert resp.status_code == 409, resp.text
    assert "'Cardiology'" in resp.json()["detail"]
    assert "CARDIOLOGY" not in resp.json()["detail"]
    assert _snapshots(db_session) == []


# --- every success is unique per call ---
#
# A 404 for an unknown lookup gave the SQL injection rule its boolean shape
# on the six rename/delete/merge routes: with "X" and "X AND 1=1" stored and
# "X AND 1=2" never stored, the original and the "true" requests both answered
# 200 {"affected": 0} and the "false" one 404. Every successful body now
# carries `change_id`, the id of the history entry (Snapshot) that call wrote,
# so no two successful answers are ever the same and the scanner never sends "false".

ORIGINAL = "John Doe"
TRUE_ = "John Doe AND 1=1"
FALSE_ = "John Doe AND 1=2"


def _zap_strip(text: str, *values: str) -> str:
    # The scanner's strip step: the attack, then the original.
    for value in values:
        text = text.replace(value, "")
    return text


def _assert_zap_sees_no_match(original, true_, original_value, attack, status=200):
    """The SQL injection rule's first test: the "true" answer must not equal
    the original one, unstripped or with both values stripped out. `status`:
    the original's success code (a create answers 201)."""
    assert original.status_code == status, original.text
    assert original.text != true_.text
    assert _zap_strip(original.text, attack, original_value) != _zap_strip(true_.text, attack, original_value)


def _seed_both(db_session, seeded, kind):
    org = seeded["org"].id
    model = Specialty if kind == "specialties" else Subspecialty
    db_session.add_all([model(org_id=org, name=ORIGINAL), model(org_id=org, name=TRUE_)])
    db_session.commit()


@pytest.mark.parametrize("kind", KINDS)
def test_zap_boolean_on_rename_old_value_never_matches(client, seeded, db_session, kind):
    _seed_both(db_session, seeded, kind)
    # A rename's new name is a standard name.
    renamed = "Dermatology" if kind == "specialties" else "Electrophysiology"
    send = lambda old: client.patch(f"/{kind}/rename", json={"old_value": old, "new_value": renamed},
                                    headers=STEWARD)
    original, true_, false_ = send(ORIGINAL), send(TRUE_), send(FALSE_)
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_)
    assert false_.status_code == 404


@pytest.mark.parametrize("kind", KINDS)
def test_zap_boolean_on_rename_new_value_never_matches(client, seeded, db_session, kind):
    _seed_both(db_session, seeded, kind)
    # The baseline renames a value onto itself; the "true" call renames it
    # away, so the "false" call's old value is gone.
    send = lambda new: client.patch(f"/{kind}/rename", json={"old_value": ORIGINAL, "new_value": new},
                                    headers=STEWARD)
    original, true_, false_ = send(ORIGINAL), send(TRUE_), send(FALSE_)
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_)
    assert true_.status_code == 200 and false_.status_code == 404


@pytest.mark.parametrize("kind", KINDS)
def test_zap_boolean_on_delete_path_value_never_matches(client, seeded, db_session, kind):
    _seed_both(db_session, seeded, kind)
    send = lambda value: client.delete(f"/{kind}/{value}", headers=STEWARD)
    original, true_, false_ = send(ORIGINAL), send(TRUE_), send(FALSE_)
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_)
    assert true_.status_code == 200 and false_.status_code == 404


@pytest.mark.parametrize("kind", KINDS)
def test_zap_boolean_on_merge_source_values_never_matches(client, seeded, db_session, kind):
    _seed_both(db_session, seeded, kind)
    # The merge target is a standard name.
    target = "Sleep Medicine" if kind == "specialties" else "Breast Surgery"
    send = lambda source: client.post(f"/{kind}/merge", json={"source_values": [source], "target_value": target},
                                      headers=STEWARD)
    original, true_, false_ = send(ORIGINAL), send(TRUE_), send(FALSE_)
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_)
    assert true_.status_code == 200 and false_.status_code == 404


@pytest.mark.parametrize("kind", KINDS)
def test_each_change_names_the_history_entry_it_wrote(client, seeded, db_session, kind):
    _seed_both(db_session, seeded, kind)
    # A rename's new name is a standard name.
    renamed = "Dermatology" if kind == "specialties" else "Electrophysiology"
    calls = [
        lambda: client.patch(f"/{kind}/rename", json={"old_value": ORIGINAL, "new_value": renamed},
                             headers=STEWARD),
        # A merge target new to the clinic is a standard name.
        lambda: client.post(f"/{kind}/merge", json={
            "source_values": [renamed],
            "target_value": "Sleep Medicine" if kind == "specialties" else "Breast Surgery"},
            headers=STEWARD),
        lambda: client.delete(f"/{kind}/{TRUE_}", headers=STEWARD),
    ]
    seen = set()
    for call in calls:
        resp = call()
        assert resp.status_code == 200, resp.text
        change_id = resp.json()["change_id"]
        assert change_id == _snapshots(db_session)[-1].id
        seen.add(change_id)
        # Additive: the old keys are all still there.
        assert "affected" in resp.json()
    assert len(seen) == len(calls)


# --- creates: an office-only duplicate names the office that carries it ------

def test_zap_boolean_on_create_office_only_specialty_never_matches(client, seeded, db_session):
    # A scanner's office scans can leave "X" and "X AND 1=1" as office text, each
    # on one office: the same count, no catalog row. The bodies used to be
    # identical once the value was stripped out.
    seeded["offices"]["cardio_pdvc"].specialty = ORIGINAL
    seeded["offices"]["cardio_cranston"].specialty = TRUE_
    db_session.commit()
    send = lambda value: client.post("/specialties", json={"value": value}, headers=STEWARD)
    original, true_ = send(ORIGINAL), send(TRUE_)
    assert original.status_code == 201 and true_.status_code == 201
    assert original.headers["X-Add-Result"] == true_.headers["X-Add-Result"] == "existing"
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_, status=201)
    assert original.json()["office_id"] == seeded["offices"]["cardio_pdvc"].id
    assert true_.json()["office_id"] == seeded["offices"]["cardio_cranston"].id


def test_zap_boolean_on_create_office_only_subspecialty_never_matches(client, seeded, db_session):
    seeded["offices"]["cardio_pdvc"].subspecialty = f"Pediatric, {ORIGINAL}"
    seeded["offices"]["cardio_cranston"].subspecialty = TRUE_
    db_session.commit()
    send = lambda value: client.post("/subspecialties", json={"value": value}, headers=STEWARD)
    original, true_ = send(ORIGINAL), send(TRUE_)
    assert original.status_code == 201 and true_.status_code == 201
    assert original.headers["X-Add-Result"] == true_.headers["X-Add-Result"] == "existing"
    _assert_zap_sees_no_match(original, true_, ORIGINAL, TRUE_, status=201)
    assert original.json()["office_id"] == seeded["offices"]["cardio_pdvc"].id
    assert true_.json()["office_id"] == seeded["offices"]["cardio_cranston"].id
