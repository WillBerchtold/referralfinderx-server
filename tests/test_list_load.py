"""A Master loads the clinic's own spreadsheet (app/list_load.py, app/routers/list_load.py).

The preview writes nothing and gives the counts the load gives; the load is Master only, own organization only, one
transaction with a snapshot first (Undo removes what it added) and one audit row of counts. The spreadsheet's own
values define the clinic's lists: a town the geography names is linked and shown by its standard name, any other is
kept as typed (a name several towns share, or a close spelling, only when the person accepts it); a specialty the
vocabulary knows by another spelling takes its name, any other is kept; an insurance heading the insurance list
knows is a plan linked to that line, any other the clinic's own plan. Offices already there are never changed; a second press adds nothing.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from app import geo_reference, list_load, snapshots
from app.models import (
    ChangeRequest,
    InsurancePlan,
    Office,
    OfficeInsuranceStatus,
    Organization,
    Role,
    Snapshot,
    Status,
    Town,
    UsageEvent,
    User,
)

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
    assert (p["to_add"], p["already_there"], p["needs_look"]) == (5, 1, 1)
    applied = client.post("/list-import/apply", json=body, headers=OWNER).json()
    assert applied["applied"] is True and applied["added"] == 5
    for key in ("to_add", "already_there", "needs_look", "towns_added", "plans_added", "insurance_answers"):
        assert applied[key] == p[key], key
    assert [r["row"] for r in applied["adding"]] == [1, 2, 3, 4, 7]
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
    assert a_first["added"] == 5
    # B's Master: A's offices are not "already there" for B, and B's plan choice cannot name A's plan.
    b_headers = auth_headers("owner@second.example.org")
    refused = client.post("/list-import/preview", json=_body(plans=_plan_choice(db_session)), headers=b_headers)
    assert refused.status_code == 409
    b = client.post("/list-import/apply", json=_body(COLUMNS[:-1], [r[:-1] for r in ROWS]), headers=b_headers).json()
    assert b["added"] == 5 and b["already_there"] == 1  # only its own repeated row
    assert len(_offices(db_session, org_b.id)) == 5
    assert len(_offices(db_session, org_a.id)) == 7
    state = client.get("/list-import", headers=b_headers).json()
    assert state["offices"] == 5 and state["states"] == ["NJ", "RI"]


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
    assert first["added"] == 5
    assert second["added"] == 0 and second["to_add"] == 0 and second["already_there"] == 6
    assert second["snapshot_id"] is None
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 7
    # Only the load that added anything wrote an audit row and a snapshot.
    assert db_session.query(UsageEvent).filter_by(event_type=list_load.LOAD_EVENT).count() == 1
    assert db_session.query(Snapshot).filter_by(action=snapshots.LIST_LOAD_ACTION).count() == 1


def test_the_list_lock_is_taken_before_the_directory_is_read(db_session, seeded, towns, monkeypatch):
    """Two loads at once queue on the clinic's list lock (Postgres: an advisory lock per clinic for the
    transaction), and each reads the directory only after taking it, so the second sees what the first added."""
    calls = []
    real = list_load._directory_offices
    monkeypatch.setattr(list_load, "_lock", lambda db, org_id: calls.append("lock"))
    monkeypatch.setattr(list_load, "_directory_offices", lambda *a, **k: (calls.append("read"), real(*a, **k))[1])
    list_load.load(db_session, seeded["users"]["owner"], COLUMNS[:-1], [r[:-1] for r in ROWS], apply=True)
    assert calls == ["lock", "read"]


def test_the_review_takes_no_lock_and_writes_nothing(db_session, seeded, towns, monkeypatch):
    """The review (preview) reads only: it never takes the clinic's list lock, which on SQLite is the database's
    one writer, so a long review never holds up another clinic's saves. The load reads everything again under it."""
    calls = []
    monkeypatch.setattr(list_load, "_lock", lambda db, org_id: calls.append("lock"))
    writes = []
    from sqlalchemy import event

    engine = db_session.get_bind()

    def watch(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(statement.split()[0])

    event.listen(engine, "before_cursor_execute", watch)
    try:
        report = list_load.load(db_session, seeded["users"]["owner"], COLUMNS[:-1], [r[:-1] for r in ROWS],
                                apply=False)
    finally:
        event.remove(engine, "before_cursor_execute", watch)
    assert calls == [] and writes == []
    assert report.to_add and report.towns_added >= 0 and not report.applied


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
    assert sorted(results) == [0, 5]
    db_session.expire_all()
    assert db_session.query(Office).filter_by(org_id=seeded["org"].id).count() == 7


# ── 1. Undo ───────────────────────────────────────────────────────────────────────────────────────────────

def test_undo_removes_what_the_load_added_and_nothing_else(client, db_session, seeded, towns):
    org = seeded["org"]
    applied = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    snap = db_session.get(Snapshot, applied["snapshot_id"])
    assert snap.action == "clinic_list"
    assert snap.description == "Before adding 5 offices from a spreadsheet"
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
    assert row.details["to_add"] == 5 and row.details["needs_look"] == 1
    for value in ("Bayview", "Warwick", "401-555", "Harbor", "Atlantis"):
        assert value not in said


# ── 4. State and towns ────────────────────────────────────────────────────────────────────────────────────

def test_towns_link_to_the_geography_or_are_kept_as_typed_never_guessed(client, db_session, seeded, towns):
    res = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    assert res["look"] == [{"row": 5, "reason": "No office name."}]
    assert res["already"] == [{"row": 6, "name": "Bayview Heart Example",
                               "reason": list_load.SAME_AS_ROW.format(row=1)}]
    org = seeded["org"]
    offices = _offices(db_session, org.id)
    warwick = db_session.get(Town, offices["Bayview Heart Example"].town_id)
    assert (warwick.name, warwick.state, warwick.geoid) == ("Warwick", "RI", "4400374300")
    # An other name files the office in its town, under the other name.
    lantern = offices["Lantern Eye Example"]
    assert lantern.town_id == warwick.id
    assert lantern.place_alias_id == "4400374300:apponaug"
    assert lantern.location == "Apponaug (Warwick)"
    # Not in the geography: the clinic's own town, as typed, never a guess.
    atlantis = db_session.get(Town, offices["Nowhere Clinic Example"].town_id)
    assert (atlantis.name, atlantis.state, atlantis.geoid) == ("Atlantis", "RI", None)
    # Two towns of New Jersey are called Hamilton: offered, never picked; left alone, kept as typed.
    hamilton = db_session.get(Town, offices["Shore Feet Example"].town_id)
    assert (hamilton.name, hamilton.geoid) == ("Hamilton", None)
    shown = {(n["kind"], n["typed"]): n for n in res["names"]}
    assert shown[("town", "Hamilton")]["outcome"] == "suggest"
    assert sorted(o["value"] for o in shown[("town", "Hamilton")]["suggestions"]) == sorted(HAMILTON_NJ)
    assert shown[("town", "Atlantis")]["outcome"] == "own"
    assert shown[("town", "Apponaug")] == {
        "kind": "town", "typed": "Apponaug", "state": "RI", "offices": 1, "outcome": "standard",
        "standard": "Apponaug (Warwick)", "suggestions": [], "chosen": None, "ref": '["town", "RI", "apponaug"]'}
    assert ("town", "Warwick") not in shown  # already its standard name
    assert res["towns_added"] == 4  # Warwick, Providence, Atlantis, Hamilton


def test_an_answer_covers_every_row_with_that_value(client, db_session, seeded, towns):
    cols = ["name", "town", "state", "specialty"]
    rows = [["Shore Feet Example", "Hamilton", "NJ", "Podiatry"], ["Shore Hands Example", "hamilton", "NJ", "PT"],
            ["Bay Lungs Example", "warwick", "RI", "Cardiolgy"], ["Bay Ears Example", "Warwick", "RI", "PT"]]
    first = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    shown = {(n["kind"], n["typed"].casefold()): n for n in first["names"]}
    assert shown[("town", "hamilton")]["offices"] == 2
    assert shown[("town", "warwick")]["standard"] == "Warwick"
    assert shown[("specialty", "pt")] | {} == {**shown[("specialty", "pt")], "outcome": "standard",
                                               "standard": "Physical Therapy", "offices": 2}
    assert shown[("specialty", "cardiolgy")]["outcome"] == "suggest"
    assert {"value": "Cardiology", "label": "Cardiology"} in shown[("specialty", "cardiolgy")]["suggestions"]
    answers = [{"kind": "town", "typed": "Hamilton", "state": "NJ", "choice": HAMILTON_NJ[0]},
               {"kind": "town", "typed": "warwick", "state": "RI", "choice": "keep"},
               {"kind": "specialty", "typed": "Cardiolgy", "choice": "Cardiology"}]
    res = client.post("/list-import/apply", json=_body(cols, rows, answers=answers), headers=OWNER).json()
    assert res["added"] == 4
    offices = _offices(db_session, seeded["org"].id)
    feet, hands = offices["Shore Feet Example"], offices["Shore Hands Example"]
    assert feet.town_id == hands.town_id and db_session.get(Town, feet.town_id).geoid == HAMILTON_NJ[0]
    assert offices["Bay Lungs Example"].specialty == "Cardiology"
    assert hands.specialty == "Physical Therapy"
    # "Keep my spelling": the town as typed, the clinic's own.
    kept = db_session.get(Town, offices["Bay Lungs Example"].town_id)
    assert (kept.name, kept.geoid) == ("warwick", None)
    # An answer that is not one of the suggestions is not applied.
    bad = client.post("/list-import/preview", json=_body(cols, rows, answers=[
        {"kind": "specialty", "typed": "Cardiolgy", "choice": "Dermatology"}]), headers=OWNER).json()
    assert {(n["typed"], n["chosen"]) for n in bad["names"] if n["kind"] == "specialty"} >= {("Cardiolgy", None)}


def test_a_state_with_no_geography_keeps_every_town_as_typed(client, db_session, seeded, towns):
    """A clinic in a state the town list holds nothing for: every town is its own, nothing needs a look."""
    cols = ["name", "specialty", "town", "state", "phone"]
    rows = [["Prairie Heart Example", "Cardiology", "Cheyenne", "WY", "307-555-0101"],
            ["Prairie Skin Example", "Dermatology", "cheyenne", "Wyoming", "307-555-0102"],
            ["Prairie Eye Example", "Ophthalmology", "Laramie, WY", "", "307-555-0103"],
            ["Prairie Desk Example", "Family Medicine", "", "WY", "307-555-0104"]]
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    assert res["look"] == [] and res["added"] == 4
    offices = _offices(db_session, seeded["org"].id)
    heart, skin = offices["Prairie Heart Example"], offices["Prairie Skin Example"]
    assert heart.town_id == skin.town_id  # one town for two spellings clearly the same
    cheyenne = db_session.get(Town, heart.town_id)
    assert (cheyenne.name, cheyenne.state, cheyenne.geoid) == ("Cheyenne", "WY", None)
    assert db_session.get(Town, offices["Prairie Eye Example"].town_id).name == "Laramie"
    # No town at all: added without one, as an office added by hand may be.
    desk = offices["Prairie Desk Example"]
    assert desk.town_id is None and desk.location == ""
    assert res["no_town"] == [4]
    assert {n["outcome"] for n in res["names"] if n["kind"] == "town"} == {"own"}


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
    # The geography holds Jamaica Plain under two other names with the same card ("JP" too): either is the place.
    assert offices["Plain Lungs Example"].place_alias_id in ("2502507000:jamaica-plain", "2502507000:jp")
    assert offices["Town Of Example"].location == "Warwick"


def test_no_state_column_takes_the_state_asked_once(client, db_session, seeded, towns):
    cols = ["name", "town", "phone"]
    rows = [["Harbor Lung Example", "Cranston", "401-555-0110"], ["Mill Ears Example", "Pawtucket, RI", "401-555-0111"]]
    without = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    assert without["to_add"] == 1 and without["look"] == [{"row": 1, "reason": list_load.NO_STATE}]
    asked = client.post("/list-import/apply", json=_body(cols, rows, state="RI"), headers=OWNER).json()
    assert asked["added"] == 2
    unknown = client.post("/list-import/preview", json=_body(cols, rows, state="Atlantis"), headers=OWNER)
    assert unknown.status_code == 422


def test_a_first_load_into_an_empty_directory_with_nothing_of_ours_matching(client, db_session, seeded):
    """No town list loaded, no shipped insurance list, specialties and towns the server has never heard of: every
    row with a name is added, its values kept as typed and the clinic's lists made from them."""
    org = seeded["org"]
    db_session.query(OfficeInsuranceStatus).delete()
    db_session.query(Office).filter_by(org_id=org.id).delete()
    db_session.query(InsurancePlan).filter_by(org_id=org.id).delete()
    db_session.commit()
    cols = ["name", "specialty", "subspecialty", "town", "state", "phone", "insurer:Glimmer Health",
            "insurer:Tarn Mutual"]
    rows = [["Quill Sleep Example", "Sleepwork", "Night Studies", "Brindle Hollow", "RI", "401-555-0130", "Y", "N"],
            ["Quill Feet Example", "Footcraft", "", "Brindle Hollow", "RI", "401-555-0131", "N", ""],
            ["Quill Lungs Example", "Breathing Care", "", "Marrow Glen", "RI", "401-555-0132", "", "Y"]]
    preview = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    assert preview["towns_loaded"] is False
    assert (preview["to_add"], preview["already_there"], preview["needs_look"]) == (3, 0, 0)
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    assert res["added"] == 3 and res["towns_added"] == 2 and res["plans_added"] == 2
    assert res["new_plans"] == ["Glimmer Health", "Tarn Mutual"]
    offices = _offices(db_session, org.id)
    assert offices["Quill Sleep Example"].specialty == "Sleepwork"
    assert offices["Quill Sleep Example"].subspecialty == "Night Studies"
    plans = {p.name: p for p in db_session.query(InsurancePlan).filter_by(org_id=org.id)}
    assert set(plans) == {"Glimmer Health", "Tarn Mutual"}
    assert all(p.insurance_node_id is None and not p.hidden for p in plans.values())
    statuses = {(a.office_id, a.plan_id): a.status for a in db_session.query(OfficeInsuranceStatus)}
    assert statuses[(offices["Quill Sleep Example"].id, plans["Glimmer Health"].id)] is Status.accepted
    assert statuses[(offices["Quill Feet Example"].id, plans["Glimmer Health"].id)] is Status.declined
    assert (offices["Quill Feet Example"].id, plans["Tarn Mutual"].id) not in statuses  # blank: no answer
    assert {n["outcome"] for n in res["names"]} == {"own"}
    # The clinic's own plan reads like any other.
    listed = client.get("/catalog/insurance-plans", headers=OWNER).json()
    assert {"Glimmer Health", "Tarn Mutual"} <= {p["name"] for p in listed}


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


def test_each_insurance_column_is_the_clinics_own_plan_by_default(client, db_session, seeded, towns):
    res = client.post("/list-import/apply", json=_body(), headers=OWNER).json()
    plan = db_session.query(InsurancePlan).filter_by(org_id=seeded["org"].id, name="Harbor Example Plan").one()
    assert plan.insurance_node_id is None
    assert res["plans_added"] == 1 and res["insurance_answers"] == 2
    # A plan of that name already there (any case) is the one used, never a second.
    again = client.post("/list-import/apply", json=_body(
        ["name", "town", "state", "insurer:harbor example plan"], [["Tidal Example", "Cranston", "RI", "Y"]]),
        headers=OWNER).json()
    assert again["plans_added"] == 0
    assert db_session.query(InsurancePlan).filter_by(org_id=seeded["org"].id).filter(
        InsurancePlan.name.ilike("harbor example plan")).count() == 1


def test_an_insurer_column_said_to_cover_several_lines_answers_each(client, db_session, seeded, towns):
    cols = ["name", "town", "state", "insurer:Aetna Example", "insurer:Plainfield Example"]
    rows = [["Lines Example Office", "Cranston", "RI", "Y", "N"]]
    plans = [{"column": "Aetna Example", "lines": ["medicaid", "commercial"]}, {"column": "Plainfield Example"}]
    res = client.post("/list-import/apply", json=_body(cols, rows, plans=plans), headers=OWNER).json()
    assert sorted(res["new_plans"]) == ["Aetna Example Commercial", "Aetna Example Medicaid", "Plainfield Example"]
    assert res["insurance_answers"] == 3
    office = _offices(db_session, seeded["org"].id)["Lines Example Office"]
    by_name = {a.plan.name: a.status for a in db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id)}
    assert by_name == {"Aetna Example Commercial": Status.accepted, "Aetna Example Medicaid": Status.accepted,
                       "Plainfield Example": Status.declined}


def test_insurance_choices_are_checked(client, db_session, seeded, towns):
    cols = COLUMNS + ["insurer:Second Example Plan"]
    rows = [r + [""] for r in ROWS]
    choice = _plan_choice(db_session) + _plan_choice(db_session, "Second Example Plan")
    twice = client.post("/list-import/preview", json=_body(cols, rows, plans=choice), headers=OWNER)
    # Two columns matched to one plan are said and combined, never refused.
    assert twice.status_code == 200 and twice.json()["combined"] == [
        {"plan": "Ashcombe Health", "columns": ["Harbor Example Plan", "Second Example Plan"]}]
    gone = client.post("/list-import/preview", json=_body(plans=[{"column": "Harbor Example Plan", "plan_id": 99999}]),
                       headers=OWNER)
    assert gone.status_code == 409


def test_offices_already_there_are_never_changed(client, db_session, seeded, towns):
    org = seeded["org"]
    existing = Office(org_id=org.id, provider_name="Bayview Heart Example", specialty="Cardiology",
                      location="Warwick", phone="401-555-0101", new_patients=Status.declined, pedi=Status.unknown,
                      spanish=Status.unknown, notes="", is_closed=False)
    db_session.add(existing)
    db_session.commit()
    res = client.post("/list-import/apply", json=_body(plans=_plan_choice(db_session)), headers=OWNER).json()
    assert {"row": 1, "name": "Bayview Heart Example",
            "reason": list_load.ALREADY_HERE} in res["already"]
    db_session.refresh(existing)
    assert (existing.phone, existing.new_patients) == ("401-555-0101", Status.declined)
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


# ---------------------------------------------------------------------------
# Tags and county.
# ---------------------------------------------------------------------------

def test_a_tags_column_splits_on_semicolons_and_commas_and_reads_each_like_a_specialty(
        client, db_session, seeded, towns):
    cols = ["name", "specialty", "town", "state", "tags"]
    rows = [["Bay Sleep Example", "Pulmonology", "Warwick", "RI", "sleep study; Vasectomy, Night owl clinic"],
            ["Bay Skin Example", "Dermatology", "Warwick", "RI", "Mohs surgery;Acupunture"]]
    first = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    shown = {(n["kind"], n["typed"]): n for n in first["names"]}
    assert (shown[("tag", "sleep study")]["outcome"], shown[("tag", "sleep study")]["standard"]) == (
        "standard", "Sleep Study")
    assert shown[("tag", "Night owl clinic")]["outcome"] == "own"
    assert shown[("tag", "Acupunture")]["outcome"] == "suggest"
    assert {"value": "Acupuncture", "label": "Acupuncture"} in shown[("tag", "Acupunture")]["suggestions"]
    assert ("tag", "Vasectomy") not in shown and ("tag", "Mohs surgery") in shown  # a new spelling is shown
    res = client.post("/list-import/apply", json=_body(cols, rows, answers=[
        {"kind": "tag", "typed": "Acupunture", "choice": "Acupuncture"}]), headers=OWNER).json()
    assert res.get("added") == 2, res
    offices = _offices(db_session, seeded["org"].id)
    # Kept as the office editor keeps them: one text, the standard names, a clinic's own tag as typed.
    assert offices["Bay Sleep Example"].subspecialty == "Sleep Study, Vasectomy, Night owl clinic"
    assert offices["Bay Skin Example"].subspecialty == "Mohs Surgery, Acupuncture"


def test_tags_join_the_subspecialty_cell_each_once(client, db_session, seeded, towns):
    cols = ["name", "town", "state", "subspecialty", "tags"]
    rows = [["Bay Heart Example", "Warwick", "RI", "Sleep Medicine", "sleep medicine; Sleep study"]]
    client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER)
    office = _offices(db_session, seeded["org"].id)["Bay Heart Example"]
    assert office.subspecialty == "Sleep Medicine, Sleep Study"


def test_a_tags_cell_may_be_longer_than_other_cells(client, seeded, towns):
    long_tags = "; ".join(f"Example tag {i}" for i in range(25))
    assert 200 < len(long_tags) <= 400
    ok = client.post("/list-import/preview", json=_body(["name", "town", "state", "tags"],
                                                        [["Bay Example", "Warwick", "RI", long_tags]]), headers=OWNER)
    assert ok.status_code == 200
    too_long = client.post("/list-import/preview", json=_body(["name", "town", "state", "tags"],
                                                              [["Bay Example", "Warwick", "RI", "x" * 401]]),
                           headers=OWNER)
    assert too_long.status_code == 422 and "400" in too_long.json()["detail"]["message"]


def test_tags_and_subspecialty_never_pass_the_editors_cap(client, db_session, seeded, towns):
    """The tags cell is kept with the subspecialty in one text, the one the office editor saves (at most
    MAX_SUBSPECIALTY characters): a row whose two together pass it needs a look, so no office is added that a
    later save in the editor would refuse."""
    from app.schemas import MAX_SUBSPECIALTY

    sub = "; ".join(f"Example part {i}" for i in range(12))
    tags = "; ".join(f"Example tag {i}" for i in range(20))
    assert len(sub) <= 200 and len(tags) <= 400 and len(sub) + len(tags) > MAX_SUBSPECIALTY
    res = client.post("/list-import/apply", json=_body(["name", "town", "state", "subspecialty", "tags"],
                                                      [["Bay Example", "Warwick", "RI", sub, tags]]),
                      headers=OWNER).json()
    assert res["added"] == 0 and res["look"] == [{"row": 1, "reason": list_load.TAGS_TOO_LONG}]
    short = client.post("/list-import/apply", json=_body(["name", "town", "state", "tags"],
                                                        [["Bay Example", "Warwick", "RI", tags]]),
                        headers=OWNER).json()
    office = _offices(db_session, seeded["org"].id)["Bay Example"]
    assert short["added"] == 1 and len(office.subspecialty) <= MAX_SUBSPECIALTY


def test_a_county_column_settles_a_town_two_places_share(client, db_session, seeded, towns):
    cols = ["name", "town", "county", "state"]
    rows = [["Shore Feet Example", "Hamilton", "Mercer County", "NJ"],
            ["Shore Hands Example", "Hamilton", "atlantic", "NJ"],
            ["Shore Eyes Example", "Hamilton", "", "NJ"]]
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    assert res.get("added") == 3, res
    offices = _offices(db_session, seeded["org"].id)
    geoids = {n: db_session.get(Town, offices[n].town_id).geoid for n in offices if n.startswith("Shore ")}
    assert geoids["Shore Feet Example"] == "3402129310"   # Hamilton, Mercer County
    assert geoids["Shore Hands Example"] == "3400129280"  # Hamilton, Atlantic County
    assert geoids["Shore Eyes Example"] is None          # no county: offered, kept as typed
    shown = [n for n in res["names"] if n["kind"] == "town"]
    # Each county-settled Hamilton is a value of its own, shown with the town it is; the one with no county is
    # offered.
    assert sorted((n["outcome"], n["standard"]) for n in shown) == [
        ("standard", "Hamilton, Atlantic County"), ("standard", "Hamilton, Mercer County"),
        ("suggest", None)]


def test_a_county_that_settles_nothing_changes_nothing(client, db_session, seeded, towns):
    cols = ["name", "town", "county", "state"]
    rows = [["Shore Feet Example", "Hamilton", "Nowhere County", "NJ"],
            ["Bay Heart Example", "Warwick", "Kent County", "RI"]]
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    assert res["added"] == 2
    offices = _offices(db_session, seeded["org"].id)
    assert db_session.get(Town, offices["Shore Feet Example"].town_id).geoid is None
    assert db_session.get(Town, offices["Bay Heart Example"].town_id).geoid == "4400374300"


def test_a_clinics_own_town_keeps_its_county(client, db_session, seeded, towns):
    cols = ["name", "town", "county", "state"]
    rows = [["Prairie Heart Example", "Cheyenne", "Laramie County", "WY"],
            ["Prairie Skin Example", "Cheyenne", "", "WY"]]
    client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER)
    offices = _offices(db_session, seeded["org"].id)
    town = db_session.get(Town, offices["Prairie Heart Example"].town_id)
    assert (town.name, town.county, town.geoid) == ("Cheyenne", "Laramie County", None)
    assert offices["Prairie Skin Example"].town_id == town.id


def test_with_linked_saves_the_tags_are_linked_as_the_office_editor_links_them(client, db_session, seeded, towns):
    from app.models import OfficeSubspecialty, OfficeTag, Subspecialty, Tag

    org = db_session.get(Organization, seeded["org"].id)
    org.specialty_links = True
    db_session.commit()
    cols = ["name", "specialty", "town", "state", "tags"]
    rows = [["Bay Sleep Example", "Pulmonology", "Warwick", "RI", "Sleep Medicine; sleep study; Night owl clinic"]]
    assert client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()["added"] == 1
    office = _offices(db_session, org.id)["Bay Sleep Example"]
    assert office.subspecialty == "Sleep Medicine, Sleep Study, Night owl clinic"
    subs = {name for (name,) in db_session.query(Subspecialty.name).join(
        OfficeSubspecialty, OfficeSubspecialty.subspecialty_id == Subspecialty.id).filter(
        OfficeSubspecialty.office_id == office.id)}
    tags = {name for (name,) in db_session.query(Tag.name).join(
        OfficeTag, (OfficeTag.tag_id == Tag.id) & (OfficeTag.org_id == Tag.org_id)).filter(
        OfficeTag.office_id == office.id)}
    assert "Sleep Medicine" in subs
    assert "Sleep Study" in tags
    # The clinic's own tag stays in the office's text, as the editor keeps it; nothing is made for it.
    assert "Night owl clinic" not in subs | tags


def test_the_screen_read_names_the_standard_tags_so_a_yes_no_column_can_be_one(client, seeded):
    tags = client.get("/list-import", headers=OWNER).json()["tags"]
    assert {"Sleep Study", "Mohs Surgery", "Acupuncture", "Sleep Medicine"} <= set(tags)
    assert "Cardiology" not in tags  # a specialty is not a tag
    assert tags == sorted(set(tags), key=str.casefold)


# ── The load and GET /vocabulary/standard give one answer ───────────────────────────────────────────────────────

def _us_list(db):
    from app import insurer_reference, standard_names
    from app.models import InsuranceNode, InsurerReference

    ref = insurer_reference.reference("us")
    db.execute(InsuranceNode.__table__.insert(), ref.rows())
    db.add(InsurerReference(version=ref.version, sha256=ref.sha256))
    db.commit()
    standard_names._index_cache.clear()


def test_a_zip_settles_a_town_two_places_share(client, db_session, seeded, towns):
    cols = ["name", "town", "state", "postal code"]
    rows = [["Zip Feet Example", "Hamilton", "NJ", "08619"], ["Zip Hands Example", "Hamilton", "NJ", "08330"]]
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    offices = _offices(db_session, seeded["org"].id)
    assert db_session.get(Town, offices["Zip Feet Example"].town_id).geoid == "3402129310"
    assert db_session.get(Town, offices["Zip Hands Example"].town_id).geoid == "3400129280"
    assert all(n["outcome"] == "standard" for n in res["names"] if n["kind"] == "town")


def test_every_kind_is_answered_as_the_standard_names_route_answers_it(client, db_session, seeded, towns):
    _us_list(db_session)
    typed = {"specialty": "Cardio", "subspecialty": "Peds GI", "tag": "sleep studdy", "town": "Provdence",
             "insurance": "UHC Medicaid"}
    cols = ["name", "specialty", "subspecialty", "tags", "town", "state", "insurer:UHC Medicaid"]
    rows = [["One Answer Example", typed["specialty"], typed["subspecialty"], typed["tag"], typed["town"], "RI", "Y"]]
    res = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    names = {n["kind"]: n for n in res["names"]}
    for kind, value in typed.items():
        got = client.get("/vocabulary/standard", params={"value": value, "kind": kind, "state": "RI"},
                         headers=OWNER).json()
        outcome = {"standard": "standard", "suggestion": "suggest", "none": "own"}[got["outcome"]]
        entry = names.get(kind)
        if entry is None:  # a value already written as its standard name is not listed
            assert outcome == "standard" and got["standard"]["name"] == value, kind
            continue
        assert entry["outcome"] == outcome, kind
        if outcome == "standard":
            assert entry["standard"] in (got["standard"]["name"], got["standard"].get("label")), kind
        if outcome == "suggest":
            labels = {o["label"] for o in entry["suggestions"]}
            assert labels == {s.get("label") or s["name"] for s in got["suggestions"]}, kind


def test_a_suggestion_is_never_applied_without_an_answer(client, db_session, seeded, towns):
    cols = ["name", "specialty", "town", "state"]
    rows = [["Close Example", "Cardiolgy", "Provdence", "RI"]]
    res = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    entries = {n["kind"]: n for n in res["names"]}
    assert entries["specialty"]["outcome"] == "suggest" and entries["specialty"]["chosen"] is None
    # Accepted by the entry's own key, it is applied.
    answers = [{"kind": n["kind"], "typed": n["typed"], "ref": n["ref"], "choice": n["suggestions"][0]["value"]}
               for n in res["names"] if n["outcome"] == "suggest"]
    client.post("/list-import/apply", json=_body(cols, rows, answers=answers), headers=OWNER)
    office = _offices(db_session, seeded["org"].id)["Close Example"]
    assert office.specialty == "Cardiology"
    assert db_session.get(Town, office.town_id).geoid is not None


# ── Insurance against the U.S. list ──────────────────────────────────────────────────────────────────────────

def test_an_insurer_alone_asks_its_lines_the_states_first(client, db_session, seeded, towns):
    _us_list(db_session)
    cols = ["name", "town", "state", "insurer:Aetna"]
    rows = [["Lines First Example", "Cranston", "RI", "Y"]]
    res = client.post("/list-import/preview", json=_body(cols, rows), headers=OWNER).json()
    entry = next(n for n in res["names"] if n["kind"] == "insurance")
    assert entry["outcome"] == "suggest" and entry["ask_lines"] is True
    flags = [o["in_state"] for o in entry["suggestions"]]
    assert flags == sorted(flags, reverse=True) and flags[0] is True and False in flags
    # Not answered: the clinic's own plan under the heading.
    assert res["new_plans"] == ["Aetna"]


def test_lines_chosen_for_an_insurer_link_each_plan_to_the_standard_line(client, db_session, seeded, towns):
    _us_list(db_session)
    other = Organization(name="Other Example Clinic", slug="other-example-clinic")
    db_session.add(other)
    db_session.flush()
    db_session.add(User(org_id=other.id, username="other-owner", email="other.master@example.org",
                        auth_email="other.master@example.org", role=Role.owner))
    db_session.commit()
    cols = ["name", "town", "state", "insurer:Aetna"]
    plans = [{"column": "Aetna", "ref_ids": ["aetna.medicare", "aetna.commercial"]}]
    res = client.post("/list-import/apply", json=_body(cols, [["Linked Example", "Cranston", "RI", "Y"]], plans=plans),
                      headers=OWNER).json()
    assert sorted(res["new_plans"]) == ["Aetna — Commercial", "Aetna — Medicare"]
    client.post("/list-import/apply", json=_body(cols, [["Linked Other Example", "Cranston", "RI", "Y"]], plans=plans),
                headers=auth_headers("other.master@example.org"))
    for org_id in (seeded["org"].id, other.id):
        nodes = {p.insurance_node_id for p in db_session.query(InsurancePlan).filter_by(org_id=org_id)}
        assert {"aetna.medicare", "aetna.commercial"} <= nodes


def test_a_heading_the_list_knows_is_that_line_and_an_unknown_one_stays_the_clinics_own(
        client, db_session, seeded, towns):
    _us_list(db_session)
    cols = ["name", "town", "state", "insurer:Aetna Better Health", "insurer:NHPRI Medicaid",
            "insurer:Glimmer Example Health"]
    rows = [["Known Example", "Cranston", "RI", "Y", "Y", "N"]]
    res = client.post("/list-import/apply", json=_body(cols, rows), headers=OWNER).json()
    plans = {p.name: p.insurance_node_id for p in db_session.query(InsurancePlan).filter_by(org_id=seeded["org"].id)}
    assert plans["Aetna — Medicaid"] == "aetna.medicaid"
    assert plans["Neighborhood Health Plan of Rhode Island — Medicaid"] == "neighborhood.medicaid"
    assert plans["Glimmer Example Health"] is None
    own = [n for n in res["names"] if n["kind"] == "insurance" and n["outcome"] == "own"]
    assert [n["typed"] for n in own] == ["Glimmer Example Health"]
    # "Keep" makes even a known heading the clinic's own plan.
    keep = [{"kind": "insurance", "typed": "Aetna Better Health", "ref": n["ref"], "choice": "keep"}
            for n in res["names"] if n["typed"] == "Aetna Better Health"]
    again = client.post("/list-import/preview", json=_body(
        ["name", "town", "state", "insurer:Aetna Better Health"], [["Kept Example", "Cranston", "RI", "Y"]],
        answers=keep), headers=OWNER).json()
    assert again["new_plans"] == ["Aetna Better Health"]
