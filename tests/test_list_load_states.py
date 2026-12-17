"""A list whose offices are in more than one state: a name whose standard meaning depends on the state ("Medicaid",
"BCBS") is changed by itself only when every row that uses it is in one state. Otherwise it starts as written and
the review asks once: keep it as written, the most common state's plan for all, or each office's own state. An
insurer's lines are judged against the states of the rows that use it. Invented offices, 555 numbers."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from app.models import InsurancePlan, Office, OfficeInsuranceStatus, Status

from .conftest import auth_headers
from .test_list_load import _us_list, towns  # noqa: F401  (the fixture)

OWNER = auth_headers("owner@example.org")
MANY = Path(__file__).parent / "data" / "list-many-states.csv"
# The fixture's columns as the screen sends them.
MANY_COLUMNS = ["name", "specialty", "street", "town", "state", "postal code", "phone", "fax", "new patients",
                "insurer:Medicaid", "doctor"]


def _many():
    with MANY.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))[1:]
    return {"columns": MANY_COLUMNS, "rows": rows}


def _medicaid(res):
    return next(n for n in res["names"] if n["kind"] == "insurance" and n["typed"] == "Medicaid")


def _stored(db, org_id):
    """{office name: [(plan name, status)]} for every insurance answer stored on an office the list added."""
    added = {r[0] for r in _many()["rows"]} | {r[0] for r in FLORIDA_ROWS}
    out = {}
    for office, plan, status in (db.query(Office.provider_name, InsurancePlan.name, OfficeInsuranceStatus.status)
                                 .join(OfficeInsuranceStatus, OfficeInsuranceStatus.office_id == Office.id)
                                 .join(InsurancePlan, InsurancePlan.id == OfficeInsuranceStatus.plan_id)
                                 .filter(Office.org_id == org_id)):
        if office in added:
            out.setdefault(office, []).append((plan, status))
    return out


def _apply(client, body, answer=None):
    preview = client.post("/list-import/preview", json=body, headers=OWNER).json()
    entry = _medicaid(preview)
    if answer is not None:
        body = {**body, "answers": [{"kind": "insurance", "typed": entry["typed"], "ref": entry["ref"],
                                     "choice": answer(entry)}]}
    return preview, client.post("/list-import/apply", json=body, headers=OWNER).json()


def test_many_states_medicaid_starts_as_written_and_is_asked_once(client, db_session, seeded, towns):
    _us_list(db_session)
    preview, res = _apply(client, _many())
    entry = _medicaid(preview)
    assert entry["outcome"] == "own" and entry["standard"] is None
    assert entry["ask_state"] == len(entry["states"]) == 11
    assert [o["label"] for o in entry["suggestions"]] == ["New York Medicaid for all", "Each office's own state"]
    # Left alone: the clinic's own plan "Medicaid", on every office, never New York Medicaid.
    assert res["new_plans"] == ["Medicaid"]
    stored = _stored(db_session, seeded["org"].id)
    assert stored["Example ENT Providence"] == [("Medicaid", Status.accepted)]
    assert stored["Example Eye LA"] == [("Medicaid", Status.declined)]
    assert not any(plan != "Medicaid" for answers in stored.values() for plan, _ in answers)


def test_many_states_the_most_common_states_medicaid_for_all(client, db_session, seeded, towns):
    _us_list(db_session)
    _, res = _apply(client, _many(), lambda e: e["suggestions"][0]["value"])
    assert _medicaid(_)["suggestions"][0]["value"] == "state:NY"
    assert res["new_plans"] == ["New York Medicaid"]
    stored = _stored(db_session, seeded["org"].id)
    assert stored["Example ENT Providence"] == [("New York Medicaid", Status.accepted)]
    assert {plan for answers in stored.values() for plan, _ in answers} == {"New York Medicaid"}


def test_many_states_each_office_gets_its_own_states_plan(client, db_session, seeded, towns):
    _us_list(db_session)
    _, res = _apply(client, _many(), lambda e: "each")
    stored = _stored(db_session, seeded["org"].id)
    assert stored["Example Heart NY"] == [("New York Medicaid", Status.accepted)]
    assert stored["Example ENT Providence"] == [("Rhode Island Medicaid", Status.accepted)]
    assert stored["Example Foot Miami"] == [("Florida Medicaid", Status.accepted)]
    assert stored["Example No Street"] == [("Colorado Medicaid", Status.accepted)]
    # Every plan is that office's state's own line of the list: no office has another state's Medicaid.
    plans = {p.name: p for p in db_session.query(InsurancePlan).filter_by(org_id=seeded["org"].id)}
    used = {plan for answers in stored.values() for plan, _ in answers}
    assert len(used) == 11 and all(plans[name].insurance_node_id for name in used)
    assert sorted(res["new_plans"]) == sorted(used)


FLORIDA = ["name", "specialty", "town", "state", "phone", "insurer:Medicaid"]
FLORIDA_ROWS = [["Little Smiles Example", "Dentistry", "Miami", "FL", "305-555-0106", "Y"],
                ["Bay Skin Example", "Dermatology", "Tampa", "FL", "813-555-0107", "N"],
                ["Palm Eye Example", "Ophthalmology", "Ocala", "FL", "352-555-0108", "Y"],
                ["Northgate Foot Example", "Podiatry", "Valdosta", "GA", "229-555-0113", "Y"]]


def test_florida_with_one_georgia_office_is_asked_and_each_state_is_right(client, db_session, seeded, towns):
    _us_list(db_session)
    body = {"columns": FLORIDA, "rows": FLORIDA_ROWS}
    preview, _ = _apply(client, body, lambda e: "each")
    entry = _medicaid(preview)
    assert entry["states"] == ["FL", "GA"]
    assert [o["label"] for o in entry["suggestions"]] == ["Florida Medicaid for all", "Each office's own state"]
    stored = _stored(db_session, seeded["org"].id)
    assert stored["Northgate Foot Example"] == [("Georgia Medicaid", Status.accepted)]
    assert stored["Little Smiles Example"] == [("Florida Medicaid", Status.accepted)]
    assert stored["Bay Skin Example"] == [("Florida Medicaid", Status.declined)]


def test_a_one_state_list_is_unchanged(client, db_session, seeded, towns):
    _us_list(db_session)
    body = {"columns": FLORIDA, "rows": FLORIDA_ROWS[:3]}
    preview, res = _apply(client, body)
    entry = _medicaid(preview)
    assert entry["outcome"] == "standard" and entry["standard"] == "Florida Medicaid"
    assert "ask_state" not in entry and entry["states"] == ["FL"]
    assert res["new_plans"] == ["Florida Medicaid"]


@pytest.mark.parametrize("heading", ["Medicare", "Florida Medicaid", "Glimmer Example Health"])
def test_a_name_that_does_not_depend_on_the_state_behaves_as_before(client, db_session, seeded, towns, heading):
    _us_list(db_session)
    cols = [c if c != "insurer:Medicaid" else f"insurer:{heading}" for c in FLORIDA]
    res = client.post("/list-import/preview", json={"columns": cols, "rows": FLORIDA_ROWS}, headers=OWNER).json()
    entry = next(n for n in res["names"] if n["kind"] == "insurance")
    assert "ask_state" not in entry
    one = client.post("/list-import/preview", json={"columns": cols, "rows": FLORIDA_ROWS[:3]}, headers=OWNER).json()
    alone = next(n for n in one["names"] if n["kind"] == "insurance")
    assert (entry["outcome"], entry["standard"]) == (alone["outcome"], alone["standard"])


def test_an_insurers_lines_are_judged_against_the_states_of_its_rows(client, db_session, seeded, towns):
    _us_list(db_session)
    cols = [c if c != "insurer:Medicaid" else "insurer:Aetna" for c in FLORIDA]
    one = client.post("/list-import/preview", json={"columns": cols, "rows": FLORIDA_ROWS[:3]}, headers=OWNER).json()
    both = client.post("/list-import/preview", json={"columns": cols, "rows": FLORIDA_ROWS}, headers=OWNER).json()
    in_fl = {o["value"]: o["in_state"] for o in next(n for n in one["names"] if n["kind"] == "insurance")["suggestions"]}
    in_any = {o["value"]: o["in_state"] for o in next(n for n in both["names"] if n["kind"] == "insurance")["suggestions"]}
    assert set(in_fl) == set(in_any)
    # A line sold in Georgia but not Florida counts once a Georgia row uses the insurer.
    assert all(in_any[v] for v, sold in in_fl.items() if sold)


@pytest.mark.parametrize("heading", ["BCBS", "Blue Cross"])
def test_a_blue_plan_in_two_states_is_asked_too(client, db_session, seeded, towns, heading):
    _us_list(db_session)
    cols = [c if c != "insurer:Medicaid" else f"insurer:{heading}" for c in FLORIDA]
    res = client.post("/list-import/preview", json={"columns": cols, "rows": FLORIDA_ROWS}, headers=OWNER).json()
    entry = next(n for n in res["names"] if n["kind"] == "insurance")
    assert entry["outcome"] == "own" and entry["ask_state"] == 2
    assert entry["suggestions"][-1] == {"value": "each", "label": "Each office's own state"}



def test_a_blue_plan_for_each_office_is_its_states_blue_kept_as_a_plan_of_its_own(client, db_session, seeded, towns):
    _us_list(db_session)
    cols = [c if c != "insurer:Medicaid" else "insurer:BCBS" for c in FLORIDA]
    body = {"columns": cols, "rows": FLORIDA_ROWS}
    preview = client.post("/list-import/preview", json=body, headers=OWNER).json()
    entry = next(n for n in preview["names"] if n["kind"] == "insurance")
    assert entry["suggestions"][0]["label"] == "Florida Blue for all"
    answers = [{"kind": "insurance", "typed": "BCBS", "ref": entry["ref"], "choice": "each"}]
    res = client.post("/list-import/apply", json={**body, "answers": answers}, headers=OWNER).json()
    assert sorted(res["new_plans"]) == ["Anthem", "Florida Blue"]
    stored = _stored(db_session, seeded["org"].id)
    assert stored["Northgate Foot Example"] == [("Anthem", Status.accepted)]
    assert stored["Palm Eye Example"] == [("Florida Blue", Status.accepted)]
