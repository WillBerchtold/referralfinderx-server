"""A Master loads the clinic's own spreadsheet (app/list_load.py, app/routers/list_load.py).

The preview writes nothing and gives the counts the load gives; the load is Master only, own organization only, one
transaction with a snapshot first (Undo removes what it added) and one audit row of counts. Towns come from the loaded
geography and are never guessed; offices already there are never changed; a second press adds nothing.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from app import geo_reference, list_load, snapshots
from app.models import (ChangeRequest, InsurancePlan, Office, OfficeInsuranceStatus, Organization, Role, Snapshot,
                        Status, Town, UsageEvent, User)

from .conftest import auth_headers
from .geo_rows import load_geo
from .insurer_tree_fixture import seed_reference

OWNER = auth_headers("owner@example.org")
RI = sorted(g for g, t in geo_reference.reference().towns.items() if t["state"] == "RI")
HAMILTON_NJ = ["3402129310", "3400129280"]

COLUMNS = ["name", "specialty", "town", "state", "phone", "fax", "new patients", "children", "Spanish", "street",
           "postal code", "website", "insurer:Harbor Example Plan"]
ROWS = [
    ["Bayview Heart Example", "Cardiology", "Warwick", "RI", "401-555-0101", "401-555-0102", "Yes", "No", "",
     "10 Post Road", "02886", "bayview-heart.example", "Y"],
    ["Cove Skin Example", "Dermatology", "Providence", "RI", "401-555-0103", "", "no", "yes", "Y",
     "22 Hope Street", "2906", "", "N"],
    ["Lantern Eye Example", "Ophthalmology", "Apponaug", "RI", "401-555-0104", "", "", "", "",
     "", "", "", ""],
    ["Nowhere Clinic Example", "Urology", "Atlantis", "RI", "401-555-0105", "", "", "", "", "", "", "", ""],
    ["", "Urology", "Cranston", "RI", "401-555-0106", "", "", "", "", "", "", "", ""],
    ["Bayview Heart Example", "Cardiology", "Warwick", "RI", "401-555-0101", "", "", "", "", "", "", "", ""],
    ["Shore Feet Example", "Podiatry", "Hamilton", "NJ", "609-555-0107", "", "", "", "", "", "", "", ""],
]


def _body(columns=COLUMNS, rows=ROWS, **extra):
    return {"columns": columns, "rows": rows, **extra}


def _plan_choice(db, name="Harbor Example Plan"):
    plan = db.query(InsurancePlan).filter_by(name="Ashcombe Health").one()
    return [{"column": name, "plan_id": plan.id}]


@pytest.fixture()
def towns(db_session):
    load_geo(db_session, RI + HAMILTON_NJ)
    db_session.commit()


def _offices(db, org_id):
    return {o.provider_name: o for o in db.query(Office).filter_by(org_id=org_id)}


# ── 1. The routes: preview writes nothing, apply equals it, Master only ─────────────────────────────────────────

def test_preview_writes_nothing_and_apply_gives_its_counts(client, db_session, seeded, towns):
    org = seeded["org"]
    before = (db_session.query(Office).count(), db_session.query(Snapshot).count(),
              db_session.query(Town).count(), db_session.query(UsageEvent).count())
    body = _body(plans=_plan_choice(db_session))
    preview = client.post("/list-import/preview", json=body, headers=OWNER)
    assert preview.status_code == 200, preview.text
    p = preview.json()
    db_session.expire_all()
    assert (db_session.query(Office).count(), db_session.query(Snapshot).count(),
            db_session.query(Town).count(), db_session.query(UsageEvent).count()) == before
    assert p["applied"] is False
    assert (p["to_add"], p["already_there"], p["needs_look"]) == (3, 1, 3)
    applied = client.post("/list-import/apply", json=body, headers=OWNER).json()
    assert applied["applied"] is True and applied["added"] == 3
    for key in ("to_add", "already_there", "needs_look", "towns_added", "plans_added", "insurance_answers"):
        assert applied[key] == p[key], key
    assert [r["row"] for r in applied["adding"]] == [1, 2, 3]
    names = _offices(db_session, org.id)
    assert {"Bayview Heart Example", "Cove Skin Example", "Lantern Eye Example"} <= set(names)


@pytest.mark.parametrize("role", ["lite", "staff", "steward"])
def test_only_a_master_can_preview_or_load(client, db_session, seeded, towns, role):
    headers = auth_headers(f"{role}@example.org")
    for path in ("/list-import", "/list-import/preview", "/list-import/apply"):
        res = client.get(path, headers=headers) if path == "/list-import" else client.post(path, json=_body(
            plans=_plan_choice(db_session)), headers=headers)
        assert res.status_code == 403, (path, res.status_code)
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 2


def test_a_load_reaches_only_the_masters_own_organization(client, db_session, seeded, towns):
    org_a = seeded["org"]
    org_b = Organization(name="Second Example Clinic", slug="second-example-clinic")
    db_session.add(org_b)
    db_session.flush()
    db_session.add(User(org_id=org_b.id, username="b-owner", email="owner@second.example.org",
                        auth_email="owner@second.example.org", role=Role.owner))
    db_session.commit()
    a_first = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    assert a_first["added"] == 3
    # B's Master: A's offices are not "already there" for B, and B's plan choice cannot name A's plan.
    b_headers = auth_headers("owner@second.example.org")
    refused = client.post("/list-import/preview", json=_body(plans=_plan_choice(db_session)), headers=b_headers)
    assert refused.status_code == 409
    b = client.post("/list-import/apply", json=_body(COLUMNS[:-1], [r[:-1] for r in ROWS]), headers=b_headers).json()
    assert b["added"] == 3 and b["already_there"] == 1  # only its own repeated row
    assert len(_offices(db_session, org_b.id)) == 3
    assert len(_offices(db_session, org_a.id)) == 5
    state = client.get("/list-import", headers=b_headers).json()
    assert state["offices"] == 3 and state["states"] == ["RI"]


def test_the_core_organization_is_refused(client, db_session, seeded, towns):
    org = seeded["org"]
    org.kind = "core"
    db_session.commit()
    res = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER)
    assert res.status_code == 409
    assert db_session.query(Office).filter_by(org_id=org.id).count() == 2


# ── 1. Two presses, a repeat, two at once ─────────────────────────────────────────────────────────────────────

def test_a_second_press_or_the_same_file_again_adds_nothing(client, db_session, seeded, towns):
    body = _body(plans=_plan_choice(db_session))
    first = client.post("/list-import/apply", json=body, headers=OWNER).json()
    second = client.post("/list-import/apply", json=body, headers=OWNER).json()
    assert first["added"] == 3
    assert second["added"] == 0 and second["to_add"] == 0 and second["already_there"] == 4
    assert second["snapshot_id"] is None
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 5
    # Only the load that added anything wrote an audit row and a snapshot.
    assert db_session.query(UsageEvent).filter_by(event_type=list_load.LOAD_EVENT).count() == 1
    assert db_session.query(Snapshot).filter_by(action=snapshots.LIST_LOAD_ACTION).count() == 1


def test_the_list_lock_is_taken_before_the_directory_is_read(db_session, seeded, towns, monkeypatch):
    """Two loads at once queue on the clinic's list lock (Postgres: an advisory lock per clinic for the
    transaction), and each reads the directory only after taking it, so the second sees what the first added."""
    calls = []
    real_match = list_load.list_import_add.match
    monkeypatch.setattr(list_load, "_lock", lambda db, org_id: calls.append("lock"))
    monkeypatch.setattr(list_load.list_import_add, "match",
                        lambda *a, **k: (calls.append("match"), real_match(*a, **k))[1])
    list_load.load(db_session, seeded["users"]["owner"], COLUMNS[:-1], [r[:-1] for r in ROWS], apply=True)
    assert calls == ["lock", "match"]


def test_two_loads_at_once_add_each_office_once_sqlite(db_session, seeded, towns):
    """Two loads started together, each in its own session: one adds the offices, the other then finds them
    there (SQLite has one writer; Postgres queues them on the list lock)."""
    engine = db_session.get_bind()
    from sqlalchemy.orm import sessionmaker
    make = sessionmaker(bind=engine)
    owner_id = seeded["users"]["owner"].id
    results, errors = [], []
    start = threading.Barrier(2)

    def run():
        s = make()
        try:
            start.wait()
            user = s.get(User, owner_id)
            for _ in range(50):
                try:
                    results.append(list_load.load(s, user, COLUMNS[:-1], [r[:-1] for r in ROWS], apply=True).added)
                    return
                except Exception as exc:  # database is locked: the other load holds the one writer
                    if "locked" not in str(exc):
                        raise
                    time.sleep(0.05)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    assert sorted(results) == [0, 3]
    db_session.expire_all()
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 5


# ── 1. Undo ───────────────────────────────────────────────────────────────────────────────────────────────

def test_undo_removes_what_the_load_added_and_nothing_else(client, db_session, seeded, towns):
    org = seeded["org"]
    applied = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    snap = db_session.get(Snapshot, applied["snapshot_id"])
    assert snap.action == "clinic_list"
    assert snap.description == "Before adding 3 offices from a spreadsheet"
    res = client.post(f"/snapshots/{snap.id}/restore", headers=OWNER)
    assert res.status_code == 200, res.text
    db_session.expire_all()
    assert set(_offices(db_session, org.id)) == {"Dunholt Cardiology", "Rivenmoor Cardio"}
    assert db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="clinic_list").count() == 0


def test_undo_keeps_an_added_office_someone_has_changed_since(client, db_session, seeded, towns):
    org = seeded["org"]
    applied = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    office = _offices(db_session, org.id)["Cove Skin Example"]
    from datetime import datetime, timezone
    office.touched_at = datetime.now(timezone.utc)
    db_session.commit()
    client.post(f"/snapshots/{applied['snapshot_id']}/restore", headers=OWNER)
    db_session.expire_all()
    assert "Cove Skin Example" in _offices(db_session, org.id)
    assert "Bayview Heart Example" not in _offices(db_session, org.id)


# ── 1. The audit row ──────────────────────────────────────────────────────────────────────────────────────

def test_the_audit_row_holds_counts_only(client, db_session, seeded, towns):
    client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER)
    row = db_session.query(UsageEvent).filter_by(event_type="directory.list_loaded").one()
    said = json.dumps(row.details)
    assert row.details["to_add"] == 3 and row.details["needs_look"] == 3
    for value in ("Bayview", "Warwick", "401-555", "Harbor", "Atlantis"):
        assert value not in said


# ── 4. State and towns ────────────────────────────────────────────────────────────────────────────────────

def test_towns_come_from_the_geography_and_are_never_guessed(client, db_session, seeded, towns):
    res = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    look = {r["row"]: r["reason"] for r in res["look"]}
    assert look[4] == "The town was not found in Rhode Island. Check its spelling."
    assert look[5] == "No office name."
    # Two towns of New Jersey are called Hamilton.
    assert look[7].startswith("More than one town in New Jersey has this name.")
    assert res["already"] == [{"row": 6, "name": "Bayview Heart Example",
                               "reason": "Same office as row 1 of this spreadsheet."}]
    org = seeded["org"]
    offices = _offices(db_session, org.id)
    warwick = db_session.get(Town, offices["Bayview Heart Example"].town_id)
    assert (warwick.name, warwick.state, warwick.geoid) == ("Warwick", "RI", "4400374300")
    # An other name files the office in its town, under the other name.
    lantern = offices["Lantern Eye Example"]
    assert lantern.town_id == warwick.id
    assert lantern.place_alias_id == "4400374300:apponaug"
    assert lantern.location == "Apponaug (Warwick)"
    assert res["towns_added"] == 2  # Warwick and Providence


def test_a_town_written_with_its_county_or_by_an_other_name_is_found(client, db_session, seeded, towns):
    cols = ["name", "town", "state"]
    rows = [["Mercer Feet Example", "Hamilton, Mercer County", "NJ"], ["Kingston Ears Example", "Wakefield", "RI"],
            ["Plain Lungs Example", "Jamaica Plain (Boston)", "MA"], ["Town Of Example", "City of Warwick", "RI"]]
    load_geo(db_session, ["2502507000"])
    db_session.commit()
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    assert res["look"] == [] and res["added"] == 4
    offices = _offices(db_session, seeded["org"].id)
    assert db_session.get(Town, offices["Mercer Feet Example"].town_id).geoid == "3402129310"
    assert offices["Kingston Ears Example"].location == "Wakefield (South Kingstown)"
    assert offices["Plain Lungs Example"].place_alias_id == "2502507000:jamaica-plain"
    assert offices["Town Of Example"].location == "Warwick"


def test_no_state_column_takes_the_state_asked_once(client, db_session, seeded, towns):
    cols = ["name", "town", "phone"]
    rows = [["Harbor Lung Example", "Cranston", "401-555-0110"], ["Mill Ears Example", "Pawtucket, RI", "401-555-0111"]]
    without = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    assert without["to_add"] == 1 and without["look"] == [
        {"row": 1, "reason": "No state. Add a state column, or choose the state for rows without one."}]
    asked = client.post("/list-import/apply", json=_body(cols, rows, state="RI"), headers=OWNER).json()
    assert asked["added"] == 2
    unknown = client.post("/list-import/preview", json=_body(cols, rows, state="Atlantis"), headers=OWNER)
    assert unknown.status_code == 422


def test_without_the_town_list_every_town_needs_a_look(client, db_session, seeded):
    res = client.post("/list-import/preview", json=_body(COLUMNS[:-1], [r[:-1] for r in ROWS]), headers=OWNER).json()
    assert res["towns_loaded"] is False and res["to_add"] == 0
    assert client.get("/list-import", headers=OWNER).json()["towns_loaded"] is False


# ── 5. Values kept ────────────────────────────────────────────────────────────────────────────────────────

def test_answers_are_kept_as_the_list_gives_them(client, db_session, seeded, towns):
    client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER)
    offices = _offices(db_session, seeded["org"].id)
    heart, skin, eye = offices["Bayview Heart Example"], offices["Cove Skin Example"], offices["Lantern Eye Example"]
    assert (heart.new_patients, heart.pedi, heart.spanish) == (Status.accepted, Status.declined, Status.unknown)
    assert (skin.new_patients, skin.pedi, skin.spanish) == (Status.declined, Status.accepted, Status.accepted)
    assert (eye.new_patients, eye.pedi, eye.spanish) == (Status.unknown, Status.unknown, Status.unknown)
    assert heart.postal_code == "02886" and heart.website == "https://bayview-heart.example"
    assert skin.postal_code == ""  # "2906" is not a ZIP code: left blank, and said
    plan = db_session.query(InsurancePlan).filter_by(name="Ashcombe Health").one()
    answers = {(a.office_id, a.status) for a in db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan.id)}
    assert (heart.id, Status.accepted) in answers and (skin.id, Status.declined) in answers
    assert not any(oid == eye.id for oid, _ in answers)


def test_status_words(db_session):
    for word in ("Yes", "y", "TRUE", "accepting", "X"):
        assert list_load.status_of(word) is Status.accepted
    for word in ("No", "n", "false", "Not accepting", "closed"):
        assert list_load.status_of(word) is Status.declined
    for word in ("", "?", "call first", "maybe"):
        assert list_load.status_of(word) is Status.unknown


def test_an_insurance_column_can_add_a_line_of_the_insurance_list(client, db_session, seeded, towns):
    seed_reference(db_session)
    body = _body(plans=[{"column": "Harbor Example Plan", "ref_id": "bramblecote-health-plan.commercial"}])
    res = client.post("/list-import/apply", json=body, headers=OWNER).json()
    assert res["plans_added"] == 1 and res["insurance_answers"] == 2
    plan = db_session.query(InsurancePlan).filter_by(insurance_node_id="bramblecote-health-plan.commercial").one()
    assert plan.org_id == seeded["org"].id


def test_insurance_choices_are_checked(client, db_session, seeded, towns):
    missing = client.post("/list-import/preview", json=_body(), headers=OWNER)
    assert missing.status_code == 422 and missing.json()["detail"]["code"] == "plan_missing"
    cols = COLUMNS + ["insurer:Second Example Plan"]
    rows = [r + [""] for r in ROWS]
    choice = _plan_choice(db_session) + _plan_choice(db_session, "Second Example Plan")
    twice = client.post("/list-import/preview", json=_body(cols, rows, plans=choice), headers=OWNER)
    assert twice.status_code == 422 and twice.json()["detail"]["code"] == "plan_twice"
    gone = client.post("/list-import/preview", json=_body(plans=[{"column": "Harbor Example Plan", "plan_id": 99999}]),
                       headers=OWNER)
    assert gone.status_code == 409


def test_offices_already_there_are_never_changed(client, db_session, seeded, towns):
    org = seeded["org"]
    existing = Office(org_id=org.id, provider_name="Bayview Heart Example", specialty="Cardiology",
                      location="Warwick", phone="401-555-0199", new_patients=Status.declined, pedi=Status.unknown,
                      spanish=Status.unknown, notes="", is_closed=False)
    db_session.add(existing)
    db_session.commit()
    res = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    assert {"row": 1, "name": "Bayview Heart Example",
            "reason": list_load.ALREADY_HERE} in res["already"]
    db_session.refresh(existing)
    assert (existing.phone, existing.new_patients) == ("401-555-0199", Status.declined)
    assert db_session.query(OfficeInsuranceStatus).filter_by(office_id=existing.id).count() == 0


# ── 7. Patient information ───────────────────────────────────────────────────────────────────────────────

SYNTHETIC_SSN = "SYNTHETIC 000-12-3456"


@pytest.mark.parametrize("column", [c for c in COLUMNS if not c.startswith("insurer:")])
def test_patient_information_in_any_column_refuses_the_list_by_row(client, db_session, seeded, towns, column):
    rows = [list(r) for r in ROWS]
    rows[2][COLUMNS.index(column)] = f"DOB: 01/02/1990 {SYNTHETIC_SSN}"
    for path in ("/list-import/preview", "/list-import/apply"):
        res = client.post(path, json=_body(rows=rows, plans=_plan_choice(db_session)), headers=OWNER)
        assert res.status_code == 422, (column, res.text)
        detail = res.json()["detail"]
        assert detail["row"] == 3
        assert "000-12-3456" not in res.text and "01/02/1990" not in res.text
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 2


def test_patient_information_in_an_insurance_column_name_is_refused_by_column(client, db_session, seeded, towns):
    cols = COLUMNS[:-1] + [f"insurer:MRN: {SYNTHETIC_SSN}"]
    res = client.post("/list-import/preview", json=_body(cols, plans=[{"column": cols[-1][8:], "plan_id": 1}]),
                      headers=OWNER)
    assert res.status_code == 422
    assert "000-12-3456" not in res.text


def test_a_notes_column_is_refused_with_its_sentence(client, db_session, seeded, towns):
    res = client.post("/list-import/preview", json=_body(["name", "town", "Notes"], [["A Example", "Cranston", "x"]]),
                      headers=OWNER)
    assert res.status_code == 422
    assert res.json()["detail"]["message"].startswith("Their list has a notes column.")


# ── Formula-like cells, a 5,000-row list ─────────────────────────────────────────────────────────────────

def test_a_formula_like_cell_is_kept_as_text_never_worked_out(client, db_session, seeded, towns):
    rows = [["=1+1", "Cranston", "RI", "401-555-0120"]]
    res = client.post("/list-import/apply", json=_body(["name", "town", "state", "phone"], rows), headers=OWNER).json()
    assert res["added"] == 1
    assert "=1+1" in _offices(db_session, seeded["org"].id)


def test_a_5000_row_list_loads_in_one_go(client, db_session, seeded, towns):
    towns_ri = ["Warwick", "Providence", "Cranston", "Pawtucket", "Newport", "Westerly", "Bristol", "Lincoln"]
    rows = [[f"Example Practice {i:04d}", "Family Medicine", towns_ri[i % 8], "RI", f"401-555-{i % 10000:04d}",
             "02886" if i % 2 else "", "Yes" if i % 3 else "No"] for i in range(5000)]
    cols = ["name", "specialty", "town", "state", "phone", "postal code", "new patients"]
    body = _body(cols, rows)
    assert len(json.dumps(body)) < 1_000_000
    started = time.monotonic()
    res = client.post("/list-import/apply", json=body, headers=OWNER)
    assert res.status_code == 200, res.text[:300]
    assert res.json()["added"] == 5000
    assert time.monotonic() - started < 120
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 5002
    over = client.post("/list-import/preview", json=_body(cols, rows + [rows[0]]), headers=OWNER)
    assert over.status_code == 422
