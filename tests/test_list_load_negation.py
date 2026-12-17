"""The closed yes or no rule (app/plain_answers.py): an answer is stored only from a plain whole cell, or a plain
answer with a note that does not say the opposite; everything else is unknown and counted for the review. An
insurer column named for plans NOT taken is not read, whatever sent it, and no cell ever refuses the list.

The cases are in tests/data/plain-answers.json, a file the web app's suite reads too (src/test/plain-answers.json):
the two copies must stay identical, which the hash below checks on each side.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app import plain_answers
from app.list_import import says_not
from app.list_load import _number, _said, status_of
from app.models import Office, OfficeInsuranceStatus, Status

from .test_list_load import OWNER, _body, towns  # noqa: F401  (towns is a fixture)

FIXTURE = Path(__file__).parent / "data" / "plain-answers.json"
# The same hash is in the web app's test (src/lib/plainAnswers.test.ts): change both copies together.
FIXTURE_SHA256 = "bea57ee9a96ceeacf1d240b11032dfda26d44a3c29c5a6156f3f96e4fab7084d"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
OPPOSITE = {"Y": "N", "N": "Y"}


def test_the_shared_cases_are_the_web_apps_cases():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert len(CASES["cells"]) >= 150 and len(CASES["headings"]) >= 60


@pytest.mark.parametrize("case", CASES["cells"], ids=lambda c: f"{c['kind']}:{c['cell']!r}")
def test_each_cell_is_read_by_the_closed_rule(case):
    got = plain_answers.answer(case["cell"], case["kind"], case.get("binary", False))
    # Never the opposite; a doubtful cell is unknown.
    assert got != OPPOSITE.get(case["expect"])
    assert got == case["expect"]
    if case["kind"] != "insurer":
        assert status_of(case["cell"], case["kind"], case.get("binary", False)) == {
            "Y": Status.accepted, "N": Status.declined}.get(case["expect"], Status.unknown)


@pytest.mark.parametrize("case", [h for h in CASES["headings"] if h["field"] in ("insurer", "insuranceList")],
                         ids=lambda h: h["heading"])
def test_an_insurer_heading_with_a_negative_sense_is_never_read(case):
    # The server reads no heading but an insurer column's name: one the web app would ask about (a negative sense)
    # is not read, so a Y under it is never stored as taken.
    assert says_not(case["heading"]) == (case["preselect"] == "none")


@pytest.mark.parametrize("heading", ["No-Fault", "Plan No.", "Notable Health Example", "Nonesuch Mutual Example",
                                     "Takes Medicaid? (Y/N)", "Aetna Yes/No"])
def test_a_heading_with_no_in_its_name_is_read(heading):
    assert not says_not(heading)


def test_an_insurer_column_named_for_plans_not_taken_is_left_unknown_not_refused(client, seeded, db_session, towns):
    columns = ["name", "town", "state", "insurer:No Medicaid", "insurer:Tarn Example"]
    rows = [["Harbor Example", "Warwick", "RI", "Y", "Y"]]
    res = client.post("/list-import/preview", json=_body(columns, rows), headers=OWNER)
    assert res.status_code == 200, res.text
    assert res.json()["unread_columns"] == ["No Medicaid"]
    res = client.post("/list-import/apply", json=_body(columns, rows), headers=OWNER)
    assert res.status_code == 200, res.text
    office = db_session.query(Office).filter_by(org_id=seeded["org"].id, provider_name="Harbor Example").one()
    stored = db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id).all()
    assert [s.status for s in stored] == ["accepted"]  # Tarn Example only


def test_no_cell_refuses_the_list_and_the_unclear_ones_are_counted(client, seeded, towns):
    columns = ["name", "town", "state", "new patients", "children", "Spanish", "insurer:Tarn Example"]
    rows = [["Harbor Example", "Warwick", "RI", "N/A", "0+", "Sí", "Y - except HMO"],
            ["Bay Example", "Cranston", "RI", "Closed Saturdays", "Kids only", "not sure", "accepted"],
            ["Cove Example", "Providence", "RI", "N/A", "Adults only", "S", "whatever the plan says"]]
    res = client.post("/list-import/preview", json=_body(columns, rows), headers=OWNER)
    assert res.status_code == 200, res.text
    unclear = {u["text"]: u["count"] for u in res.json()["unclear"]}
    assert unclear == {"N/A": 2, "0+": 1, "Y - except HMO": 1, "Closed Saturdays": 1, "not sure": 1,
                       "whatever the plan says": 1}


def test_a_lone_0_or_1_is_an_answer_only_in_a_column_of_0_and_1(client, seeded, db_session, towns):
    columns = ["name", "town", "state", "new patients", "insurer:Tarn Example"]
    rows = [["Harbor Example", "Warwick", "RI", "1", "1"],
            ["Bay Example", "Cranston", "RI", "0", "yes"]]
    res = client.post("/list-import/preview", json=_body(columns, rows), headers=OWNER)
    unclear = {u["text"]: u["count"] for u in res.json()["unclear"]}
    # The new patients column holds only 0 and 1; the insurer column does not, so its 1 is unknown.
    assert unclear == {"1": 1}
    res = client.post("/list-import/apply", json=_body(columns, rows), headers=OWNER)
    assert res.status_code == 200, res.text
    offices = {o.provider_name: o for o in db_session.query(Office).filter_by(org_id=seeded["org"].id)}
    assert offices["Harbor Example"].new_patients == "accepted"
    assert offices["Bay Example"].new_patients == "declined"


@pytest.mark.parametrize("value", ["n/a", "N/A", "none", "-", "no fax", ""])
def test_a_phone_or_fax_with_no_digit_is_blank(value):
    assert _number(value) == ""


def test_a_number_or_a_street_is_kept_as_typed():
    assert _number("904-555-0107 ext 12") == "904-555-0107 ext 12"
    assert _said("5 Example Rd") == "5 Example Rd"
    assert _said(" N/A ") == ""
