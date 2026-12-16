"""The insurance tree.

insurance_nodes(id text pk, parent_id fk NULL, level insurer|line|network|product, name, insurer, line NULL, kind,
states text[], official_ids jsonb {}), unique (level, name).
insurance_plans.insurance_node_id (fk; a clinic option is always a line node).
office_insurance_node_answers(id, org_id, office_id, node_id, status, verified_at), unique (office_id, node_id):
an answer on any node other than a line; stored once, never fanned out; RLS like office_insurance_status.
app/insurance_tree.py: the pure roll-up. A line = its line answer, else the nearest ancestor's answer; a
descendant answer that disagrees makes the line partial. Partial counts as accepting; the wire adds
`insurance_partial: [plan names]` only when non-empty.

With zero node answers every read is byte-equal to the behavior before the tree existed: the golden file was
captured from the earlier code on the fixture clinic below; RFX_A5_GOLDEN_WRITE=1 rewrites it (only ever on that
code). Public insurer names and synthetic clinics only.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from app.models import InsurancePlan, Office, OfficeInsuranceStatus, Organization, Status, Town

from . import insurer_tree_fixture as fx
from .conftest import auth_headers

LITE = auth_headers("lite@example.org")
STEWARD = auth_headers("steward@example.org")
GOLDEN = Path(__file__).resolve().parent / "golden" / "no_node_answers.json"
STAMP = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
ASHCOMBE_C = fx.BY_ID["ashcombe-health.commercial"]["name"]
ASHCOMBE_M = fx.BY_ID["ashcombe-health.medicare"]["name"]
NFP_M = fx.BY_ID["northfield-health-plan.medicaid"]["name"]
NFP_D = fx.BY_ID["northfield-health-plan.duals"]["name"]
TIDEWELL = fx.BY_ID["tidewell-program"]["name"]


def _link_column() -> str:
    return "insurance_node_id" if hasattr(InsurancePlan, "insurance_node_id") else "insurer_line_id"


def _plan(db, org_id, ref_id=None, name=None, hidden=False, sort_order=0):
    plan = InsurancePlan(org_id=org_id, name=name or fx.BY_ID[ref_id]["name"], sort_order=sort_order, hidden=hidden)
    if ref_id:
        setattr(plan, _link_column(), ref_id)
    db.add(plan)
    db.flush()
    return plan


def _office(db, org_id, name, town, **kw):
    office = Office(org_id=org_id, provider_name=name, specialty="Cardiology", location=town.name, region="Waukesha",
                    town_id=town.id, created_at=STAMP, updated_at=STAMP, **kw)
    db.add(office)
    db.flush()
    return office


@pytest.fixture()
def clinic(db_session, seeded):
    """The fixture clinic: two typed plans and four from the list (one hidden), five offices (two share a
    name, so the grouped list folds them), every status kind; and a second clinic with one office."""
    fx.seed_reference(db_session)
    org = seeded["org"]
    town = Town(org_id=org.id, name="Waukesha", state="WI", county="Waukesha County")
    db_session.add(town)
    db_session.flush()
    for office in seeded["offices"].values():
        office.town_id = town.id
        office.created_at = office.updated_at = STAMP
    plans = {
        "ashcombe_c": _plan(db_session, org.id, "ashcombe-health.commercial", sort_order=1),
        "nfp_m": _plan(db_session, org.id, "northfield-health-plan.medicaid", sort_order=2),
        "nfp_d": _plan(db_session, org.id, "northfield-health-plan.duals", sort_order=3),
        "tidewell-program": _plan(db_session, org.id, "tidewell-program", sort_order=4),
        "ashcombe_m": _plan(db_session, org.id, "ashcombe-health.medicare", hidden=True, sort_order=5),
    }
    o1, o2 = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    o3 = _office(db_session, org.id, "Dunholt Cardiology", town, pedi=Status.accepted)
    o4 = _office(db_session, org.id, "Harbor Heart", town)
    o5 = _office(db_session, org.id, "Elm Street Vascular", town, spanish=Status.accepted)
    rows = [
        (o1, "ashcombe_c", Status.accepted), (o1, "nfp_m", Status.declined), (o1, "ashcombe_m", Status.accepted),
        (o2, "ashcombe_c", Status.declined), (o2, "tidewell-program", Status.unknown),
        (o3, "ashcombe_c", Status.unknown), (o3, "nfp_m", Status.accepted), (o3, "nfp_d", Status.accepted),
        (o4, "tidewell-program", Status.accepted), (o4, "nfp_d", Status.declined),
    ]
    for office, key, status in rows:
        db_session.add(OfficeInsuranceStatus(office_id=office.id, plan_id=plans[key].id, status=status))
    other = Organization(name="Other Synthetic Clinic", slug="other-synthetic-clinic")
    db_session.add(other)
    db_session.flush()
    other_town = Town(org_id=other.id, name="Waukesha", state="WI", county="Waukesha County")
    db_session.add(other_town)
    db_session.flush()
    other_office = _office(db_session, other.id, "Other Clinic Office", other_town)
    other_plan = _plan(db_session, other.id, "ashcombe-health.commercial")
    db_session.add(OfficeInsuranceStatus(office_id=other_office.id, plan_id=other_plan.id, status=Status.declined))
    db_session.commit()
    return {"org": org, "offices": {"o1": o1, "o2": o2, "o3": o3, "o4": o4, "o5": o5}, "plans": plans,
            "other": other, "other_office": other_office, "other_plan": other_plan}


def _reads(client, clinic) -> dict:
    """Every read the roll-up feeds, as the clinic's lite user sees it (catalog: the steward), keyed by request."""
    names = [ASHCOMBE_C, NFP_M, NFP_D, TIDEWELL, ASHCOMBE_M, "Ashcombe Health", "NFP Medicaid"]
    requests = [("/offices", {}), ("/offices/groups", {}), ("/directory/filter-counts", {}),
                ("/directory/filter-counts", {"show_unknown": "false"}), ("/catalog/insurance-plans", {})]
    for name in names:
        for unknown in ("true", "false"):
            requests.append(("/offices", {"insurances": name, "show_unknown": unknown}))
            requests.append(("/offices/groups", {"insurances": name, "show_unknown": unknown}))
    requests.append(("/offices", {"insurances": [ASHCOMBE_C, NFP_D], "show_unknown": "false"}))
    for key in sorted(clinic["offices"]):
        requests.append((f"/offices/{clinic['offices'][key].id}", {}))
    out = {}
    for path, params in requests:
        resp = client.get(path, params=params, headers=LITE)
        assert resp.status_code == 200, (path, resp.text)
        out[path + "?" + json.dumps(params, sort_keys=True)] = resp.json()
    resp = client.get("/catalog/insurers", headers=STEWARD)
    assert resp.status_code == 200
    out["/catalog/insurers"] = resp.json()
    return out


def _golden_bytes(reads: dict) -> bytes:
    return (json.dumps(reads, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Byte-equal with zero node answers.
# ---------------------------------------------------------------------------

# The golden file's office read carries the rename flag: each GET /offices/{id} body has `"name_editable": true`
# (five, the clinic's own unmatched offices). The office objects carry no `"ages_confirmed_by_badge"`,
# `"nudges"` or `"verified_by_badge"` keys.
def test_zero_node_answers_reads_are_byte_equal_to_before(client, clinic):
    got = _golden_bytes(_reads(client, clinic))
    if os.environ.get("RFX_A5_GOLDEN_WRITE") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_bytes(got)
    assert got == GOLDEN.read_bytes()


def test_another_clinics_node_answers_leave_this_clinics_reads_byte_equal(client, db_session, clinic):
    from app.models import OfficeInsuranceNodeAnswer

    fx.seed_tree_below(db_session)
    other = clinic["other"]
    for node, status in (("ashcombe-health", "accepted"), ("ashcombe-health.commercial.open-access", "accepted"),
                         ("northfield-health-plan", "declined")):
        db_session.add(OfficeInsuranceNodeAnswer(org_id=other.id, office_id=clinic["other_office"].id,
                                                 node_id=node, status=status))
    db_session.commit()
    assert _golden_bytes(_reads(client, clinic)) == GOLDEN.read_bytes()


# ---------------------------------------------------------------------------
# The vendored tree file.
# ---------------------------------------------------------------------------

def test_the_vendored_tree_is_the_pinned_one_with_7_insurers_and_16_lines():
    from app import insurer_reference as ref

    r = ref.load()
    assert r.path.endswith(f"insurance-tree-{ref.PINNED_VERSION}.json")
    assert r.version == ref.PINNED_VERSION and r.sha256 == ref.PINNED_SHA256
    levels = [n["level"] for n in r.nodes.values()]
    assert levels.count("insurer") == 7 and levels.count("line") == 16 and len(levels) == 23
    assert len(r.entries) == 16 and all(e["level"] == "line" for e in r.entries.values())
    for line in r.entries.values():
        parent = r.nodes[line["parent_id"]]
        assert parent["level"] == "insurer" and parent["insurer"] == line["insurer"]
    assert not list((Path(ref.INSURANCE_DIR)).glob("insurer-lines-*"))


def test_the_loader_refuses_a_tree_whose_line_hangs_under_a_line(tmp_path):
    from app import insurer_reference as ref

    nodes = fx.nodes()
    bad = [*nodes, {**fx.ENTRIES[0], "id": "ashcombe-health.commercial.x", "name": "X",
                    "parent_id": "ashcombe-health.commercial"}]
    with pytest.raises(ref.ChecksumMismatch):
        ref.load(fx.write_reference(tmp_path, nodes=bad))
    orphan = [*nodes, {**fx.ENTRIES[0], "id": "zz.commercial", "name": "ZZ", "parent_id": "no-such"}]
    with pytest.raises(ref.ChecksumMismatch):
        ref.load(fx.write_reference(tmp_path / "b", nodes=orphan))


# ---------------------------------------------------------------------------
# The pure roll-up.
# ---------------------------------------------------------------------------

def _tree():
    from app import insurance_tree as it

    return it.Tree([(n["id"], n["parent_id"]) for n in fx.nodes() + fx.BELOW])


LINE = "ashcombe-health.commercial"
NET = "ashcombe-health.commercial.open-access"
PROD = "ashcombe-health.commercial.open-access.choice-pos"


@pytest.mark.parametrize("line_answer, answers, want", [
    ("accepted", {}, ("accepted", False)),                                        # line answer only
    ("declined", {}, ("declined", False)),
    (None, {"ashcombe-health": "accepted"}, ("accepted", False)),                           # ancestor only
    (None, {"ashcombe-health": "declined"}, ("declined", False)),
    ("declined", {"ashcombe-health": "accepted"}, ("declined", False)),                     # the line's own answer wins
    ("accepted", {PROD: "declined"}, ("accepted", True)),                         # accepted line + declined product
    ("declined", {NET: "accepted"}, ("declined", True)),                          # declined line + accepted network
    (None, {"ashcombe-health": "accepted", NET: "declined"}, ("accepted", True)), # ancestor + disagreeing descendant
    ("accepted", {NET: "accepted"}, ("accepted", False)),                         # agreeing descendant
    ("accepted", {NET: "unknown"}, ("accepted", False)),                          # unknown never disagrees
    (None, {NET: "accepted"}, (None, True)),                                      # accepts some, rest not asked
    (None, {NET: "declined"}, (None, False)),                                     # declines some: not accepting
    (None, {}, (None, False)),                                                    # no answers: unchanged
    ("unknown", {}, ("unknown", False)),
    # another insurer's answers
    (None, {"northfield-health-plan": "accepted", "northfield-health-plan.medicaid": "declined"}, (None, False)),
])
def test_roll_up_cases(line_answer, answers, want):
    from app import insurance_tree as it

    assert it.roll_line(_tree(), LINE, line_answer, answers) == want


def test_partial_counts_as_accepting_and_the_wire_status_of_a_partial_line_is_accepted():
    from app import insurance_tree as it

    assert it.accepting("accepted", False) and it.accepting("declined", True) and it.accepting(None, True)
    assert not it.accepting("declined", False) and not it.accepting(None, False) and not it.accepting("unknown", False)
    assert it.wire_status("declined", True) == "accepted" and it.wire_status(None, True) == "accepted"
    assert it.wire_status("declined", False) == "declined" and it.wire_status(None, False) is None


def test_roll_office_with_no_answers_returns_the_rows_unchanged_in_order():
    from app import insurance_tree as it

    rows = {NFP_M: Status.declined, ASHCOMBE_C: Status.accepted}
    plans = [(ASHCOMBE_C, LINE), (NFP_M, "northfield-health-plan.medicaid"), ("Typed Plan", None)]
    insurance, partial = it.roll_office(_tree(), plans, rows, {})
    assert insurance is rows and partial == []


def test_roll_office_fills_from_an_ancestor_and_lists_partials():
    from app import insurance_tree as it

    rows = {NFP_M: Status.declined}
    plans = [(ASHCOMBE_C, LINE), (ASHCOMBE_M, "ashcombe-health.medicare"), (NFP_M, "northfield-health-plan.medicaid"),
             ("Typed Plan", None)]
    insurance, partial = it.roll_office(_tree(), plans, rows, {"ashcombe-health": "accepted", NET: "declined"})
    assert insurance == {NFP_M: Status.declined, ASHCOMBE_C: Status.accepted, ASHCOMBE_M: Status.accepted}
    assert partial == [ASHCOMBE_C]


def test_the_tree_walks_any_depth():
    from app import insurance_tree as it

    t = _tree()
    assert t.ancestors(PROD) == [NET, LINE, "ashcombe-health"]
    assert t.descendants(LINE) == {NET, PROD}
    assert t.descendants("ashcombe-health") >= {LINE, NET, PROD, "ashcombe-health.medicare"}
    assert t.ancestors("ashcombe-health") == [] and it.Tree([]).ancestors("nowhere") == []


# ---------------------------------------------------------------------------
# Reads with node answers.
# ---------------------------------------------------------------------------

def _answer(db, clinic, office_key, node, status):
    from app.models import OfficeInsuranceNodeAnswer

    office = clinic["offices"][office_key]
    db.add(OfficeInsuranceNodeAnswer(org_id=clinic["org"].id, office_id=office.id, node_id=node, status=status))
    db.commit()


def _office_json(client, office):
    resp = client.get(f"/offices/{office.id}", headers=LITE)
    assert resp.status_code == 200
    return resp.json()


def _ids(client, **params):
    resp = client.get("/offices", params=params, headers=LITE)
    assert resp.status_code == 200
    return {o["id"] for o in resp.json()}


def _counts(client, **params):
    resp = client.get("/directory/filter-counts", params=params, headers=LITE)
    assert resp.status_code == 200
    return {r["value"]: r["count"] for r in resp.json()["insurances"]}


def test_no_node_answers_no_partial_key(client, clinic):
    for key in clinic["offices"]:
        assert "insurance_partial" not in _office_json(client, clinic["offices"][key])


def test_an_insurer_answer_fills_the_lines_with_no_row(client, db_session, clinic):
    fx.seed_tree_below(db_session)
    o5 = clinic["offices"]["o5"]
    assert o5.id not in _ids(client, insurances=ASHCOMBE_C, show_unknown="false")
    before = _counts(client, show_unknown="false")
    _answer(db_session, clinic, "o5", "ashcombe-health", "accepted")
    body = _office_json(client, o5)
    assert body["insurance"].get(ASHCOMBE_C) == "accepted"
    assert ASHCOMBE_M not in body["insurance"]                     # a hidden plan stays out
    assert "insurance_partial" not in body
    assert o5.id in _ids(client, insurances=ASHCOMBE_C, show_unknown="false")
    after = _counts(client, show_unknown="false")
    assert after[ASHCOMBE_C] == before[ASHCOMBE_C] + 1
    assert {k: v for k, v in after.items() if k != ASHCOMBE_C} == {k: v for k, v in before.items() if k != ASHCOMBE_C}


def test_a_declined_line_with_an_accepted_network_is_partial_and_counts_as_accepting(client, db_session, clinic):
    fx.seed_tree_below(db_session)
    o2 = clinic["offices"]["o2"]                                  # declined commercial row of the first insurer
    assert o2.id not in _ids(client, insurances=ASHCOMBE_C, show_unknown="false")
    before_on, before_off = _counts(client), _counts(client, show_unknown="false")
    _answer(db_session, clinic, "o2", NET, "accepted")
    body = _office_json(client, o2)
    assert body["insurance_partial"] == [ASHCOMBE_C]
    assert body["insurance"][ASHCOMBE_C] == "accepted"
    assert o2.id in _ids(client, insurances=ASHCOMBE_C, show_unknown="false")
    assert o2.id in _ids(client, insurances=ASHCOMBE_C, show_unknown="true")
    assert _counts(client, show_unknown="false")[ASHCOMBE_C] == before_off[ASHCOMBE_C] + 1
    assert _counts(client)[ASHCOMBE_C] == before_on[ASHCOMBE_C] + 1


def test_an_accepted_line_with_a_declined_product_stays_accepting_and_partial(client, db_session, clinic):
    fx.seed_tree_below(db_session)
    o1 = clinic["offices"]["o1"]
    before = _counts(client, show_unknown="false")
    _answer(db_session, clinic, "o1", PROD, "declined")
    body = _office_json(client, o1)
    assert body["insurance_partial"] == [ASHCOMBE_C] and body["insurance"][ASHCOMBE_C] == "accepted"
    assert o1.id in _ids(client, insurances=ASHCOMBE_C, show_unknown="false")
    assert _counts(client, show_unknown="false") == before


def test_an_insurer_decline_drops_an_unasked_office_from_the_show_unknown_filter(client, db_session, clinic):
    fx.seed_tree_below(db_session)
    o5 = clinic["offices"]["o5"]
    assert o5.id in _ids(client, insurances=TIDEWELL, show_unknown="true")
    before = _counts(client)
    _answer(db_session, clinic, "o5", "tidewell-program.insurer", "declined")
    assert o5.id not in _ids(client, insurances=TIDEWELL, show_unknown="true")
    assert _office_json(client, o5)["insurance"][TIDEWELL] == "declined"
    assert _counts(client)[TIDEWELL] == before[TIDEWELL] - 1


def test_the_grouped_row_reads_the_rolled_up_sites(client, db_session, clinic):
    fx.seed_tree_below(db_session)
    # o3's own commercial row of the first insurer is unknown
    _answer(db_session, clinic, "o3", "ashcombe-health", "accepted")
    resp = client.get("/offices/groups", headers=LITE)
    group = next(g for g in resp.json() if g["provider_name"] == "Dunholt Cardiology")
    sites = {s["id"]: s for s in group["sites"]}
    assert sites[clinic["offices"]["o3"].id]["insurance"][ASHCOMBE_C] == "unknown"   # the line's own row wins
    _answer(db_session, clinic, "o3", NET, "accepted")
    resp = client.get("/offices/groups", headers=LITE)
    group = next(g for g in resp.json() if g["provider_name"] == "Dunholt Cardiology")
    assert group["insurance"][ASHCOMBE_C] == "accepted"
    site = next(s for s in group["sites"] if s["id"] == clinic["offices"]["o3"].id)
    assert site["insurance_partial"] == [ASHCOMBE_C]


def test_one_clinics_node_answers_never_reach_another_clinic(client, db_session, clinic):
    """A clinic token sees only its own rows: an answer stored for the other clinic's office changes nothing here,
    and naming this clinic's office under the other clinic's org is refused by the key."""
    from sqlalchemy.exc import IntegrityError

    from app.models import OfficeInsuranceNodeAnswer

    fx.seed_tree_below(db_session)
    before = _golden_bytes(_reads(client, clinic))
    db_session.add(OfficeInsuranceNodeAnswer(org_id=clinic["other"].id, office_id=clinic["other_office"].id,
                                             node_id="ashcombe-health", status="accepted"))
    db_session.commit()
    assert _golden_bytes(_reads(client, clinic)) == before
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(OfficeInsuranceNodeAnswer(org_id=clinic["other"].id,
                                                     office_id=clinic["offices"]["o1"].id,
                                                     node_id="ashcombe-health", status="accepted"))
            db_session.flush()


# ---------------------------------------------------------------------------
# The models, the catalog, the touch key.
# ---------------------------------------------------------------------------

def test_the_models_carry_the_tree_the_plan_link_and_the_answers_table():
    from app.db import Base

    t = Base.metadata.tables
    assert "insurer_lines" not in t
    assert set(t["insurance_nodes"].c.keys()) == {"id", "parent_id", "level", "name", "insurer", "line", "kind",
                                                  "states", "official_ids"}
    plans = t["insurance_plans"]
    assert "insurance_node_id" in plans.c and "insurer_line_id" not in plans.c
    uq = next(i for i in plans.indexes if i.name == "uq_insurance_plans_org_insurance_node")
    assert [c.name for c in uq.columns] == ["org_id", "insurance_node_id"]
    answers = t["office_insurance_node_answers"]
    assert set(answers.c.keys()) == {"id", "org_id", "office_id", "node_id", "status", "verified_at"}
    assert any({c.name for c in u.columns} == {"office_id", "node_id"}
               for u in answers.constraints if u.__class__.__name__ == "UniqueConstraint")


def test_sqlite_the_tree_keys_hold(db_session, seeded):
    from sqlalchemy.exc import IntegrityError

    from app.models import InsuranceNode, OfficeInsuranceNodeAnswer

    fx.seed_reference(db_session)
    office = seeded["offices"]["cardio_pdvc"]
    for bad in (
        InsuranceNode(id="x", parent_id=None, level="plan", name="X", insurer="X", kind="carrier", states=[]),
        InsuranceNode(id="y", parent_id=None, level="line", name="Y", insurer="Y", kind="carrier", states=[]),
        InsuranceNode(id="z", parent_id="ashcombe-health", level="insurer", name="Z", insurer="Z", kind="carrier",
                      states=[]),
        InsuranceNode(id="w", parent_id="ashcombe-health", level="line", name=ASHCOMBE_C, insurer="A", kind="carrier",
                      states=[]),
        OfficeInsuranceNodeAnswer(org_id=seeded["org"].id, office_id=office.id, node_id="no-such", status="accepted"),
        OfficeInsuranceNodeAnswer(org_id=seeded["org"].id, office_id=office.id, node_id="ashcombe-health",
                                  status="maybe"),
    ):
        with pytest.raises(IntegrityError):
            with db_session.begin_nested():
                db_session.add(bad)
                db_session.flush()
    db_session.add(OfficeInsuranceNodeAnswer(org_id=seeded["org"].id, office_id=office.id, node_id="ashcombe-health",
                                             status="accepted", verified_at=date(2026, 10, 1)))
    db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(OfficeInsuranceNodeAnswer(org_id=seeded["org"].id, office_id=office.id,
                                                     node_id="ashcombe-health", status="declined"))
            db_session.flush()


def test_the_insurer_list_is_line_nodes_only_in_todays_shape(client, clinic):
    rows = client.get("/catalog/insurers", headers=STEWARD).json()
    assert {r["ref_id"] for r in rows} == {e["id"] for e in fx.ENTRIES}
    assert all(set(r) == {"ref_id", "insurer", "line", "name", "states"} for r in rows)


def test_an_insurer_node_is_not_a_clinic_option(client, clinic):
    resp = client.post("/catalog/insurance-plans", json={"ref_id": "ashcombe-health"}, headers=STEWARD)
    assert resp.status_code == 409
    resp = client.post("/catalog/insurance-plans", json={"name": "Tidewell Program"}, headers=STEWARD)
    assert resp.status_code == 201 and resp.json()["ref_id"] == "tidewell-program"


def test_the_node_touch_key_is_a_valid_office_key():
    from app import touch

    office = Office(org_id="o", provider_name="x")
    assert touch._valid_key(office, "insurance_node:ashcombe-health")
    assert touch._valid_key(office, "insurance:Ashcombe Health")
