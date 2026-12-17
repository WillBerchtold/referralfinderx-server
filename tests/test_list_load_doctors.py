"""Lists kept by doctor (app/list_load.py): a doctor column beside the office's, a doctor's name read as a person
writes it, rows of one office joined with all their doctors, the doctors found by the person search and shown on
the office page, and the Undo of a load that added them.

Invented offices and people only: `.example` names and 555 numbers.
"""
from __future__ import annotations

from app import list_load
from app.list_load import doctors_in, status_of
from app.models import InsurancePlan, OfficeInsuranceStatus, OfficeProvider, Provider, Status

from .test_list_load import OWNER, _body, _offices, towns  # noqa: F401  (towns is a fixture)


def _apply(client, columns, rows, **extra):
    res = client.post("/list-import/apply", json=_body(columns, rows, **extra), headers=OWNER)
    assert res.status_code == 200, res.text
    return res.json()


def _preview(client, columns, rows, **extra):
    res = client.post("/list-import/preview", json=_body(columns, rows, **extra), headers=OWNER)
    assert res.status_code == 200, res.text
    return res.json()


def _doctors_at(db, office_id):
    return sorted(p.full_name for p in db.query(Provider).join(
        OfficeProvider, OfficeProvider.provider_id == Provider.id).filter(OfficeProvider.office_id == office_id))


# ── A doctor's name, as people write it ──────────────────────────────────────────────────────────────────────

def test_a_doctors_name_is_read_as_a_person_writes_it():
    (ames,) = doctors_in("Ames, Rita MD (example)")
    assert (ames.full_name, ames.first_name, ames.last_name, ames.credentials) == ("Rita Ames (example)", "Rita", "Ames", "MD")
    (ortiz,) = doctors_in("Ortiz, Ana, DPM")
    assert (ortiz.full_name, ortiz.credentials) == ("Ana Ortiz", "DPM")
    (bowen,) = doctors_in("Dr. Sam Bowen, M.D.")
    assert (bowen.full_name, bowen.credentials) == ("Sam Bowen", "MD")
    assert [d.full_name for d in doctors_in("Lee Park, PA-C; Kim Diaz LCSW\nJo Fay NP")] == ["Lee Park", "Kim Diaz", "Jo Fay"]
    assert doctors_in("") == [] and doctors_in("  ;  ") == []


# ── Group and doctor ─────────────────────────────────────────────────────────────────────────────────────────

GROUP = ["name", "doctor", "specialty", "town", "state", "phone", "tags", "insurer:Tarn Mutual"]


def test_rows_of_one_group_are_one_office_with_all_its_doctors(client, db_session, seeded, towns):
    rows = [["Harbor Heart Example", "Ames, Rita MD (example)", "Cardiology", "Warwick", "RI", "401-555-0300", "Echocardiogram; Stress Test", "Y"],
            ["Harbor Heart Example", "Bowen, Sam DO (example)", "Cardiology", "Warwick", "RI", "401-555-0300", "Echocardiogram", "N"],
            ["Harbor Heart Example", "Cole, Pat NP (example)", "Cardiology", "Warwick", "RI", "", "", "Y"]]
    seen = _preview(client, GROUP, rows)
    assert seen["to_add"] == 1 and seen["doctors"] == 3 and seen["doctors_added"] == 3
    # Each joined the office and added its doctor: not a repeat.
    assert seen["joined"] == 2
    assert [a["reason"] for a in seen["already"]] == [list_load.DOCTOR_JOINS.format(row=1, doctor="Sam Bowen (example)"),
                                                       list_load.DOCTOR_JOINS.format(row=1, doctor="Pat Cole (example)")]
    # The doctors differ on the plan: said in the review, and the answer is left unknown.
    assert seen["disagree"] == [{"row": 2, "plan": "Tarn Mutual"}]
    res = _apply(client, GROUP, rows)
    assert res["added"] == 1
    office = _offices(db_session, seeded["org"].id)["Harbor Heart Example"]
    assert _doctors_at(db_session, office.id) == ["Pat Cole (example)", "Rita Ames (example)", "Sam Bowen (example)"]
    ames = db_session.query(Provider).filter_by(org_id=seeded["org"].id, last_name="Ames").one()
    assert (ames.first_name, ames.credentials) == ("Rita", "MD")
    plan = db_session.query(InsurancePlan).filter_by(org_id=seeded["org"].id, name="Tarn Mutual").one()
    answer = db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id, plan_id=plan.id).one_or_none()
    assert answer is None or answer.status == "unknown"
    # Their tags join: the office keeps each once.
    assert office.subspecialty == "Echocardiogram, Stress Test"

    # Found by the person search, and shown on the office page.
    found = client.get("/directory/search", params={"name": "Bowen", "search_field": "person"}, headers=OWNER)
    assert found.status_code == 200, found.text
    hits = [r["office"] for r in found.json() if r.get("office")]
    assert [o["name"] for o in hits] == ["Harbor Heart Example"]
    assert "Sam Bowen (example), DO" in {p["display"] for p in hits[0]["people"]}
    page = client.get(f"/directory/offices/{office.id}", headers=OWNER)
    assert page.status_code == 200, page.text
    shown = {p["display"] for p in page.json()["people"]}
    assert any("Ames" in d for d in shown) and any("Cole" in d for d in shown)


def test_a_doctor_at_three_offices_is_one_person(client, db_session, seeded, towns):
    rows = [["North Example Ortho", "Diaz, Kim MD", "Orthopedics", "Warwick", "RI", "401-555-0310", "", ""],
            ["South Example Ortho", "Diaz, Kim MD", "Orthopedics", "Cranston", "RI", "401-555-0311", "", ""],
            ["East Example Ortho", "Kim Diaz, MD", "Orthopedics", "Providence", "RI", "401-555-0312", "", ""]]
    res = _apply(client, GROUP, rows)
    assert res["added"] == 3 and res["doctors"] == 1
    org = seeded["org"].id
    (kim,) = db_session.query(Provider).filter_by(org_id=org, last_name="Diaz").all()
    assert db_session.query(OfficeProvider).filter_by(org_id=org, provider_id=kim.id).count() == 3


def test_each_joined_row_keeps_its_own_tags(client, db_session, seeded, towns):
    rows = [["Harbor Heart Example", "Ames, Rita MD", "Cardiology", "Warwick", "RI", "401-555-0300", "Echocardiogram", ""],
            ["Harbor Heart Example", "Bowen, Sam DO", "Cardiology", "Warwick", "RI", "401-555-0300", "Stress Test", ""],
            ["Harbor Heart Example", "Cole, Pat NP", "Cardiology", "Warwick", "RI", "401-555-0300", "Holter Monitor; echocardiogram", ""]]
    res = _apply(client, GROUP, rows)
    assert res["added"] == 1
    office = _offices(db_session, seeded["org"].id)["Harbor Heart Example"]
    assert office.subspecialty == "Echocardiogram, Stress Test, Holter Monitoring"


# ── Doctor only ──────────────────────────────────────────────────────────────────────────────────────────────

DOCTOR = ["doctor", "specialty", "town", "state", "phone"]


def test_a_list_of_doctors_only_names_each_office_after_its_doctor(client, db_session, seeded, towns):
    rows = [["Fay, Jo DPM", "Podiatry", "Warwick", "RI", "401-555-0320"],
            ["Gale Hart, LCSW", "Behavioral Health", "Cranston", "RI", "401-555-0321"]]
    res = _apply(client, DOCTOR, rows)
    assert res["added"] == 2
    offices = _offices(db_session, seeded["org"].id)
    assert {"Jo Fay, DPM", "Gale Hart, LCSW"} <= set(offices)
    assert _doctors_at(db_session, offices["Jo Fay, DPM"].id) == ["Jo Fay"]


def test_a_row_with_no_office_name_but_a_doctor_is_loaded_under_the_doctor(client, db_session, seeded, towns):
    rows = [["Lake Example Eye", "Ives, Max OD", "Optometry", "Warwick", "RI", "401-555-0330", "", ""],
            ["", "Jones, Ada MD", "Dermatology", "Cranston", "RI", "401-555-0331", "", ""],
            ["", "", "Dermatology", "Cranston", "RI", "401-555-0332", "", ""]]
    res = _apply(client, GROUP, rows)
    assert res["added"] == 2
    assert "Ada Jones, MD" in _offices(db_session, seeded["org"].id)
    assert res["look"] == [{"row": 3, "reason": list_load.NO_NAME}]


def test_a_doctor_column_alone_is_enough_and_neither_needs_a_look(client, seeded, towns):
    res = client.post("/list-import/preview", json=_body(["specialty", "town"], [["Cardiology", "Warwick"]]), headers=OWNER)
    assert res.status_code == 422 and "name or doctor" in res.text


# ── Status words ─────────────────────────────────────────────────────────────────────────────────────────────

def test_a_yes_with_a_note_is_unknown_and_a_plain_word_is_an_answer():
    assert status_of("Y 18+", "new_patients") == Status.unknown
    assert status_of("N - full", "new_patients") == Status.unknown
    assert status_of("closed", "new_patients") == Status.declined


# ── Undo ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_undo_removes_the_doctors_the_load_added_and_keeps_those_already_there(client, db_session, seeded, towns):
    org = seeded["org"].id
    first = _apply(client, GROUP, [["Kept Example Clinic", "Lowe, Ida MD", "Cardiology", "Warwick", "RI", "401-555-0340", "", ""]])
    second = _apply(client, GROUP, [["Undone Example Clinic", "Lowe, Ida MD", "Cardiology", "Cranston", "RI", "401-555-0341", "", ""],
                                    ["Undone Example Clinic", "Moss, Eli DO", "Cardiology", "Cranston", "RI", "401-555-0341", "", ""]])
    assert first["doctors_added"] == 1 and second["doctors_added"] == 1
    res = client.post(f"/snapshots/{second['snapshot_id']}/restore", headers=OWNER)
    assert res.status_code == 200, res.text
    db_session.expire_all()
    names = {p.last_name for p in db_session.query(Provider).filter_by(org_id=org)}
    assert "Lowe" in names and "Moss" not in names
    kept = _offices(db_session, org)["Kept Example Clinic"]
    assert _doctors_at(db_session, kept.id) == ["Ida Lowe"]
    assert "Undone Example Clinic" not in _offices(db_session, org)
