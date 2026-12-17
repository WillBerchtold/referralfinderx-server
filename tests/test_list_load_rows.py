"""The spreadsheet load as a front desk's list writes it (app/list_load.py): which rows are one office, which are
not offices at all, how status words and question headings are read, two columns that answer one plan, the Undo
of one load among several, and a review that takes no lock.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import pytest

from app import list_load, snapshots
from app.list_load import status_of
from app.models import ChangeRequest, InsurancePlan, Office, OfficeInsuranceStatus, Snapshot, Status, Town

from .test_list_load import OWNER, _body, _offices, _us_list, towns  # noqa: F401  (towns is a fixture)


def _apply(client, columns, rows, **extra):
    res = client.post("/list-import/apply", json=_body(columns, rows, **extra), headers=OWNER)
    assert res.status_code == 200, res.text
    return res.json()


def _preview(client, columns, rows, **extra):
    res = client.post("/list-import/preview", json=_body(columns, rows, **extra), headers=OWNER)
    assert res.status_code == 200, res.text
    return res.json()


# ── One office or two ────────────────────────────────────────────────────────────────────────────────────────

COLS = ["name", "specialty", "town", "state", "phone", "street"]


def test_two_departments_of_one_group_in_one_town_are_two_offices(client, db_session, seeded, towns):
    rows = [["Example Health Group", "Cardiology", "Providence", "RI", "401-555-0120", "1 Example Way"],
            ["Example Health Group", "Dermatology", "Providence", "RI", "401-555-0120", "1 Example Way"]]
    res = _apply(client, COLS, rows)
    assert res["added"] == 2 and res["already"] == []
    specialties = sorted(o.specialty for o in db_session.query(Office).filter_by(
        org_id=seeded["org"].id, provider_name="Example Health Group"))
    assert specialties == ["Cardiology", "Dermatology"]


def test_a_repeat_is_said_with_its_row_and_a_differing_phone_is_another_office(client, db_session, seeded, towns):
    rows = [["Gulf Heart Example", "Cardiology", "Warwick", "RI", "401-555-0121", "100 Sample St, Suite 4"],
            # The same office: a missing street or fax never differs, and "cardio" is Cardiology.
            ["Gulf Heart Example", "cardio", "Warwick", "RI", "(401) 555-0121", ""],
            # Same name, town and specialty, another phone: another office, never combined.
            ["Gulf Heart Example", "Cardiology", "Warwick", "RI", "401-555-0129", ""]]
    res = _apply(client, COLS, rows)
    assert res["added"] == 2
    assert res["already"] == [{"row": 2, "name": "Gulf Heart Example", "reason": list_load.SAME_AS_ROW.format(row=1)}]


def test_one_name_in_two_towns_stays_two_offices(client, db_session, seeded, towns):
    rows = [["Everglade GI Example", "GI", "Cranston", "RI", "401-555-0130", ""],
            ["Everglade GI Example", "GI", "Warwick", "RI", "401-555-0131", ""]]
    assert _apply(client, COLS, rows)["added"] == 2


def test_the_same_rule_holds_against_the_directory(client, db_session, seeded, towns):
    org = seeded["org"]
    db_session.add(Office(org_id=org.id, provider_name="Example Health Group", specialty="Cardiology",
                          location="Providence", phone="401-555-0140", new_patients=Status.unknown,
                          pedi=Status.unknown, spanish=Status.unknown, notes="", is_closed=False))
    db_session.commit()
    rows = [["Example Health Group", "Cardiology", "Providence", "RI", "401-555-0140", ""],
            ["Example Health Group", "Dermatology", "Providence", "RI", "401-555-0140", ""]]
    res = _apply(client, COLS, rows)
    assert res["added"] == 1 and res["adding"][0]["row"] == 2
    assert res["already"] == [{"row": 1, "name": "Example Health Group", "reason": list_load.ALREADY_HERE}]


# ── Rows that are not offices ────────────────────────────────────────────────────────────────────────────────

def test_a_totals_row_or_a_name_alone_needs_a_look(client, db_session, seeded, towns):
    rows = [["Real Office Example", "Cardiology", "Warwick", "RI", "401-555-0150", ""],
            ["TOTAL", "12", "", "", "", ""],
            ["Grand Total:", "", "", "", "", ""],
            ["Name Only Example", "", "", "", "", ""]]
    res = _preview(client, COLS, rows)
    assert res["to_add"] == 1
    assert res["look"] == [{"row": 2, "reason": list_load.TOTALS}, {"row": 3, "reason": list_load.TOTALS},
                           {"row": 4, "reason": list_load.NAME_ONLY}]


def test_rows_without_a_state_take_the_state_chosen_once(client, db_session, seeded, towns):
    rows = [["Has State Example", "Cardiology", "Warwick", "RI", "401-555-0160", ""],
            ["No State Example", "Cardiology", "Cranston", "", "401-555-0161", ""]]
    without = _preview(client, COLS, rows)
    assert without["look"] == [{"row": 2, "reason": list_load.NO_STATE}] and without["state_chosen"] == []
    chosen = _preview(client, COLS, rows, state="RI")
    assert chosen["look"] == [] and chosen["to_add"] == 2 and chosen["state_chosen"] == [2]


# ── Status words: read, or left unknown, never guessed ───────────────────────────────────────────────────────

@pytest.mark.parametrize("value, kind, status", [
    ("Yes", "new_patients", Status.accepted), ("NO", "new_patients", Status.declined),
    ("yes - 3 month wait", "new_patients", Status.accepted), ("No - retired", "new_patients", Status.declined),
    ("Waitlist", "new_patients", Status.unknown), ("?", "new_patients", Status.unknown),
    ("call", "new_patients", Status.unknown), ("", "new_patients", Status.unknown),
    ("Kids only", "pedi", Status.accepted), ("Adults only", "pedi", Status.declined),
    ("18+", "pedi", Status.declined), ("12+", "pedi", Status.unknown), ("N", "pedi", Status.declined),
    ("S", "spanish", Status.accepted), ("Sí", "spanish", Status.accepted), ("Si", "spanish", Status.accepted),
    ("S", "new_patients", Status.unknown), ("Kids only", "new_patients", Status.unknown),
])
def test_status_words_are_read_by_their_column(value, kind, status):
    assert status_of(value, kind) == status


# ── Names: a question heading, a part of a specialty, a word that fits several ───────────────────────────────

def test_a_question_heading_is_read_without_its_question_words(client, db_session, seeded, towns):
    _us_list(db_session)
    res = _preview(client, ["name", "town", "state", "insurer:Takes Medicaid?"],
                   [["Question Example", "Cranston", "RI", "Y"]])
    entry = next(n for n in res["names"] if n["kind"] == "insurance")
    assert entry["outcome"] == "standard" and entry["read_as"] == "Medicaid"
    assert "Medicaid" in entry["standard"] and "Takes" not in entry["standard"]
    assert res["new_plans"] == [entry["standard"]]


def test_a_specialty_cell_naming_a_part_of_a_specialty_gives_both(client, db_session, seeded, towns):
    res = _apply(client, ["name", "specialty", "town", "state"], [["Little Smiles Example", "Peds dentist",
                                                                   "Cranston", "RI"]])
    entry = next(n for n in res["names"] if n["kind"] == "specialty")
    assert (entry["outcome"], entry["standard"], entry["subspecialty"]) == ("standard", "Dentistry",
                                                                           "Pediatric Dentistry")
    office = _offices(db_session, seeded["org"].id)["Little Smiles Example"]
    assert (office.specialty, office.subspecialty) == ("Dentistry", "Pediatric Dentistry")


def test_a_word_that_fits_several_specialties_is_offered_never_applied(client, db_session, seeded, towns):
    res = _apply(client, ["name", "specialty", "town", "state"], [["Bayside Counseling Example", "Therapist",
                                                                   "Cranston", "RI"]])
    entry = next(n for n in res["names"] if n["kind"] == "specialty")
    values = [s["value"] for s in entry["suggestions"]]
    assert entry["outcome"] == "suggest" and {"Behavioral Health", "Physical Therapy"} <= set(values)
    assert _offices(db_session, seeded["org"].id)["Bayside Counseling Example"].specialty == "Therapist"


def test_a_phone_extension_is_kept(client, db_session, seeded, towns):
    _apply(client, COLS, [["Extension Example", "Cardiology", "Warwick", "RI", "904-555-0107 x12", ""]])
    assert _offices(db_session, seeded["org"].id)["Extension Example"].phone == "904-555-0107 x12"


def test_values_past_the_cap_are_kept_as_typed_and_counted(client, db_session, seeded, towns, monkeypatch):
    monkeypatch.setattr(list_load, "MAX_DISTINCT", 2)
    rows = [[f"Cap Example {i}", f"Invented Specialty {i}", "Warwick", "RI", f"401-555-01{70 + i}", ""]
            for i in range(5)]
    res = _preview(client, COLS, rows)
    assert res["to_add"] == 5 and res["unread"] == [{"kind": "specialty", "count": 3}]


# ── Two columns that answer one plan ─────────────────────────────────────────────────────────────────────────

def test_two_columns_for_one_plan_combine_where_they_agree(client, db_session, seeded, towns):
    _us_list(db_session)
    cols = ["name", "town", "state", "insurer:Medicaid", "insurer:Takes Medicaid?"]
    rows = [["Agree Example", "Cranston", "RI", "Y", "Y"],
            ["Disagree Example", "Warwick", "RI", "Y", "N"],
            ["One Says Example", "Providence", "RI", "", "N"]]
    res = _apply(client, cols, rows)
    assert res["added"] == 3 and len(res["combined"]) == 1
    assert res["combined"][0]["columns"] == ["Medicaid", "Takes Medicaid?"]
    assert res["disagree"] == [{"row": 2, "plan": res["combined"][0]["plan"]}]
    offices = _offices(db_session, seeded["org"].id)

    def answers(name):
        return [a.status for a in db_session.query(OfficeInsuranceStatus).filter_by(office_id=offices[name].id)]

    assert answers("Agree Example") == [Status.accepted]
    assert answers("Disagree Example") == []
    assert answers("One Says Example") == [Status.declined]
    assert res["insurance_answers"] == 2


# ── Undo of one load among several ───────────────────────────────────────────────────────────────────────────

def test_undo_of_one_load_removes_only_what_that_load_added(client, db_session, seeded, towns):
    org = seeded["org"]
    first = _apply(client, COLS, [["First Load Example", "Cardiology", "Warwick", "RI", "401-555-0180", ""]])
    second = _apply(client, COLS, [["Second Load Example", "Cardiology", "Cranston", "RI", "401-555-0181", ""]])
    assert first["added"] == second["added"] == 1
    res = client.post(f"/snapshots/{first['snapshot_id']}/restore", headers=OWNER)
    assert res.status_code == 200, res.text
    db_session.expire_all()
    names = set(_offices(db_session, org.id))
    assert "First Load Example" not in names and "Second Load Example" in names
    payloads = [c.payload for c in db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="clinic_list")]
    assert [p.get("load") for p in payloads] == [second["snapshot_id"]]


def test_the_load_is_named_on_each_office_and_never_shown(client, db_session, seeded, towns):
    applied = _apply(client, COLS, [["Named Load Example", "Cardiology", "Warwick", "RI", "401-555-0182", ""]])
    office = _offices(db_session, seeded["org"].id)["Named Load Example"]
    row = db_session.query(ChangeRequest).filter_by(office_id=office.id, change_type="clinic_list").one()
    assert row.payload["load"] == applied["snapshot_id"]
    history = client.get(f"/offices/{office.id}/history", headers=OWNER)
    if history.status_code == 200:
        assert applied["snapshot_id"] not in history.text


# ── The review: read only ────────────────────────────────────────────────────────────────────────────────────

def test_the_review_counts_what_the_load_then_does(client, db_session, seeded, towns):
    _us_list(db_session)
    cols = ["name", "specialty", "town", "state", "phone", "insurer:Aetna Medicare", "insurer:Glimmer Example"]
    rows = [["Count Example A", "Cardiology", "Warwick", "RI", "401-555-0190", "Y", "N"],
            ["Count Example B", "Cardiology", "Atlantis Example Town", "RI", "401-555-0191", "N", ""]]
    before = db_session.query(Town).count(), db_session.query(InsurancePlan).count(), db_session.query(
        Snapshot).count()
    preview = _preview(client, cols, rows)
    db_session.expire_all()
    assert (db_session.query(Town).count(), db_session.query(InsurancePlan).count(),
            db_session.query(Snapshot).count()) == before
    applied = _apply(client, cols, rows)
    for key in ("to_add", "towns_added", "plans_added", "insurance_answers", "new_plans"):
        assert applied[key] == preview[key], key
    assert applied["towns_added"] >= 1 and applied["plans_added"] == 2
    assert db_session.query(Snapshot).filter_by(action=snapshots.LIST_LOAD_ACTION).count() == 1
