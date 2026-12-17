"""`db upgrade-reference` from the U.S. insurance list us-2026.3 to the current one, where filings of one brand became
one insurer under its everyday name: a clinic's plan on a merged insurer's line moves to the same line of the insurer
it joined (named in the list's successors); a plan on a Blue line for several states, split among each state's own
plan, stays as the clinic's own, unlinked; a plan on a kept id stays linked. SQLite, and a local Postgres when
RFX_TEST_PG_URL is set. The us-2026.3 file is kept compressed in tests/data."""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import shutil
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import insurer_reference
from app.admin import cli
from app.models import InsurancePlan, InsurerReference, Office, Organization

PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()
OLD = Path(__file__).parent / "data" / "insurance-tree-us-2026.3.json.gz"
PLANS = {   # plan id: (old line, its name in us-2026.3)
    1: ("celtic.commercial", "Celtic Insurance Company — Commercial"),
    2: ("community-insurance.commercial", "Community Insurance Company — Commercial"),
    3: ("blue-cross-and-blue-shield-of-illinois-nm-ok-tx.medicare",
        "Blue Cross and Blue Shield of IL, NM, OK, TX — Medicare"),
    4: ("blue-cross-and-blue-shield-of-florida.commercial", "Blue Cross and Blue Shield of Florida — Commercial"),
    5: ("aetna.medicaid", "Aetna — Medicaid"),
}


def _run(url, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.skipif(
    not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)"))])
def url(request, tmp_path, monkeypatch):
    """A database holding us-2026.3 with one clinic and a plan on each line of PLANS; the current list vendored."""
    lists = tmp_path / "insurance"
    lists.mkdir()
    body = gzip.decompress(OLD.read_bytes())
    old_sha = hashlib.sha256(body).hexdigest()
    (lists / "insurance-tree-us-2026.3.json").write_bytes(body)
    (lists / "insurance-tree-us-2026.3.sha256").write_text(f"{old_sha}  insurance-tree-us-2026.3.json\n")
    current = insurer_reference.file_of("us")
    for f in (current, current.with_suffix(".sha256")):
        shutil.copy(f, lists / f.name)
    monkeypatch.setattr(insurer_reference, "INSURANCE_DIR", lists)
    new = insurer_reference.LISTS["us"]
    monkeypatch.setitem(insurer_reference.LISTS, "us", ("us-2026.3", old_sha))
    if request.param == "sqlite":
        u = f"sqlite:///{tmp_path / 'us.db'}"
        server = name = None
    else:
        admin_url = make_url(PG_URL)
        name = f"rfx_us_{uuid.uuid4().hex[:10]}"
        server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with server.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        u = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        assert _run(u, "db", "upgrade")[0] == 0
        code, out, err = _run(u, "db", "load-reference", "--insurance", "us", "--without-centers")
        assert code == 0, err
        engine = create_engine(u)
        with Session(engine) as db, db.begin():
            db.add(Organization(id="org-1", name="Example Clinic", slug="ex"))
            db.flush()
            db.add(Office(id=1, org_id="org-1", provider_name="Office 1"))
        with engine.begin() as conn:
            for pid, (node, nm) in PLANS.items():
                conn.execute(text("INSERT INTO insurance_plans (id, org_id, name, sort_order, insurance_node_id, "
                                  "hidden) VALUES (:i, 'org-1', :n, :i, :node, false)"),
                             {"i": pid, "n": nm, "node": node})
        engine.dispose()
        monkeypatch.setitem(insurer_reference.LISTS, "us", new)
        yield u
    finally:
        if server is not None:
            with server.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            server.dispose()


def test_the_upgrade_from_us_2026_3_moves_merged_insurers_and_keeps_split_blue_plans(url):
    code, out, err = _run(url, "db", "upgrade-reference", "--apply")
    assert code == 0, err
    assert "3 moved to the line that replaced theirs, 1 kept as the clinic's own (unlinked, answers kept)" in out
    engine = create_engine(url)
    with Session(engine) as db:
        assert db.scalars(select(InsurerReference.version)).all() == [insurer_reference.LISTS["us"][0]]
        got = {p.id: (p.name, p.insurance_node_id) for p in db.scalars(select(InsurancePlan))}
    engine.dispose()
    assert got == {
        1: ("Ambetter — Commercial", "ambetter.commercial"),
        2: ("Anthem — Commercial", "anthem.commercial"),
        3: ("Blue Cross and Blue Shield of IL, NM, OK, TX — Medicare", None),
        4: ("Florida Blue — Commercial", "florida-blue.commercial"),
        5: ("Aetna — Medicaid", "aetna.medicaid"),
    }


def test_no_id_takes_a_name_another_id_held_in_us_2026_3():
    """The upgrade adds and renames nodes before it removes dropped ones, and a node's name is unique per level."""
    import json
    old = json.loads(gzip.decompress(OLD.read_bytes()))
    held = {(n["level"], n["name"]): n["id"] for n in old["nodes"]}
    new = insurer_reference.reference("us").rows()
    assert not [n["id"] for n in new if held.get((n["level"], n["name"]), n["id"]) != n["id"]]
