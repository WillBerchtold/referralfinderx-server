"""A clinic's insurance options come from the insurer x
line reference.

    GET  /catalog/insurance-plans          lite+: visible plans; steward+ `?all=1` also hidden ones. Each plan carries
                                           {insurer, line|null, ref_id|null, hidden, from_list}.
    GET  /catalog/insurers                 steward+: the reference, in-state insurers first.
    POST /catalog/insurance-plans {ref_id} steward+: adds from the list (201 created | existing).
    PATCH /catalog/insurance-plans/{id} {hidden}   steward+: hide or show; nothing is deleted.
    Old tab, POST {name} equal to a reference name adds from the list, any other new name 409;
    PATCH {new_name} 410.

Office answers stay keyed by plan NAME; a hidden plan is left out of office answers, group roll-ups and the filter
counts, and its rows are kept. Undo: a payload carries insurance_node_id and hidden; a payload naming a plan that
is neither on the list nor present now is refused with one plain sentence.
"""
from __future__ import annotations

import json

import pytest

from app.models import InsurancePlan, OfficeInsuranceStatus, Snapshot, Status, Town

from . import insurer_tree_fixture as fx
from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")
STAFF = auth_headers("staff@example.org")
LITE = auth_headers("lite@example.org")
RELOAD = "Reload the page to pick from the list."
S14 = "This undo is from before the standard lists and can't be applied."
ASHCOMBE_C = fx.BY_ID["ashcombe-health.commercial"]["name"]
NFP_M = fx.BY_ID["northfield-health-plan.medicaid"]["name"]


@pytest.fixture()
def listed(db_session, seeded):
    """The seeded clinic, its offices in Wisconsin, and the small reference loaded."""
    fx.seed_reference(db_session)
    town = Town(org_id=seeded["org"].id, name="Waukesha", state="WI", county="Waukesha County")
    db_session.add(town)
    db_session.flush()
    for office in seeded["offices"].values():
        office.town_id = town.id
    db_session.commit()
    return seeded


def _plans(client, headers=STEWARD, **params):
    resp = client.get("/catalog/insurance-plans", headers=headers, params=params)
    assert resp.status_code == 200, resp.text
    return {p["name"]: p for p in resp.json()}


def _add(client, headers=STEWARD, **body):
    return client.post("/catalog/insurance-plans", json=body, headers=headers)


def _counts(client, headers=LITE):
    resp = client.get("/directory/filter-counts", headers=headers)
    assert resp.status_code == 200, resp.text
    return {row["value"]: row["count"] for row in resp.json()["insurances"]}


def _office(client, office_id, headers=LITE):
    resp = client.get(f"/offices/{office_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Reading.
# ---------------------------------------------------------------------------

def test_the_plan_list_carries_the_reference_fields(client, listed):
    plans = _plans(client, LITE)
    assert set(plans) == {"Ashcombe Health", "NFP Medicaid"}
    assert plans["Ashcombe Health"] == {"id": listed["plans"]["Ashcombe Health"].id, "name": "Ashcombe Health", "sort_order": 0,
                              "insurer": None, "line": None, "ref_id": None, "hidden": False, "from_list": False}


def test_the_insurer_list_is_the_reference_in_state_first_for_stewards_only(client, listed):
    for headers in (LITE, STAFF):
        assert client.get("/catalog/insurers", headers=headers).status_code == 403
    resp = client.get("/catalog/insurers", headers=STEWARD)
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["ref_id"] for r in rows] == ["ashcombe-health.commercial", "ashcombe-health.medicare",
                                           "northfield-health-plan.medicaid", "northfield-health-plan.duals",
                                           "tidewell-program", "bramblecote-health-plan.commercial"]
    assert rows[4] == {"ref_id": "tidewell-program", "insurer": "Tidewell Program", "line": None,
                       "name": "Tidewell Program", "states": []}
    assert client.get("/catalog/insurers", headers=OWNER).status_code == 200


# ---------------------------------------------------------------------------
# Adding from the list.
# ---------------------------------------------------------------------------

def test_a_steward_adds_from_the_list_and_it_shows_in_the_list_and_the_counts_at_once(client, listed):
    resp = _add(client, ref_id="northfield-health-plan.medicaid")
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "created"
    body = resp.json()
    assert body["name"] == NFP_M and body["ref_id"] == "northfield-health-plan.medicaid" and body["from_list"] is True
    assert body["insurer"] == "Northfield Health Plan" and body["line"] == "Medicaid"
    assert body["hidden"] is False
    assert NFP_M in _plans(client, LITE)
    assert NFP_M in _counts(client)
    again = _add(client, ref_id="northfield-health-plan.medicaid")
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    assert again.json()["id"] == body["id"]


def test_adding_a_reference_line_links_a_plan_of_the_same_name(client, db_session, listed):
    legacy = InsurancePlan(org_id=listed["org"].id, name=ASHCOMBE_C)
    db_session.add(legacy)
    db_session.commit()
    resp = _add(client, ref_id="ashcombe-health.commercial")
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    assert resp.json()["id"] == legacy.id and resp.json()["ref_id"] == "ashcombe-health.commercial"
    assert db_session.query(InsurancePlan).filter_by(org_id=listed["org"].id, name=ASHCOMBE_C).count() == 1


@pytest.mark.parametrize("body", [{"ref_id": "not.on.the.list"}, {},
                                  {"ref_id": "ashcombe-health.commercial", "name": "x"}])
def test_an_add_names_one_line_of_the_list(client, listed, body):
    assert _add(client, **body).status_code in (409, 422)


@pytest.mark.parametrize("body", [{}, {"ref_id": "ashcombe-health.commercial", "name": "x"}])
def test_an_add_naming_none_or_both_says_the_fixed_sentence(client, listed, body):
    """The schema's fixed sentence reaches the client, not the generic one."""
    resp = _add(client, **body)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "Pick one insurer from the list."


@pytest.mark.parametrize("body", [{}, {"hidden": True, "new_name": "x"}])
def test_a_patch_naming_none_or_both_says_the_fixed_sentence(client, listed, body):
    plan_id = listed["plans"]["Ashcombe Health"].id
    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json=body, headers=STEWARD)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "Send hidden: true or false."


# ---------------------------------------------------------------------------
# Hide and show.
# ---------------------------------------------------------------------------

def test_hide_takes_a_plan_out_of_every_read_and_keeps_its_rows_and_show_brings_it_back(
        client, db_session, listed):
    plan_id = listed["plans"]["Ashcombe Health"].id
    office_id = listed["offices"]["cardio_pdvc"].id
    rows_before = db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan_id).count()
    assert _office(client, office_id)["insurance"]["Ashcombe Health"] == "accepted"

    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"hidden": True}, headers=STEWARD)
    assert resp.status_code == 200 and resp.json()["hidden"] is True
    assert "Ashcombe Health" not in _plans(client, LITE) and "Ashcombe Health" not in _plans(client, STAFF)
    assert "Ashcombe Health" not in _plans(client, LITE, all=1), "lite never reads hidden plans"
    assert _plans(client, STEWARD, all=1)["Ashcombe Health"]["hidden"] is True
    assert "Ashcombe Health" not in _plans(client, STEWARD)
    assert "Ashcombe Health" not in _counts(client)
    assert "Ashcombe Health" not in _office(client, office_id)["insurance"]
    groups = client.get("/offices/groups", headers=LITE)
    assert groups.status_code == 200 and groups.json()
    assert all("Ashcombe Health" not in g["insurance"] for g in groups.json())
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan_id) is not None
    assert db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan_id).count() == rows_before

    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"hidden": False}, headers=STEWARD)
    assert resp.status_code == 200 and resp.json()["hidden"] is False
    assert "Ashcombe Health" in _plans(client, LITE) and "Ashcombe Health" in _counts(client)
    assert _office(client, office_id)["insurance"]["Ashcombe Health"] == "accepted"


def test_adding_a_hidden_line_again_shows_it(client, listed):
    plan = _add(client, ref_id="ashcombe-health.medicare").json()
    client.patch(f"/catalog/insurance-plans/{plan['id']}", json={"hidden": True}, headers=STEWARD)
    again = _add(client, ref_id="ashcombe-health.medicare")
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    assert again.json()["hidden"] is False and fx.BY_ID["ashcombe-health.medicare"]["name"] in _plans(client, LITE)


# ---------------------------------------------------------------------------
# The old tab's calls.
# ---------------------------------------------------------------------------

def test_old_tab_a_typed_reference_name_adds_from_the_list(client, listed):
    resp = _add(client, name=ASHCOMBE_C)
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "created"
    assert resp.json()["ref_id"] == "ashcombe-health.commercial"


def test_old_tab_any_other_new_name_is_refused(client, db_session, listed):
    resp = _add(client, name="Tarnwell Health")
    assert resp.status_code == 409 and resp.json()["detail"] == RELOAD
    assert db_session.query(InsurancePlan).filter_by(org_id=listed["org"].id, name="Tarnwell Health").count() == 0


def test_old_tab_a_name_the_clinic_already_has_answers_existing(client, listed):
    resp = _add(client, name="Ashcombe Health")
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    assert resp.json()["id"] == listed["plans"]["Ashcombe Health"].id


def test_old_tab_rename_is_gone(client, db_session, listed):
    plan_id = listed["plans"]["Ashcombe Health"].id
    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"new_name": "Ashcombe Better Health"},
                        headers=STEWARD)
    assert resp.status_code == 410 and resp.json()["detail"] == RELOAD
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan_id).name == "Ashcombe Health"


def test_hiding_a_plan_deletes_nothing(client, db_session, listed):
    plan_id = listed["plans"]["Ashcombe Health"].id
    rows_before = db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan_id).count()
    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"hidden": True}, headers=STEWARD)
    assert resp.status_code == 200
    db_session.expire_all()
    plan = db_session.get(InsurancePlan, plan_id)
    assert plan is not None and plan.hidden is True
    assert db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan_id).count() == rows_before
    assert "Ashcombe Health" not in _plans(client, LITE)


# ---------------------------------------------------------------------------
# Roles.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [LITE, STAFF])
def test_lite_and_staff_are_refused_every_write(client, listed, headers):
    plan_id = listed["plans"]["Ashcombe Health"].id
    assert _add(client, headers, ref_id="ashcombe-health.medicare").status_code == 403
    assert _add(client, headers, name=ASHCOMBE_C).status_code == 403
    for body in ({"hidden": True}, {"new_name": "x"}):
        assert client.patch(f"/catalog/insurance-plans/{plan_id}", json=body, headers=headers).status_code == 403
    assert client.get("/catalog/insurers", headers=headers).status_code == 403


# ---------------------------------------------------------------------------
# What must not move: the coverage check, the notes line, the wire keys.
# ---------------------------------------------------------------------------

def test_the_coverage_check_and_the_notes_line_read_byte_equal_once_plans_are_linked(client, db_session, listed):
    org_id = listed["org"].id
    office = listed["offices"]["cardio_pdvc"]
    db_session.add_all([InsurancePlan(org_id=org_id, name=ASHCOMBE_C), InsurancePlan(org_id=org_id, name=NFP_M)])
    office.notes = "Insurance plans named: Example Gold PPO.\nDoes not take: Example Silver HMO."
    db_session.commit()

    def read():
        o = _office(client, office.id)
        return json.dumps({"notes": o["notes"], "insurance": o["insurance"]}, sort_keys=True).encode()

    before = read()
    for ref_id in ("ashcombe-health.commercial", "northfield-health-plan.medicaid"):
        assert _add(client, ref_id=ref_id).headers["X-Add-Result"] == "existing"
    db_session.expire_all()
    assert read() == before


# ---------------------------------------------------------------------------
# Undo.
# ---------------------------------------------------------------------------

def _restore(client, snapshot_id):
    return client.post(f"/snapshots/{snapshot_id}/restore", headers=OWNER)


def test_a_new_undo_point_carries_the_reference_id_and_hidden_and_restores_them(client, db_session, listed):
    plan = _add(client, ref_id="northfield-health-plan.medicaid").json()
    client.patch(f"/catalog/insurance-plans/{plan['id']}", json={"hidden": True}, headers=STEWARD)
    snap = db_session.query(Snapshot).filter_by(org_id=listed["org"].id).order_by(Snapshot.id.desc()).first()
    row = next(r for r in snap.payload["insurance_plans"] if r["id"] == plan["id"])
    assert row == {"id": plan["id"], "name": NFP_M, "insurance_node_id": "northfield-health-plan.medicaid",
                   "hidden": False}
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    back = db_session.get(InsurancePlan, plan["id"])
    assert back.hidden is False and back.insurance_node_id == "northfield-health-plan.medicaid"


def test_an_undo_naming_a_plan_off_the_list_and_gone_now_is_refused(client, db_session, listed):
    org_id = listed["org"].id
    from app.snapshots import build_snapshot_payload

    payload = build_snapshot_payload(db_session, org_id)
    payload["insurance_plans"].append({"id": 99999, "name": "A Plan Typed Long Ago"})
    snap = Snapshot(id="00000000-0000-0000-0000-00000000a1a1", org_id=org_id, action="rename_insurance_plan",
                    description="", payload=payload)
    db_session.add(snap)
    db_session.commit()
    resp = _restore(client, snap.id)
    assert resp.status_code == 409 and resp.json()["detail"] == S14
    db_session.expire_all()
    assert db_session.get(InsurancePlan, 99999) is None


def test_an_old_undo_naming_a_reference_plan_that_is_gone_puts_it_back_linked(client, db_session, listed):
    org_id = listed["org"].id
    from app.snapshots import build_snapshot_payload

    payload = build_snapshot_payload(db_session, org_id)
    payload["insurance_plans"] = [{"id": r["id"], "name": r["name"]} for r in payload["insurance_plans"]]
    payload["insurance_plans"].append({"id": 88888, "name": ASHCOMBE_C})   # an older payload: no reference keys
    snap = Snapshot(id="00000000-0000-0000-0000-00000000a1a2", org_id=org_id, action="remove_insurance_plan",
                    description="", payload=payload)
    db_session.add(snap)
    db_session.commit()
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    plan = db_session.get(InsurancePlan, 88888)
    assert plan is not None and plan.insurance_node_id == "ashcombe-health.commercial" and plan.hidden is False


def test_an_undo_hides_a_plan_added_after_it_and_keeps_its_rows(client, db_session, listed):
    org_id = listed["org"].id
    office_id = listed["offices"]["cardio_pdvc"].id
    client.patch(f"/catalog/insurance-plans/{listed['plans']['Ashcombe Health'].id}", json={"hidden": True},
                 headers=STEWARD)
    snap = db_session.query(Snapshot).filter_by(org_id=org_id).order_by(Snapshot.id.desc()).first()
    plan = _add(client, ref_id="ashcombe-health.medicare").json()
    db_session.add(OfficeInsuranceStatus(office_id=office_id, plan_id=plan["id"], status=Status.accepted))
    db_session.commit()
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    added = db_session.get(InsurancePlan, plan["id"])
    assert added is not None and added.hidden is True
    assert db_session.query(OfficeInsuranceStatus).filter_by(plan_id=plan["id"]).count() == 1



def _pre_list_snapshot(db, org_id, sid, rows_of):
    """A payload from before the lists: no `standard_lists` mark, no reference keys on the plan rows."""
    from app.snapshots import build_snapshot_payload

    payload = build_snapshot_payload(db, org_id)
    payload.pop("standard_lists", None)
    payload["insurance_plans"] = rows_of(payload["insurance_plans"])
    snap = Snapshot(id=sid, org_id=org_id, action="rename_insurance_plan", description="", payload=payload)
    db.add(snap)
    db.commit()
    return snap


def test_a_pre_list_undo_never_shows_a_hidden_typed_plan_again(client, db_session, listed):
    """An older payload has no `hidden` key; a typed plan hidden now stays hidden."""
    org_id = listed["org"].id
    typed = listed["plans"]["NFP Medicaid"]
    snap = _pre_list_snapshot(db_session, org_id, "00000000-0000-0000-0000-00000000a1a3",
                              lambda rows: [{"id": r["id"], "name": r["name"]} for r in rows])
    typed.hidden = True
    db_session.commit()
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    assert db_session.get(InsurancePlan, typed.id).hidden is True


def test_a_pre_list_undo_never_sets_a_typed_plans_name_back(client, db_session, listed):
    org_id = listed["org"].id
    typed = listed["plans"]["NFP Medicaid"]
    snap = _pre_list_snapshot(db_session, org_id, "00000000-0000-0000-0000-00000000a1a4",
                              lambda rows: [{"id": r["id"], "name": r["name"]} for r in rows])
    typed.name = "Zq merged typed plan"
    db_session.commit()
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    assert db_session.get(InsurancePlan, typed.id).name == "Zq merged typed plan"


def test_an_undo_never_renames_a_typed_plan_onto_a_name_another_plan_holds(client, db_session, listed):
    """The plan name's unique key would refuse the restore with a 500."""
    from app.snapshots import build_snapshot_payload

    org_id = listed["org"].id
    typed = listed["plans"]["NFP Medicaid"]
    payload = build_snapshot_payload(db_session, org_id)
    snap = Snapshot(id="00000000-0000-0000-0000-00000000a1a5", org_id=org_id, action="rename_insurance_plan",
                    description="", payload=payload)
    db_session.add(snap)
    typed.name = "Zq renamed typed plan"
    db_session.flush()
    db_session.add(InsurancePlan(org_id=org_id, name="NFP Medicaid"))   # the old name, now another plan's
    db_session.commit()
    assert _restore(client, snap.id).status_code == 200
    db_session.expire_all()
    assert db_session.get(InsurancePlan, typed.id).name == "Zq renamed typed plan"


# ---------------------------------------------------------------------------
# The scanner's sequences on the add: no alert can fire where every probe answers alike.
# ---------------------------------------------------------------------------

def test_zap_boolean_probes_on_a_typed_name_all_answer_the_same_refusal(client, db_session, listed):
    """The SQL injection probe shape: the original, true and false variants of a name off the list answer one 409 body; nothing is
    stored."""
    answers = [_add(client, name=v) for v in ("ZAP", "ZAP AND 1=1", "ZAP AND 1=2", "ZAP' AND '1'='1")]
    assert {(r.status_code, r.content) for r in answers} == {(409, answers[0].content)}
    assert db_session.query(InsurancePlan).filter(InsurancePlan.name.like("ZAP%")).count() == 0


def test_zap_path_probes_never_get_a_2xx_where_the_not_a_file_value_did_not(client, listed):
    """The path traversal probe shape: the scanner's 'does not exist' value and the URL's last segment answer alike (409), on name and on
    ref_id; a path-shaped ref_id is refused by its pattern (422)."""
    for field in ("name", "ref_id"):
        first = _add(client, **{field: "thishouldnotexistandhopefullyitwillnot"})
        segment = _add(client, **{field: "insurance-plans"})
        assert first.status_code == segment.status_code == 409
    for value in ("../../etc/passwd", "ashcombe-health.commercial' AND '1'='1", "/insurance-plans", "Ashcombe Health"):
        assert _add(client, ref_id=value).status_code == 422


def test_zap_replays_of_an_add_answer_what_the_first_answered(client, listed):
    """The user-agent fuzzer shape: the first add is 201 created, every replay 201 existing with the same row."""
    first = _add(client, ref_id="ashcombe-health.commercial")
    assert first.status_code == 201 and first.headers["X-Add-Result"] == "created"
    for _ in range(3):
        again = _add(client, ref_id="ashcombe-health.commercial")
        assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
        assert again.json() == first.json()


def test_the_old_tab_adding_a_hidden_list_plan_by_name_shows_it(client, db_session, listed):
    """The old tab's POST {name} of a reference name the clinic holds hidden goes through the list's
    add, which shows it again (and takes an undo point), instead of answering it still hidden."""
    plan = _add(client, ref_id="ashcombe-health.commercial").json()
    assert client.patch(f"/catalog/insurance-plans/{plan['id']}", json={"hidden": True},
                        headers=STEWARD).status_code == 200
    resp = _add(client, name=ASHCOMBE_C)
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["id"] == plan["id"] and resp.json()["hidden"] is False
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan["id"]).hidden is False


def test_the_old_tab_adding_a_hidden_typed_plan_by_name_is_refused(client, db_session, listed):
    typed = listed["plans"]["NFP Medicaid"]
    typed.hidden = True
    db_session.commit()
    resp = _add(client, name="NFP Medicaid")
    assert resp.status_code == 409
    db_session.expire_all()
    assert db_session.get(InsurancePlan, typed.id).hidden is True
