"""`standard_map` mapping (app/standard_map.py) and the proof script (tools/standard_lists_map_proof.py). Fixtures only; no database."""
from __future__ import annotations

import csv
import json

import pytest

from app import standard_map as sm
from app.vocabulary import Vocabulary

import standard_lists_map_proof as proof

REFERENCE = {
    "version": "fixture.1",
    "lines": [
        {"id": "ashcombe.commercial", "insurer": "Ashcombe Health", "line": "Commercial",
         "name": "Ashcombe Health — Commercial", "kind": "carrier", "states": []},
        {"id": "ashcombe.medicare", "insurer": "Ashcombe Health", "line": "Medicare",
         "name": "Ashcombe Health — Medicare", "kind": "carrier", "states": []},
        {"id": "upland.commercial", "insurer": "Upland Crest Health", "line": "Commercial",
         "name": "Upland Crest Health — Commercial", "kind": "carrier", "states": ["CT", "ME", "NH"]},
        {"id": "tarnwell.commercial", "insurer": "Tarnwell Health", "line": "Commercial",
         "name": "Tarnwell Health — Commercial", "kind": "carrier", "states": ["NY"]},
        {"id": "bramblecote.commercial", "insurer": "Bramblecote Health Plan", "line": "Commercial",
         "name": "Bramblecote Health Plan — Commercial", "kind": "carrier", "states": ["RI"]},
        {"id": "northfield.commercial", "insurer": "Northfield Health Plan", "line": "Commercial",
         "name": "Northfield Health Plan — Commercial", "kind": "carrier", "states": ["MA"]},
        {"id": "halvern.medicaid", "insurer": "Halvern Health Care", "line": "Medicaid",
         "name": "Halvern Health Care — Medicaid", "kind": "carrier", "states": ["NH", "DE"]},
        {"id": "original-medicare.medicare", "insurer": "Original Medicare", "line": "Medicare",
         "name": "Original Medicare — Medicare", "kind": "program", "states": []},
        {"id": "tidewell", "insurer": "Tidewell Program", "line": None, "name": "Tidewell Program", "kind": "program",
         "states": []},
    ],
}

LINES_DOC = {
    "insurers": {},
    "single_line": {"Original Medicare": "x", "Tidewell Program": "x"},
    "map": {
        "Ashcombe Open Access HMO": {"insurer": "Ashcombe Health", "line": "Commercial", "detail": True, "why": "f"},
        "Ashcombe Medicare Advantage": {"insurer": "Ashcombe Health", "line": "Medicare", "detail": False, "why": "f"},
        "Medicare Part B": {"insurer": "Original Medicare", "detail": False, "why": "f"},
        "Tidewell Prime": {"insurer": "Tidewell Program", "detail": False, "why": "f"},
        "Workers Comp": {"skip": "not a plan", "why": "f"},
        "Graniteby Network": {"insurer": "Graniteby", "line": "Commercial", "detail": False, "why": "f"},
        "Zeta Health Gold": {"insurer": "Zeta Health", "line": "Commercial", "detail": False, "why": "f"},
        "Crest": {"by_state": {
            "NY": {"insurer": "Tarnwell Health", "line": "Commercial", "detail": False, "why": "f"},
            "*": {"insurer": "Upland Crest Health", "line": "Commercial", "detail": False, "why": "f"}},
            "why": "f"},
        "Crest Plan Odd": {"by_state": {
            "NY": {"insurer": "Tarnwell Health", "line": "Commercial", "detail": False, "why": "f"}},
            "why": "f"},
    },
}

TABLE_DOC = {"insurers": {
    "Graniteby": {"kind": "network"},
    "Original Medicare": {"kind": "program", "line": "Medicare"},
    "Tidewell Program": {"kind": "program"},
    "Halvern Health Care": {"kind": "carrier", "states": ["NH", "DE"]},
}}

ALIASES_DOC = {"entries": [
    {"name": "HP", "stands_for": ["Bramblecote Health Plan",
                                    "Northfield Health Plan"], "kind": "abbreviation"},
    {"name": "BHP", "stands_for": ["Bramblecote Health Plan"], "kind": "abbreviation"},
    {"name": "Halvern", "stands_for": ["Halvern Health Care"], "kind": "short_form"},
]}


def _v(key, kind, canonical, **kw):
    return {"key": key, "kind": kind, "canonical": canonical, "abbreviation": kw.get("abbreviation", ""),
            "rule": kw.get("rule", "canonical"), "stands_for": kw.get("stands_for", []),
            "replaces": kw.get("replaces", []), "parents": [], "not_same": [], "look_alikes": [],
            "note": "", "reserved": kw.get("reserved", False)}


VOCAB_ENTRIES = [
    _v("specialty:cardiology", "specialty", "Cardiology", replaces=["Cardio Care"]),
    _v("specialty:otolaryngology", "specialty", "Otolaryngology (ENT)", abbreviation="ENT",
       replaces=["Otolaryngology"]),
    _v("specialty:physical-therapy", "specialty", "Physical Therapy"),
    _v("specialty:occupational-therapy", "specialty", "Occupational Therapy"),
    _v("specialty:pt-ot", "specialty", "PT/OT", rule="joint",
       stands_for=["specialty:physical-therapy", "specialty:occupational-therapy"]),
    _v("specialty:primary-care", "specialty", "Primary Care", reserved=True),
    _v("subspecialty:sports-medicine", "subspecialty", "Sports Medicine"),
    _v("procedure:colonoscopy", "procedure", "Colonoscopy"),
    _v("service:speech", "service", "Speech Therapy Services"),
]


@pytest.fixture
def ins():
    return sm.InsuranceInputs.build(REFERENCE, LINES_DOC, TABLE_DOC, ALIASES_DOC)


@pytest.fixture
def vocab():
    return Vocabulary(VOCAB_ENTRIES)


# ---- insurance classes ---------------------------------------------------------------------------------------
def test_exact(ins):
    m = sm.classify_insurance("Ashcombe Health — Commercial", {"MA"}, ins)
    assert (m.cls, m.targets) == ("exact", ("ashcombe.commercial",))
    m = sm.classify_insurance("ashcombe health - commercial", {"MA"}, ins)   # case, spacing and dash ignored
    assert (m.cls, m.targets) == ("exact", ("ashcombe.commercial",))
    assert sm.classify_insurance("Tidewell Program", set(), ins).targets == ("tidewell",)


def test_map_entry(ins):
    assert sm.classify_insurance("Ashcombe Open Access HMO", {"MA"}, ins).targets == ("ashcombe.commercial",)
    m = sm.classify_insurance("Ashcombe Medicare Advantage", {"MA"}, ins)
    assert (m.cls, m.targets) == ("map", ("ashcombe.medicare",))
    # a program takes its table line ("Original Medicare" -> "Original Medicare — Medicare")
    assert sm.classify_insurance("Medicare Part B", {"RI"}, ins).targets == ("original-medicare.medicare",)
    assert sm.classify_insurance("Tidewell Prime", {"RI"}, ins).targets == ("tidewell",)


def test_map_target_not_on_reference_goes_to_owner(ins):
    m = sm.classify_insurance("Zeta Health Gold", {"RI"}, ins)
    assert (m.cls, m.targets, m.reason) == ("owner", (), "map_target_not_on_reference")


def test_notes_skip_and_not_a_carrier(ins):
    assert sm.classify_insurance("Workers Comp", {"RI"}, ins).cls == "notes"
    m = sm.classify_insurance("Graniteby Network", {"RI"}, ins)
    assert (m.cls, m.reason) == ("notes", "not_carrier:network")


def test_by_state_one_reading(ins):
    m = sm.classify_insurance("Crest", {"CT", "ME"}, ins)
    assert (m.cls, m.targets) == ("by_state", ("upland.commercial",))
    assert sm.classify_insurance("Crest", {"NY"}, ins).targets == ("tarnwell.commercial",)
    assert sm.classify_insurance("Crest", set(), ins).targets == ("upland.commercial",)   # no state known: "*"


def test_by_state_split_across_states_goes_to_owner(ins):
    m = sm.classify_insurance("Crest", {"NY", "CT"}, ins)
    assert (m.cls, m.targets, m.reason) == ("owner", (), "by_state_differs")
    m = sm.classify_insurance("Crest Plan Odd", {"CT"}, ins)     # no reading for CT and no "*"
    assert (m.cls, m.reason) == ("owner", "by_state_no_reading")


def test_alias_commercial(ins):
    m = sm.classify_insurance("BHP", {"RI"}, ins)
    assert (m.cls, m.targets) == ("alias_commercial", ("bramblecote.commercial",))
    # a bare reference insurer name is Commercial
    assert sm.classify_insurance("ashcombe health", {"RI"}, ins).targets == ("ashcombe.commercial",)
    # an insurer that sells one line takes that line
    m = sm.classify_insurance("Halvern", {"NH"}, ins)
    assert (m.cls, m.targets) == ("alias_commercial", ("halvern.medicaid",))
    # the alias filtered by the org's states: an abbreviation for one state plan only = that plan
    assert sm.classify_insurance("HP", {"RI"}, ins).targets == ("bramblecote.commercial",)


def test_alias_naming_two_insurers_goes_to_owner(ins):
    m = sm.classify_insurance("HP", {"RI", "MA"}, ins)
    assert (m.cls, m.targets, m.reason) == ("owner", (), "alias_several_insurers")


def test_owner_anything_else(ins):
    m = sm.classify_insurance("Some Local Plan", {"RI"}, ins)
    assert (m.cls, m.targets, m.reason) == ("owner", (), "no_match")
    assert sm.classify_insurance("HP", {"NY"}, ins).cls == "owner"   # no stands_for insurer in the org's states


def test_every_class_is_known(ins):
    for name in ("Ashcombe Health — Commercial", "Crest", "Workers Comp", "HP", "x", "Ashcombe Medicare Advantage"):
        for states in (set(), {"RI"}, {"NY", "CT"}, {"RI", "MA"}):
            assert sm.classify_insurance(name, states, ins).cls in sm.INSURANCE_CLASSES


def test_reference_refuses_duplicate_ids_or_names():
    bad = {"lines": REFERENCE["lines"] + [dict(REFERENCE["lines"][0])]}
    with pytest.raises(ValueError):
        sm.Reference.from_doc(bad)


# ---- merge conflict -------------------------------------------------------------------------------------------
def test_conflict_untouched_uses_precedence_and_owner(ins):
    targets = {1: ("ashcombe.commercial",), 2: ("ashcombe.commercial",), 3: ("ashcombe.medicare",)}
    rows = [(10, 1, "declined"), (10, 2, "accepted"), (10, 3, "declined"),
            (11, 1, "unknown"), (11, 2, "unknown")]                  # same answer: no conflict
    out = sm.merge_conflicts(targets, rows, {})
    assert len(out) == 1
    c = out[0]
    assert (c.office_id, c.plan_ids, c.target, c.keep_plan_id) == (10, (1, 2), "ashcombe.commercial", 2)
    assert (c.resolution, c.owner) == ("precedence", True)


def test_conflict_precedence_order(ins):
    targets = {1: ("t",), 2: ("t",)}
    c = sm.merge_conflicts(targets, [(5, 1, "unknown"), (5, 2, "declined")], {})[0]
    assert c.keep_plan_id == 1


def test_conflict_touched_newest_stays(ins):
    targets = {1: ("t",), 2: ("t",), 3: ("t",)}
    rows = [(10, 1, "accepted"), (10, 2, "declined"), (10, 3, "unknown")]
    touched = {10: {2: "2026-10-01T00:00:00+00:00", 3: "2026-10-20T00:00:00+00:00"}}
    c = sm.merge_conflicts(targets, rows, touched)[0]
    assert (c.plan_ids, c.keep_plan_id, c.resolution, c.owner) == ((1, 2, 3), 3, "touched_newest", False)


def test_conflict_joint_targets_each(ins):
    targets = {1: ("a", "b"), 2: ("b",)}
    out = sm.merge_conflicts(targets, [(7, 1, "accepted"), (7, 2, "declined")], {})
    assert [(c.target, c.plan_ids) for c in out] == [("b", (1, 2))]


def test_touched_plan_ids_reads_insurance_keys_only():
    assert sm.touched_plan_ids({"insurance:12": "2026-10-01T00:00:00", "phone": "x", "insurance:z": "y"}) == \
        {12: "2026-10-01T00:00:00"}


# ---- specialties ---------------------------------------------------------------------------------------------
def test_keyed(vocab):
    m = sm.classify_specialty("Whatever", "specialty:cardiology", vocab, "specialty")
    assert (m.cls, m.targets) == ("keyed", ("specialty:cardiology",))


def test_stale_key_falls_through_to_lookup(vocab):
    m = sm.classify_specialty("Cardiology", "specialty:gone", vocab, "specialty")
    assert (m.cls, m.targets) == ("hit", ("specialty:cardiology",))


def test_hit_by_replaces(vocab):
    assert sm.classify_specialty("cardio care", None, vocab, "specialty").targets == ("specialty:cardiology",)


def test_joint_splits(vocab):
    m = sm.classify_specialty("PT/OT", None, vocab, "specialty")
    assert (m.cls, m.targets) == ("joint", ("specialty:physical-therapy", "specialty:occupational-therapy"))


def test_reserved_stays_hidden(vocab):
    m = sm.classify_specialty("Primary Care", None, vocab, "specialty")
    assert (m.cls, m.targets) == ("reserved", ("specialty:primary-care",))


def test_owner_with_same_as_proposal(vocab):
    m = sm.classify_specialty("Cardiolgy", None, vocab, "specialty")          # a typo
    assert (m.cls, m.targets, m.proposal) == ("owner", (), "same_as:specialty:cardiology")
    m = sm.classify_specialty("ENT", None, vocab, "specialty")                 # abbreviation
    assert m.proposal == "same_as:specialty:otolaryngology"
    m = sm.classify_specialty("Pediatric Cardiology Clinic", None, vocab, "specialty")
    assert m.proposal == "same_as:specialty:cardiology"


def test_owner_with_new_name_proposal(vocab):
    m = sm.classify_specialty("Hyperbaric Wound Medicine", None, vocab, "specialty")
    assert (m.cls, m.proposal) == ("owner", "new_name")


def test_subspecialty_matches_any_token_kind(vocab):
    assert sm.classify_specialty("Sports Medicine", None, vocab, "subspecialty").targets == \
        ("subspecialty:sports-medicine",)
    assert sm.classify_specialty("Colonoscopy", None, vocab, "subspecialty").targets == ("procedure:colonoscopy",)
    assert sm.classify_specialty("Speech Therapy Services", None, vocab, "subspecialty").cls == "hit"
    assert sm.classify_specialty("Cardiology", None, vocab, "subspecialty").cls == "owner"


def test_specialty_classes_known(vocab):
    for name, key in (("Cardiology", None), ("x", None), ("PT/OT", None), ("Primary Care", None),
                      ("y", "specialty:cardiology")):
        assert sm.classify_specialty(name, key, vocab, "specialty").cls in sm.SPECIALTY_CLASSES


# ---- the proof script --------------------------------------------------------------------------------
SECRET_PLAN = "Qwxyz Secret Plan Name"
SECRET_SPEC = "Vbnmq Secret Specialty"
SECRET_SUB = "Plokij Secret Sub"


def _orgs():
    return {
        "org-a": {
            "states": {"RI", "MA"},
            "plans": [(1, "Ashcombe Health — Commercial"), (2, "Ashcombe Open Access HMO"), (3, SECRET_PLAN),
                      (4, "Workers Comp"), (5, "HP"), (6, "Crest")],
            "statuses": [(100, 1, "declined"), (100, 2, "accepted"), (101, 1, "accepted"), (101, 2, "accepted")],
            "touched": {},
            "specialties": [(1, "Cardiology", "specialty:cardiology"), (2, SECRET_SPEC, None),
                            (3, "PT/OT", None), (4, "Primary Care", None)],
            "subspecialties": [(1, "Colonoscopy", None), (2, SECRET_SUB, None)],
        },
        "org-b": {"states": set(), "plans": [], "statuses": [], "touched": {},
                  "specialties": [], "subspecialties": []},
    }


@pytest.fixture
def run_out(tmp_path, ins, vocab, capsys):
    out_json = tmp_path / "map-proof.json"
    owner_dir = tmp_path / "owner-only"
    result = proof.run(_orgs(), ins, vocab, out_json, owner_dir, inputs_sha={"fixture": "0"})
    return result, out_json, owner_dir, capsys.readouterr().out


def test_proof_counts_sum_and_every_option_classed(run_out):
    result, out_json, _, _ = run_out
    doc = json.loads(out_json.read_text())
    a = doc["orgs"]["org-a"]
    for kind, total in (("insurance", 6), ("specialties", 4), ("subspecialties", 2)):
        assert a[kind]["total"] == total
        assert sum(a[kind]["counts"].values()) == total
        assert len(a[kind]["rows"]) == total
    assert a["insurance"]["counts"]["owner"] == 2
    assert a["insurance"]["counts"]["by_state"] == 1
    assert len(a["insurance"]["conflicts"]) == 1
    assert doc["orgs"]["org-b"]["insurance"]["total"] == 0
    assert result["passed"] is True
    assert len(doc["run_sha256"]) == 64


def test_proof_owner_rows_equal_csv_rows(run_out):
    result, out_json, owner_dir, _ = run_out
    doc = json.loads(out_json.read_text())
    with open(owner_dir / "insurance-owner-list.csv", newline="") as fh:
        ins_rows = list(csv.DictReader(fh))
    with open(owner_dir / "specialties-owner-list.csv", newline="") as fh:
        spec_rows = list(csv.DictReader(fh))
    owner_ins = [r for r in ins_rows if r["class"] == "owner"]
    assert len(owner_ins) == doc["orgs"]["org-a"]["insurance"]["counts"]["owner"]
    assert owner_ins[0]["name"] == SECRET_PLAN
    spec_owner = [r for r in spec_rows if r["class"] == "owner"]
    assert {r["name"] for r in spec_owner} == {SECRET_SPEC, SECRET_SUB}
    assert all(r["proposal"] for r in spec_owner)
    assert result["owner_rows_equal_csv"] is True


def test_proof_no_clinic_name_in_stdout_or_json(run_out):
    _, out_json, _, out = run_out
    text = out_json.read_text()
    for secret in (SECRET_PLAN, SECRET_SPEC, SECRET_SUB, "Workers Comp", "Ashcombe Open Access"):
        assert secret not in out
        assert secret not in text
    assert "org-a" in out          # ids and counts are fine


def test_proof_sha_is_stable(tmp_path, ins, vocab, capsys):
    a = proof.run(_orgs(), ins, vocab, tmp_path / "a.json", tmp_path / "o1", inputs_sha={"fixture": "0"})
    b = proof.run(_orgs(), ins, vocab, tmp_path / "b.json", tmp_path / "o2", inputs_sha={"fixture": "0"})
    assert a["run_sha256"] == b["run_sha256"]


def test_proof_refuses_a_non_local_database():
    with pytest.raises(SystemExit):
        proof.check_local_url("postgresql://u@db.example.com:5432/x")
    with pytest.raises(SystemExit):
        proof.check_local_url("postgresql://u@127.0.0.1:5432/rfx_geo_prod_base")
    proof.check_local_url("postgresql://postgres@127.0.0.1:54317/rfx_geo_prod_base")
