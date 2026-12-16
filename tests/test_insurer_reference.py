"""The vendored insurance tree and its tables.

    insurance_nodes(id text pk, parent_id fk NULL, level insurer|line|network|product, name, insurer, line|null,
        kind carrier|program, states text[], official_ids jsonb), unique (level, name)
    insurer_reference(version pk, sha256, loaded_at)
    insurance_plans.insurance_node_id (fk insurance_nodes, NULL-able), hidden (bool, default false), added_at
        (NULL-able), unique (org_id, insurance_node_id) where insurance_node_id is not null
    office_insurance_node_answers(id, org_id, office_id, node_id, status, verified_at), unique (office_id, node_id)

The loader's refusals and the models. Loading the tree into a database (`python -m app.admin db load-reference`)
is tested in tests/test_admin_reference.py.
"""
from __future__ import annotations

import importlib
import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import Base

from . import insurer_tree_fixture as fx

PLAN_COLUMNS = ("insurance_node_id", "hidden", "added_at")


def ref():
    return importlib.import_module("app.insurer_reference")


@pytest.fixture()
def fixture_file(tmp_path, monkeypatch):
    """The small reference, pinned for the test."""
    path = fx.write_reference(tmp_path / "insurance")
    monkeypatch.setattr(ref(), "PINNED_VERSION", fx.VERSION)
    monkeypatch.setattr(ref(), "PINNED_SHA256", fx.sha256_of(path))
    return path


# ---------------------------------------------------------------------------
# The loader.
# ---------------------------------------------------------------------------

def test_the_loader_reads_the_entries_and_their_checksum(fixture_file):
    r = ref().load(fixture_file)
    assert r.version == fx.VERSION and r.sha256 == fx.sha256_of(fixture_file)
    assert sorted(r.entries) == sorted(fx.BY_ID)
    assert r.entries["tidewell-program"] == {"id": "tidewell-program", "parent_id": "tidewell-program.insurer",
                                             "level": "line", "insurer": "Tidewell Program", "line": None,
                                             "name": "Tidewell Program", "kind": "program",
                                    "states": [], "official_ids": {}}
    assert [row["id"] for row in r.rows()] == [n["id"] for n in fx.nodes()]      # parents first


def test_the_loader_refuses_a_file_whose_side_checksum_differs(tmp_path):
    path = fx.write_reference(tmp_path)
    path.write_bytes(path.read_bytes().replace(b"Ashcombe", b"Ashcombf", 1))
    with pytest.raises(ref().ChecksumMismatch):
        ref().load(path)


def test_the_loader_refuses_a_file_with_no_side_file(tmp_path):
    with pytest.raises(ref().ChecksumMismatch):
        ref().load(fx.write_reference(tmp_path, side=False))


def test_the_loader_refuses_the_pinned_version_with_another_checksum(tmp_path, monkeypatch):
    path = fx.write_reference(tmp_path)
    monkeypatch.setattr(ref(), "PINNED_VERSION", fx.VERSION)
    monkeypatch.setattr(ref(), "PINNED_SHA256", "0" * 64)
    with pytest.raises(ref().ChecksumMismatch):
        ref().load(path)


def test_the_loader_refuses_an_inner_version_that_is_not_the_files_name(tmp_path):
    path = fx.write_reference(tmp_path, version="2026-01-01.1")
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["version"] = "2026-01-02.1"
    data = json.dumps(doc).encode()
    path.write_bytes(data)
    import hashlib
    (tmp_path / (path.name + ".sha256")).write_text(hashlib.sha256(data).hexdigest() + "\n")
    with pytest.raises(ref().ChecksumMismatch):
        ref().load(path)


@pytest.mark.parametrize("bad", [
    {"line": "Gold"},             # not one of the four lines
    {"kind": "pharmacy"},         # not carrier | program
    {"id": "ashcombe-health.medicare"},     # an id twice
    {"name": "Tidewell Program"},          # a name twice
])
def test_the_loader_refuses_an_entry_outside_the_contract(tmp_path, bad):
    entries = [dict(e) for e in fx.ENTRIES]
    entries[0] = {**entries[0], **bad}
    with pytest.raises(ref().ChecksumMismatch):
        ref().load(fx.write_reference(tmp_path, entries=entries))


def test_the_vendored_file_is_the_pinned_one():
    """The bytes in app/data/insurance/ are the invented tree and carry the pin."""
    r = ref().load()
    assert r.version == ref().PINNED_VERSION and r.sha256 == ref().PINNED_SHA256
    assert r.path.endswith(f"insurance-tree-{ref().PINNED_VERSION}.json")
    assert len(r.entries) == 16 and len({e["insurer"] for e in r.entries.values()}) == 7
    assert len(r.nodes) == 23


def test_in_state_insurers_come_first_then_by_insurer_and_line():
    rows = [dict(e) for e in fx.ENTRIES]
    # Tidewell Program has no states: national, so in every state.
    ordered = [r["id"] for r in ref().in_state_first(rows, {"WI"})]
    assert ordered == ["ashcombe-health.commercial", "ashcombe-health.medicare", "northfield-health-plan.medicaid",
                       "northfield-health-plan.duals", "tidewell-program", "bramblecote-health-plan.commercial"]
    ordered = [r["id"] for r in ref().in_state_first(rows, {"CA"})]
    assert ordered == ["bramblecote-health-plan.commercial", "tidewell-program", "ashcombe-health.commercial",
                       "ashcombe-health.medicare", "northfield-health-plan.medicaid", "northfield-health-plan.duals"]


def test_the_engines_side_file_name_is_read(tmp_path):
    """The engine writes `insurance-tree-<version>.sha256` (no .json); the vendored copy keeps that name."""
    path = fx.write_reference(tmp_path)
    side = tmp_path / (path.name + ".sha256")
    side.rename(path.with_suffix(".sha256"))
    assert ref().load(path).sha256 == fx.sha256_of(path)


# ---------------------------------------------------------------------------
# The models and the CLI guards.
# ---------------------------------------------------------------------------

def test_the_models_carry_the_reference_and_the_plan_columns():
    tables = Base.metadata.tables
    assert set(tables["insurance_nodes"].c.keys()) == {"id", "parent_id", "level", "name", "insurer", "line", "kind",
                                                       "states", "official_ids"}
    assert set(tables["insurer_reference"].c.keys()) == {"version", "sha256", "loaded_at"}
    assert "org_id" not in tables["insurance_nodes"].c and "org_id" not in tables["insurer_reference"].c
    plans = tables["insurance_plans"]
    assert set(PLAN_COLUMNS) <= set(plans.c.keys())
    assert plans.c.insurance_node_id.nullable and plans.c.added_at.nullable and not plans.c.hidden.nullable
    uq = next(i for i in plans.indexes if i.name == "uq_insurance_plans_org_insurance_node")
    assert uq.unique and [c.name for c in uq.columns] == ["org_id", "insurance_node_id"]
    assert str(uq.dialect_options["postgresql"]["where"]) == "insurance_node_id IS NOT NULL"


def test_sqlite_one_clinic_cannot_hold_one_insurer_line_twice(db_session, seeded):
    from app.models import InsurancePlan

    fx.seed_reference(db_session)
    org = seeded["org"]
    db_session.add(InsurancePlan(org_id=org.id, name=fx.BY_ID["ashcombe-health.commercial"]["name"],
                                 insurance_node_id="ashcombe-health.commercial"))
    db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(InsurancePlan(org_id=org.id, name="Ashcombe copy",
                                         insurance_node_id="ashcombe-health.commercial"))
            db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(InsurancePlan(org_id=org.id, name="Nowhere", insurance_node_id="not.on.the.list"))
            db_session.flush()
