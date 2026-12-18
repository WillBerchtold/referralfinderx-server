"""`db upgrade-reference` when the new insurance list drops insurers: an insurer and its lines dropped together never
hold each other; a clinic's plan on a dropped line moves to the line the list names as its successor, or stays as the
clinic's own plan, unlinked, with every office answer it showed; a move that fails half way changes nothing. SQLite,
and a local Postgres when RFX_TEST_PG_URL is set."""
from __future__ import annotations

import dataclasses
import io
import os
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import insurer_reference
from app.admin import cli
from app.admin import reference as admin_reference
from app.models import (
    InsuranceNode,
    InsurancePlan,
    InsurerReference,
    Office,
    OfficeInsuranceNodeAnswer,
    OfficeInsuranceStatus,
    Organization,
)

PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()
SUCCESSORS = {"renamed-ins": "ashcombe-health", "renamed-ins.medicaid": "ashcombe-health.medicaid"}


def _run(url, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.skipif(
    not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)"))])
def url(request, tmp_path, monkeypatch):
    """A database holding the sample list, turned into an 'older' version that also had two insurers with a line
    each: one the new list names a successor for, one that simply ended."""
    real_load = insurer_reference.load

    def load(path=None):
        ref = real_load(path)
        return dataclasses.replace(ref, successors=dict(SUCCESSORS)) if ref.version == "sample.1" else ref

    monkeypatch.setattr(insurer_reference, "load", load)
    if request.param == "sqlite":
        u = f"sqlite:///{tmp_path / 'drop.db'}"
        server = name = None
    else:
        admin_url = make_url(PG_URL)
        name = f"rfx_drop_{uuid.uuid4().hex[:10]}"
        server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with server.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        u = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        assert _run(u, "db", "upgrade")[0] == 0
        assert _run(u, "db", "load-reference", "--insurance", "sample", "--without-centers")[0] == 0
        engine = create_engine(u)
        with engine.begin() as conn:
            conn.execute(text("UPDATE insurer_reference SET version = 'sample.0', sha256 = 'old'"))
            for iid, nm in (("ended-ins", "Ended Health"), ("renamed-ins", "Renamed Health")):
                conn.execute(text("INSERT INTO insurance_nodes (id, parent_id, level, name, insurer, line, kind, "
                                  f"states, official_ids) VALUES (:i, NULL, 'insurer', :n, :n, NULL, 'carrier', "
                                  f"{_states(conn)}, '{{}}')"), {"i": iid, "n": nm})
                conn.execute(text("INSERT INTO insurance_nodes (id, parent_id, level, name, insurer, line, kind, "
                                  f"states, official_ids) VALUES (:i, :p, 'line', :n, :ins, 'Medicaid', 'carrier', "
                                  f"{_states(conn)}, '{{}}')"),
                             {"i": f"{iid}.medicaid", "p": iid, "n": f"{nm} — Medicaid", "ins": nm})
        engine.dispose()
        yield u
    finally:
        if server is not None:
            with server.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            server.dispose()


def _states(conn):
    return "'[]'" if conn.dialect.name == "sqlite" else "'{}'"


def _clinic(u):
    """One clinic with two offices: a plan on each old line, a node answer on each old insurer for office 1, and
    office 2's own answer on the ended plan."""
    engine = create_engine(u)
    with Session(engine) as db, db.begin():
        db.add(Organization(id="org-1", name="Example Clinic", slug="ex"))
        db.flush()
        db.add_all([Office(id=oid, org_id="org-1", provider_name=f"Office {oid}") for oid in (1, 2)])
    with engine.begin() as conn:
        for pid, node, nm in ((1, "ended-ins.medicaid", "Ended Health — Medicaid"),
                              (2, "renamed-ins.medicaid", "Renamed Health — Medicaid")):
            conn.execute(text("INSERT INTO insurance_plans (id, org_id, name, sort_order, insurance_node_id, hidden) "
                              "VALUES (:i, 'org-1', :n, :i, :node, false)"), {"i": pid, "n": nm, "node": node})
        for node, status in (("ended-ins", "accepted"), ("renamed-ins", "declined")):
            conn.execute(text("INSERT INTO office_insurance_node_answers (org_id, office_id, node_id, status) "
                              "VALUES ('org-1', 1, :n, :s)"), {"n": node, "s": status})
        conn.execute(text("INSERT INTO office_insurance_status (office_id, plan_id, status) "
                          "VALUES (2, 1, 'declined')"))
    return engine


def test_an_insurer_dropped_with_its_lines_moves(url):
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    engine = create_engine(url)
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == ["sample.1"]
        assert db.get(InsuranceNode, "ended-ins") is None and db.get(InsuranceNode, "ended-ins.medicaid") is None
        assert db.get(InsuranceNode, "renamed-ins") is None
    engine.dispose()


def test_a_dropped_line_in_use_keeps_the_clinic_plan_and_its_answers(url):
    engine = _clinic(url)
    code, out, err = _run(url, "db", "upgrade-reference")                  # a dry run says what it would do
    assert code == 0, err
    assert "1 moved to the line that replaced theirs, 1 kept as the clinic's own" in out
    with Session(engine) as db:
        assert db.get(InsurancePlan, 1).insurance_node_id == "ended-ins.medicaid"
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    assert "1 moved to the line that replaced theirs, 1 kept as the clinic's own (unlinked, answers kept)" in out
    assert "2 office answers written onto those plans" in out
    assert "1 moved to the successor, 1 removed" in out
    with Session(engine) as db:
        ended, renamed = db.get(InsurancePlan, 1), db.get(InsurancePlan, 2)
        assert (ended.name, ended.insurance_node_id) == ("Ended Health — Medicaid", None)
        assert (renamed.name, renamed.insurance_node_id) == ("Ashcombe Health — Medicaid", "ashcombe-health.medicaid")
        rows = {(r.office_id, r.plan_id): r.status.value for r in db.scalars(select(OfficeInsuranceStatus))}
        # Office 1 read "accepted" (its insurer answer) on the ended plan and "declined" on the renamed one; office
        # 2's own answer stays as it was.
        assert rows == {(1, 1): "accepted", (2, 1): "declined", (1, 2): "declined"}
        answers = {(a.office_id, a.node_id): a.status for a in db.scalars(select(OfficeInsuranceNodeAnswer))}
        assert answers == {(1, "ashcombe-health"): "declined"}
        assert db.get(InsuranceNode, "ended-ins") is None
    engine.dispose()


def test_a_move_that_fails_half_way_changes_nothing(url, monkeypatch):
    engine = _clinic(url)

    def boom(*_a, **_k):
        raise RuntimeError("stopped half way")

    monkeypatch.setattr(admin_reference, "_children_first", boom)     # after the plans moved, before the deletes
    with pytest.raises(RuntimeError):
        _run(url, "db", "upgrade-reference", "--apply")
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == ["sample.0"]
        assert db.get(InsurancePlan, 1).insurance_node_id == "ended-ins.medicaid"
        assert db.get(InsurancePlan, 2).insurance_node_id == "renamed-ins.medicaid"
        assert db.scalars(select(OfficeInsuranceStatus)).all() and len(db.scalars(
            select(OfficeInsuranceStatus)).all()) == 1
        assert len(db.scalars(select(OfficeInsuranceNodeAnswer)).all()) == 2
        assert db.get(InsuranceNode, "ended-ins.medicaid") is not None
    engine.dispose()
