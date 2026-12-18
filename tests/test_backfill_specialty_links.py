"""The clinic backfill for specialty links.

Run by hand: gives existing clinic rows their specialty links and catalog keys.
Never touches a row that already has a link. Dry run by default.

Fictional fixture data only.
"""
from __future__ import annotations

import json
import os

import backfill_specialty_links as B
import pytest

from app import vocabulary as V
from app.models import (
    DirectoryGroup,
    Office,
    OfficeSpecialty,
    Organization,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderSpecialty,
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
    Tag,
)

from ._schema_template import create_schema
from ._specialty_links import turn_on_specialty_links


def _grant(org) -> None:
    org.specialty_links = True


def _org(db, name, slug, **kw) -> Organization:
    o = Organization(name=name, slug=slug, **kw)
    _grant(o)
    db.add(o)
    db.flush()
    return o


def _spec(db, org, name, **kw) -> Specialty:
    r = Specialty(org_id=org.id, name=name, **kw)
    db.add(r)
    db.flush()
    return r


def _office(db, org, provider, text) -> Office:
    o = Office(org_id=org.id, provider_name=provider, specialty=text, location="Fixture Town")
    db.add(o)
    db.flush()
    return o


def _group(db, org, name="Fixture Group") -> DirectoryGroup:
    g = DirectoryGroup(org_id=org.id, name=name)
    db.add(g)
    db.flush()
    return g


def run(db, tmp_path=None, **kw):
    lines: list[str] = []
    kw.setdefault("execute", True)
    report = B.backfill_db(db, out=lines.append, **kw)
    db.expire_all()
    return report, lines


def _links(db, model, org_id, col, row_id):
    return (
        db.query(model)
        .filter(model.org_id == org_id, getattr(model, col) == row_id)
        .order_by(model.position)
        .all()
    )


def test_cardiology_office_gets_one_main_link(db_session, tmp_path):
    db = db_session
    org = _org(db, "Fixture Backfill Clinic", "fixture-backfill-clinic")
    _spec(db, org, "Cardiology")
    o = _office(db, org, "Fixture Heart Office", "Cardiology")
    db.commit()

    ledger_file = tmp_path / "ledger.json"
    _, lines = run(db, ledger_path=str(ledger_file))
    links = _links(db, OfficeSpecialty, org.id, "office_id", o.id)
    assert len(links) == 1 and links[0].is_main is True
    db.refresh(o)
    cardio = db.query(Specialty).filter_by(org_id=org.id, name="Cardiology").one()
    assert o.specialty_id == cardio.id == links[0].specialty_id
    assert cardio.vocab_key == "specialty:cardiology"
    assert any(f"1 orgs changed; ledger {ledger_file}" in ln for ln in lines)


def test_joint_splits_pt_ot_and_keep_text(db_session, tmp_path):
    db = db_session
    org = _org(db, "Fixture PT Clinic", "fixture-pt-clinic")
    a = _office(db, org, "Fixture PT Office", "PT/OT")
    b = _office(db, org, "Fixture OT Office", "OT/PT")
    db.commit()

    run(db)
    la = _links(db, OfficeSpecialty, org.id, "office_id", a.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in la] == [
        (db.query(Specialty).filter_by(org_id=org.id, name="Physical Therapy").one().id, True),
        (db.query(Specialty).filter_by(org_id=org.id, name="Occupational Therapy").one().id, False),
    ]
    db.refresh(a)
    assert a.specialty == "Physical Therapy"
    lb = _links(db, OfficeSpecialty, org.id, "office_id", b.id)
    names = [
        (db.get(Specialty, l.specialty_id).name, bool(l.is_main)) for l in lb
    ]
    assert names == [("Occupational Therapy", True), ("Physical Therapy", False)]
    db.refresh(b)
    assert b.specialty == "Occupational Therapy"

    # --keep-text keeps the typed text and only sets the id.
    org2 = _org(db, "Fixture PT Clinic Two", "fixture-pt-clinic-two")
    c = _office(db, org2, "Fixture PT Office Two", "PT/OT")
    db.commit()
    run(db, org_id=org2.id, keep_text=True)
    db.refresh(c)
    assert c.specialty == "PT/OT"
    lc = _links(db, OfficeSpecialty, org2.id, "office_id", c.id)
    assert len(lc) == 2 and sum(1 for l in lc if l.is_main) == 1
    pt = db.query(Specialty).filter_by(org_id=org2.id, name="Physical Therapy").one()
    assert c.specialty_id == pt.id


def test_pulmolonogy_and_hem_onc_split_with_right_main(db_session):
    db = db_session
    org = _org(db, "Fixture Split Clinic", "fixture-split-clinic")
    a = _office(db, org, "Fixture Lung Office", "Pulmolonogy/Sleep Medicine")
    b = _office(db, org, "Fixture Blood Office", "Hematology and Oncology")
    db.commit()

    run(db)
    names_a = [(db.get(Specialty, l.specialty_id).name, bool(l.is_main))
               for l in _links(db, OfficeSpecialty, org.id, "office_id", a.id)]
    assert names_a == [("Pulmonology", True), ("Sleep Medicine", False)]
    names_b = [(db.get(Specialty, l.specialty_id).name, bool(l.is_main))
               for l in _links(db, OfficeSpecialty, org.id, "office_id", b.id)]
    assert names_b == [("Hematology", True), ("Oncology", False)]


def test_obgyn_rewritten_and_old_row_made_inactive(db_session):
    db = db_session
    org = _org(db, "Fixture OB Clinic", "fixture-ob-clinic")
    old = _spec(db, org, "OBGYN")
    assert old.vocab_key is None
    o = _office(db, org, "Fixture OB Office", "OBGYN")
    db.commit()

    _, lines = run(db)
    db.refresh(o)
    assert o.specialty == "Obstetrics and Gynecology"
    canon = db.query(Specialty).filter_by(org_id=org.id, name="Obstetrics and Gynecology").one()
    assert canon.vocab_key == "specialty:obstetrics-and-gynecology"
    assert o.specialty_id == canon.id
    # The replaces-only row is never keyed, and now nothing points at it.
    db.refresh(old)
    assert old.vocab_key is None
    assert old.is_active is False
    assert any("OBGYN" in ln for ln in lines)


def test_practice_provider_subspecialty_split_and_combined_row_retired(db_session):
    db = db_session
    org = _org(db, "Fixture Group Clinic", "fixture-group-clinic")
    combined = _spec(db, org, "Hematology and Oncology")
    g = _group(db, org)
    p = Practice(org_id=org.id, group_id=g.id, name="Fixture Hem Practice", specialty_id=combined.id)
    v = Provider(org_id=org.id, full_name="Fixture Hem Person", specialty_id=combined.id)
    s = Subspecialty(org_id=org.id, name="Fixture Hem Sub", specialty_id=combined.id)
    db.add_all([p, v, s])
    db.flush()
    db.commit()

    run(db)
    heme = db.query(Specialty).filter_by(org_id=org.id, name="Hematology").one()
    onco = db.query(Specialty).filter_by(org_id=org.id, name="Oncology").one()
    for model, col, row in ((PracticeSpecialty, "practice_id", p),
                            (ProviderSpecialty, "provider_id", v),
                            (SubspecialtySpecialty, "subspecialty_id", s)):
        links = _links(db, model, org.id, col, row.id)
        assert [(l.specialty_id, bool(l.is_main)) for l in links] == [(heme.id, True), (onco.id, False)], model
    db.refresh(p)
    db.refresh(v)
    db.refresh(s)
    assert (p.specialty_id, v.specialty_id, s.specialty_id) == (heme.id, heme.id, heme.id)
    db.refresh(combined)
    assert combined.is_active is False  # retired, never deleted
    assert db.get(Specialty, combined.id) is not None


def test_row_with_any_link_is_untouched_and_rerun_adds_nothing(db_session):
    db = db_session
    org = _org(db, "Fixture Linked Clinic", "fixture-linked-clinic")
    cardio = _spec(db, org, "Cardiology")
    derm = _spec(db, org, "Dermatology")
    o = _office(db, org, "Fixture Already Linked", "Cardiology")
    db.flush()
    db.add(OfficeSpecialty(org_id=org.id, office_id=o.id, specialty_id=cardio.id,
                           is_main=True, position=0))
    ended = _office(db, org, "Fixture Ended Link", "Dermatology")
    db.flush()
    from datetime import datetime, timezone

    db.add(OfficeSpecialty(org_id=org.id, office_id=ended.id, specialty_id=derm.id,
                           is_main=False, position=0,
                           ended_at=datetime(2026, 10, 1, tzinfo=timezone.utc)))
    db.commit()
    before = (o.specialty, ended.specialty)

    _, lines = run(db)
    db.refresh(o)
    db.refresh(ended)
    assert (o.specialty, ended.specialty) == before
    assert len(_links(db, OfficeSpecialty, org.id, "office_id", o.id)) == 1
    assert len(_links(db, OfficeSpecialty, org.id, "office_id", ended.id)) == 1

    n_links = db.query(OfficeSpecialty).filter_by(org_id=org.id).count()
    n_spec = db.query(Specialty).filter_by(org_id=org.id).count()
    _, lines2 = run(db)
    assert db.query(OfficeSpecialty).filter_by(org_id=org.id).count() == n_links
    assert db.query(Specialty).filter_by(org_id=org.id).count() == n_spec
    # A re-run that changes nothing says so exactly.
    assert any("Nothing to do: 0 orgs changed" in ln for ln in lines2)
    assert not any("orgs changed; ledger" in ln for ln in lines2)


def test_interrupted_run_leaves_first_org_done_and_rerun_finishes(db_session, monkeypatch):
    db = db_session
    org_a = _org(db, "Fixture First Clinic", "fixture-first-clinic")
    org_b = _org(db, "Fixture Second Clinic", "fixture-second-clinic")
    _spec(db, org_a, "Cardiology")
    _spec(db, org_b, "Cardiology")
    a = _office(db, org_a, "Fixture First Office", "Cardiology")
    b = _office(db, org_b, "Fixture Second Office", "Cardiology")
    db.commit()

    real = B._process_org

    def flaky(dbs, o, ctx):
        if o.id == org_b.id:
            raise RuntimeError("simulated outage in the second org")
        return real(dbs, o, ctx)

    monkeypatch.setattr(B, "_process_org", flaky)
    with pytest.raises(RuntimeError):
        B.backfill_db(db, execute=True, out=lambda ln: None)
    assert len(_links(db, OfficeSpecialty, org_a.id, "office_id", a.id)) == 1
    assert _links(db, OfficeSpecialty, org_b.id, "office_id", b.id) == []

    monkeypatch.setattr(B, "_process_org", real)
    run(db)
    assert len(_links(db, OfficeSpecialty, org_b.id, "office_id", b.id)) == 1


def test_unknown_name_gets_its_own_row_text_unchanged(db_session):
    db = db_session
    org = _org(db, "Fixture Unknown Clinic", "fixture-unknown-clinic")
    o = _office(db, org, "Fixture Odd Office", "Mystery Specialty")
    db.commit()

    _, lines = run(db)
    own = db.query(Specialty).filter_by(org_id=org.id, name="Mystery Specialty").one()
    assert own.vocab_key is None
    links = _links(db, OfficeSpecialty, org.id, "office_id", o.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in links] == [(own.id, True)]
    db.refresh(o)
    assert o.specialty == "Mystery Specialty" and o.specialty_id == own.id
    assert any("Mystery Specialty" in ln for ln in lines)


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_name_never_created_stays_unlinked(db_session):
    db = db_session
    org = _org(db, "Fixture Reserved Clinic", "fixture-reserved-clinic")
    o = _office(db, org, "Fixture Xray Office", "Radiology")
    db.commit()

    _, lines = run(db)
    assert db.query(Specialty).filter_by(org_id=org.id, name="Radiology").count() == 0
    assert _links(db, OfficeSpecialty, org.id, "office_id", o.id) == []
    db.refresh(o)
    assert o.specialty == "Radiology" and o.specialty_id is None
    assert any("Radiology" in ln for ln in lines)


def test_hospice_palliative_never_split(db_session):
    db = db_session
    org = _org(db, "Fixture Hospice Clinic", "fixture-hospice-clinic")
    o = _office(db, org, "Fixture Hospice Office", "Hospice/Palliative")
    q = _office(db, org, "Fixture Limb Office", "Orthotics and Prosthetics")
    db.commit()

    run(db)
    # Hospice/Palliative is a spelling of the one specialty Hospice and Palliative Care -- still one link, never split.
    for office, text in ((o, "Hospice and Palliative Care"), (q, "Orthotics and Prosthetics")):
        links = _links(db, OfficeSpecialty, org.id, "office_id", office.id)
        assert len(links) == 1 and links[0].is_main is True
        own = db.get(Specialty, links[0].specialty_id)
        assert own.name == text
        db.refresh(office)
        assert office.specialty == text


def test_two_keyless_cardiology_rows_both_stay_null(db_session):
    db = db_session
    org = _org(db, "Fixture Dup Clinic", "fixture-dup-clinic")
    r1 = _spec(db, org, "Cardiology")
    r2 = _spec(db, org, "cardiology")
    db.commit()

    _, lines = run(db)
    db.refresh(r1)
    db.refresh(r2)
    assert r1.vocab_key is None and r2.vocab_key is None
    assert any("Cardiology" in ln for ln in lines)


def test_held_skipped_core_always_skipped_include_held_runs(db_session):
    db = db_session
    held = Organization(name="Fixture Held Clinic", slug="fixture-held-clinic")
    db.add(held)
    db.flush()
    core = Organization(name="Fixture Core", slug="fixture-core", kind="core")
    _grant(core)
    db.add(core)
    db.flush()
    open_ = _org(db, "Fixture Open Clinic", "fixture-open-clinic")
    for org in (held, core, open_):
        _spec(db, org, "Cardiology")
    h_off = _office(db, held, "Fixture Held Office", "Cardiology")
    c_off = _office(db, core, "Fixture Core Office", "Cardiology")
    x_off = _office(db, open_, "Fixture Open Office", "Cardiology")
    db.commit()

    _, lines = run(db)
    assert _links(db, OfficeSpecialty, held.id, "office_id", h_off.id) == []
    assert _links(db, OfficeSpecialty, core.id, "office_id", c_off.id) == []
    assert len(_links(db, OfficeSpecialty, open_.id, "office_id", x_off.id)) == 1
    blob = "\n".join(lines)
    assert "Fixture Held Clinic" in blob and "Fixture Core" in blob

    run(db, org_id=held.id, include_held=True)
    assert len(_links(db, OfficeSpecialty, held.id, "office_id", h_off.id)) == 1

    # Core stays skipped even when named.
    run(db, org_id=core.id, include_held=True)
    assert _links(db, OfficeSpecialty, core.id, "office_id", c_off.id) == []


def test_null_like_text_is_no_specialty(db_session):
    db = db_session
    org = _org(db, "Fixture Null Clinic", "fixture-null-clinic")
    offices = [_office(db, org, f"Fixture Null Office {i}", text)
               for i, text in enumerate(["null", "NULL", "none", "N/A", "  ", ""])]
    db.commit()

    _, lines = run(db)
    for o in offices:
        assert _links(db, OfficeSpecialty, org.id, "office_id", o.id) == []
    assert db.query(Specialty).filter_by(org_id=org.id).count() == 0
    assert any("no specialty" in ln.lower() for ln in lines)


def test_tag_keys_follow_tag_type(db_session):
    db = db_session
    org = _org(db, "Fixture Tag Clinic", "fixture-tag-clinic")
    vocab = V.load()
    sub_canon = next(e.canonical for e in vocab.entries
                     if e.kind == "subspecialty" and e.rule == "canonical" and not e.reserved)
    proc_canon = next(e.canonical for e in vocab.entries
                      if e.kind == "procedure" and e.rule == "canonical" and not e.reserved)
    sub_entry = next(e for e in vocab.entries if e.kind == "subspecialty" and e.canonical == sub_canon)
    proc_entry = next(e for e in vocab.entries if e.kind == "procedure" and e.canonical == proc_canon)
    t1 = Tag(org_id=org.id, tag_type="subspecialty", name=sub_canon)
    t2 = Tag(org_id=org.id, tag_type="procedure", name=proc_canon)
    db.add_all([t1, t2])
    db.commit()

    run(db)
    db.refresh(t1)
    db.refresh(t2)
    assert t1.vocab_key == sub_entry.key
    assert t2.vocab_key == proc_entry.key


def test_main_column_equals_main_link_everywhere(db_session):
    db = db_session
    org = _org(db, "Fixture Main Clinic", "fixture-main-clinic")
    _spec(db, org, "Hematology and Oncology")
    _spec(db, org, "Cardiology")
    g = _group(db, org)
    offices = [_office(db, org, f"Fixture Main Office {i}", text)
               for i, text in enumerate(["Cardiology", "PT/OT", "OBGYN"])]
    combo = db.query(Specialty).filter_by(org_id=org.id, name="Hematology and Oncology").one()
    p = Practice(org_id=org.id, group_id=g.id, name="Fixture Main Practice", specialty_id=combo.id)
    v = Provider(org_id=org.id, full_name="Fixture Main Person", specialty_id=combo.id)
    s = Subspecialty(org_id=org.id, name="Fixture Main Sub", specialty_id=combo.id)
    db.add_all([p, v, s])
    db.commit()

    run(db)
    for o in offices:
        mains = [l for l in _links(db, OfficeSpecialty, org.id, "office_id", o.id) if l.is_main]
        assert len(mains) == 1
        db.refresh(o)
        assert o.specialty_id == mains[0].specialty_id
    for model, col, row in ((PracticeSpecialty, "practice_id", p),
                            (ProviderSpecialty, "provider_id", v),
                            (SubspecialtySpecialty, "subspecialty_id", s)):
        mains = [l for l in _links(db, model, org.id, col, row.id) if l.is_main]
        assert len(mains) == 1
        db.refresh(row)
        assert row.specialty_id == mains[0].specialty_id


def test_undo_restores_before_values_and_removes_added_rows(db_session, tmp_path):
    db = db_session
    org = _org(db, "Fixture Undo Clinic", "fixture-undo-clinic")
    old = _spec(db, org, "OBGYN")
    o = _office(db, org, "Fixture Undo Office", "OBGYN")
    u = _office(db, org, "Fixture Undo Odd Office", "Mystery Specialty")
    db.commit()
    ledger_file = tmp_path / "ledger.json"

    run(db, ledger_path=ledger_file)
    db.query(Specialty).filter_by(org_id=org.id, name="Obstetrics and Gynecology").one()
    db.query(Specialty).filter_by(org_id=org.id, name="Mystery Specialty").one()
    assert db.query(OfficeSpecialty).filter_by(org_id=org.id).count() == 2
    payload = json.loads(ledger_file.read_text())
    assert payload["dry_run"] is False
    assert any(c["table"] == "offices" for c in payload["changes"])

    B.undo_db(db, payload, execute=True, out=lambda ln: None)
    db.expire_all()
    db.refresh(o)
    db.refresh(u)
    db.refresh(old)
    assert (o.specialty, o.specialty_id) == ("OBGYN", None)
    assert (u.specialty, u.specialty_id) == ("Mystery Specialty", None)
    assert db.query(OfficeSpecialty).filter_by(org_id=org.id).count() == 0
    assert db.query(Specialty).filter_by(org_id=org.id, name="Obstetrics and Gynecology").count() == 0
    assert db.query(Specialty).filter_by(org_id=org.id, name="Mystery Specialty").count() == 0
    assert old.is_active is True and old.vocab_key is None


def test_undo_refuses_when_a_ledgered_row_changed_since(db_session, tmp_path):
    db = db_session
    org = _org(db, "Fixture Undo Guard Clinic", "fixture-undo-guard-clinic")
    o = _office(db, org, "Fixture Guard Office", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "ledger.json"
    run(db, ledger_path=ledger_file)
    payload = json.loads(ledger_file.read_text())

    db.refresh(o)
    o.specialty = "Edited Since"
    db.commit()
    with pytest.raises(B.Refused):
        B.undo_db(db, payload, execute=True, out=lambda ln: None)
    db.expire_all()
    db.refresh(o)
    assert o.specialty == "Edited Since"
    assert db.query(OfficeSpecialty).filter_by(org_id=org.id).count() == 1


def test_cli_refusals(tmp_path, monkeypatch):
    monkeypatch.setenv("RFX_BACKFILL_ALLOW_SQLITE", "1")
    monkeypatch.chdir(tmp_path)  # the dry run writes its ledger beside cwd
    url = f"sqlite:///{tmp_path}/t.db"
    from sqlalchemy import create_engine

    from app.db import Base

    engine = create_engine(url)
    create_schema(engine)
    engine.dispose()
    assert B.main(["--db-url", url]) == 0  # dry run, empty database
    assert B.main(["--db-url", url, "--master"]) != 0  # --master is refused
    assert B.main(["--db-url", url, "--undo-from", str(tmp_path / "missing.json"),
                   "--execute"]) != 0
    ledger = tmp_path / "dry.json"
    ledger.write_text(json.dumps({"dry_run": True}))
    assert B.main(["--db-url", url, "--undo-from", str(ledger), "--execute"]) != 0


def test_cli_sqlite_refused_outside_tests(tmp_path, monkeypatch):
    monkeypatch.delenv("RFX_BACKFILL_ALLOW_SQLITE", raising=False)
    assert B.main(["--db-url", f"sqlite:///{tmp_path}/t.db", "--execute"]) != 0


# --- ledger, undo and report guards ---


def test_interrupted_run_writes_partial_ledger_with_truthful_line(db_session, tmp_path, monkeypatch):
    """the ledger is written before the first org and rewritten after
    each org commits; the closing line tells the truth."""
    db = db_session
    org_a = _org(db, "Fixture Partial Clinic A", "fixture-partial-clinic-a")
    org_b = _org(db, "Fixture Partial Clinic B", "fixture-partial-clinic-b")
    _spec(db, org_a, "Cardiology")
    _spec(db, org_b, "Cardiology")
    a = _office(db, org_a, "Fixture Partial Office A", "Cardiology")
    b = _office(db, org_b, "Fixture Partial Office B", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "partial.json"

    real = B._process_org

    def flaky(dbs, o, ctx):
        if o.id == org_b.id:
            raise RuntimeError("simulated outage in the second org")
        return real(dbs, o, ctx)

    monkeypatch.setattr(B, "_process_org", flaky)
    lines: list[str] = []
    with pytest.raises(RuntimeError):
        B.backfill_db(db, execute=True, ledger_path=str(ledger_file), out=lines.append)
    monkeypatch.setattr(B, "_process_org", real)

    assert ledger_file.exists()  # org A committed: its entries are on disk
    payload = json.loads(ledger_file.read_text())
    assert payload["complete"] is False
    assert org_a.id in payload["org_ids"] and org_b.id not in payload["org_ids"]
    blob = "\n".join(lines)
    assert "1 orgs changed" in blob and str(ledger_file) in blob
    assert "RuntimeError" in blob  # The error type is printed

    # The partial ledger undoes exactly org A; org B is untouched.
    B.undo_db(db, payload, execute=True, out=lambda ln: None)
    db.expire_all()
    assert _links(db, OfficeSpecialty, org_a.id, "office_id", a.id) == []
    db.refresh(a)
    assert (a.specialty, a.specialty_id) == ("Cardiology", None)
    assert _links(db, OfficeSpecialty, org_b.id, "office_id", b.id) == []


def test_successful_run_closes_with_org_count_and_ledger_path(db_session, tmp_path):
    """the closing line says how many orgs changed and where."""
    db = db_session
    org = _org(db, "Fixture Closing Clinic", "fixture-closing-clinic")
    _spec(db, org, "Cardiology")
    _office(db, org, "Fixture Closing Office", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "closing.json"

    _, lines = run(db, ledger_path=str(ledger_file))
    payload = json.loads(ledger_file.read_text())
    assert payload["complete"] is True
    assert any(f"1 orgs changed; ledger {ledger_file}" in ln for ln in lines)


def test_undo_refuses_new_office_pointing_at_added_row(db_session, tmp_path):
    """an added row referenced by anything outside the ledger stops
    the whole undo; nothing is written."""
    db = db_session
    org = _org(db, "Fixture Undo Ref Clinic", "fixture-undo-ref-clinic")
    o = _office(db, org, "Fixture Undo Ref Office", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "ledger.json"
    run(db, ledger_path=str(ledger_file))
    payload = json.loads(ledger_file.read_text())
    cardio = db.query(Specialty).filter_by(org_id=org.id, name="Cardiology").one()

    g = Office(org_id=org.id, provider_name="Fixture Late Office",
               specialty="Cardiology", location="Fixture Town", specialty_id=cardio.id)
    db.add(g)
    db.flush()
    db.add(OfficeSpecialty(org_id=org.id, office_id=g.id, specialty_id=cardio.id,
                           is_main=True, position=0))
    db.commit()

    with pytest.raises(B.Refused):
        B.undo_db(db, payload, execute=True, out=lambda ln: None)
    db.expire_all()
    # Nothing was written: the old office keeps its link, the new one its own.
    assert len(_links(db, OfficeSpecialty, org.id, "office_id", o.id)) == 1
    assert len(_links(db, OfficeSpecialty, org.id, "office_id", g.id)) == 1
    db.refresh(g)
    assert g.specialty_id == cardio.id


def test_undo_refuses_extra_link_on_ledgered_row(db_session, tmp_path):
    """links added since to a ledgered row stop the undo."""
    db = db_session
    org = _org(db, "Fixture Undo Link Clinic", "fixture-undo-link-clinic")
    o = _office(db, org, "Fixture Undo Link Office", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "ledger.json"
    run(db, ledger_path=str(ledger_file))
    payload = json.loads(ledger_file.read_text())
    db.refresh(o)
    other = _spec(db, org, "Dermatology")
    db.add(OfficeSpecialty(org_id=org.id, office_id=o.id, specialty_id=other.id,
                           is_main=False, position=1))
    db.commit()

    with pytest.raises(B.Refused):
        B.undo_db(db, payload, execute=True, out=lambda ln: None)
    db.expire_all()
    assert len(_links(db, OfficeSpecialty, org.id, "office_id", o.id)) == 2


def test_duplicate_keyless_same_name_creates_and_links_nothing(db_session):
    """two keyless same-name rows plus an office on that name: no
    third row, no link, printed under 'duplicates to merge first'."""
    db = db_session
    org = _org(db, "Fixture Merge First Clinic", "fixture-merge-first-clinic")
    _spec(db, org, "Cardiology")
    _spec(db, org, "cardiology")
    o = _office(db, org, "Fixture Merge First Office", "Cardiology")
    db.commit()

    _, lines = run(db)
    assert db.query(Specialty).filter_by(org_id=org.id).count() == 2
    assert _links(db, OfficeSpecialty, org.id, "office_id", o.id) == []
    db.refresh(o)
    assert o.specialty_id is None
    assert any("duplicates to merge first" in ln and "x2" in ln for ln in lines)


def test_unknown_matching_own_row_is_printed_text_untouched(db_session):
    """an unknown name that matches the org's own row is printed,
    linked to that row, and its capitals never change."""
    db = db_session
    org = _org(db, "Fixture Own Row Clinic", "fixture-own-row-clinic")
    own = _spec(db, org, "mystery specialty")
    o = _office(db, org, "Fixture Own Row Office", "Mystery Specialty")
    db.commit()

    _, lines = run(db)
    links = _links(db, OfficeSpecialty, org.id, "office_id", o.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in links] == [(own.id, True)]
    db.refresh(o)
    assert o.specialty == "Mystery Specialty" and o.specialty_id == own.id
    assert any("Mystery Specialty" in ln for ln in lines)


def test_non_office_row_without_vocab_hit_keeps_its_own_row(db_session):
    """a provider whose catalog name has no vocabulary hit stays on
    its own row (never re-pointed by case)."""
    db = db_session
    org = _org(db, "Fixture Keep Own Clinic", "fixture-keep-own-clinic")
    _spec(db, org, "Foo Care")
    low = _spec(db, org, "foo care")
    v = Provider(org_id=org.id, full_name="Fixture Keep Own Person", specialty_id=low.id)
    db.add(v)
    db.commit()

    run(db)
    db.refresh(v)
    assert v.specialty_id == low.id
    assert len(_links(db, ProviderSpecialty, org.id, "provider_id", v.id)) == 1


def test_blank_text_office_with_specialty_id_is_linked(db_session):
    """an office with blank text but a catalog id links through it;
    blank texts count on the no-specialty line."""
    db = db_session
    org = _org(db, "Fixture Blank Id Clinic", "fixture-blank-id-clinic")
    cardio = _spec(db, org, "Cardiology")
    linked = Office(org_id=org.id, provider_name="Fixture Blank Office", specialty="",
                    location="Fixture Town", specialty_id=cardio.id)
    blank = _office(db, org, "Fixture Blank No Id Office", "")
    db.add(linked)
    db.commit()

    _, lines = run(db)
    got = _links(db, OfficeSpecialty, org.id, "office_id", linked.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in got] == [(cardio.id, True)]
    assert _links(db, OfficeSpecialty, org.id, "office_id", blank.id) == []
    assert any("no specialty" in ln.lower() for ln in lines)


def test_joint_named_catalog_row_stays_keyless(db_session):
    """only rule == 'canonical' entries key rows; a 'PT/OT' row
    never gains a joint: key."""
    db = db_session
    org = _org(db, "Fixture Joint Key Clinic", "fixture-joint-key-clinic")
    row = _spec(db, org, "PT/OT")
    db.commit()

    run(db)
    db.refresh(row)
    assert row.vocab_key is None


def test_report_is_per_org_and_per_kind(db_session):
    """the report prints one block per row kind in every org."""
    db = db_session
    org = _org(db, "Fixture Kind Report Clinic", "fixture-kind-report-clinic")
    _spec(db, org, "Cardiology")
    combo = _spec(db, org, "Hematology and Oncology")
    _office(db, org, "Fixture Kind Office", "Cardiology")
    g = _group(db, org)
    p = Practice(org_id=org.id, group_id=g.id, name="Fixture Kind Practice",
                 specialty_id=combo.id)
    db.add(p)
    db.commit()

    _, lines = run(db)
    blob = "\n".join(lines)
    assert "Fixture Kind Report Clinic" in blob
    for kind in ("offices", "practices", "providers", "subspecialties"):
        assert kind in blob


def test_execute_requires_ledger_dir_and_refuses_repo_dir(tmp_path, monkeypatch):
    """--execute refuses without --ledger-dir; a ledger dir inside
    the git repo is refused (ledgers hold clinic data)."""
    import backfill_specialty_links as B2

    monkeypatch.setenv("RFX_BACKFILL_ALLOW_SQLITE", "1")
    url = f"sqlite:///{tmp_path}/t.db"
    from sqlalchemy import create_engine

    from app.db import Base

    engine = create_engine(url)
    create_schema(engine)
    engine.dispose()
    assert B2.main(["--db-url", url, "--execute"]) != 0
    assert B2.main(["--db-url", url, "--execute", "--ledger-dir",
                    str(tmp_path / "ledgers")]) == 0
    here = B2.HERE
    assert B2.main(["--db-url", url, "--execute", "--ledger-dir", str(here)]) != 0


def test_pg_guard_sets_timeouts_and_takes_one_lock():
    """on Postgres every connection gets a statement timeout and
    lock_timeout plus one advisory lock per run; elsewhere a no-op."""
    from unittest.mock import MagicMock

    pg = MagicMock()
    pg.get_bind.return_value.dialect.name = "postgresql"
    B._pg_guard(pg, "fixture-key")
    stmts = [str(c.args[0]) for c in pg.execute.call_args_list]
    assert any("lock_timeout" in s for s in stmts)
    assert any("statement_timeout" in s for s in stmts)
    assert sum("pg_advisory" in s for s in stmts) == 1

    lite = MagicMock()
    lite.get_bind.return_value.dialect.name = "sqlite"
    B._pg_guard(lite, "fixture-key")
    lite.execute.assert_not_called()


def test_dry_run_changes_nothing_and_marks_ledger(db_session, tmp_path):
    """a dry run leaves the database unchanged (ledger dry_run)."""
    db = db_session
    org = _org(db, "Fixture Dry Clinic", "fixture-dry-clinic")
    _spec(db, org, "Cardiology")
    o = _office(db, org, "Fixture Dry Office", "Cardiology")
    db.commit()
    ledger_file = tmp_path / "dry.json"

    report = B.backfill_db(db, execute=False, ledger_path=str(ledger_file),
                           out=lambda ln: None)
    assert report["changed"] is True  # would change, but rolled back
    assert _links(db, OfficeSpecialty, org.id, "office_id", o.id) == []
    db.refresh(o)
    assert o.specialty_id is None
    assert json.loads(ledger_file.read_text())["dry_run"] is True


def test_open_engine_refusals(monkeypatch):
    """production without --production, master always,
    --production off-production, and held-without-flag at run level."""
    import db_url_guard as guard

    monkeypatch.setattr(guard, "classify_url", lambda url: guard.PRODUCTION)
    with pytest.raises(B.Refused):
        B.open_engine("postgres://fixture.invalid/x", production=False)
    monkeypatch.setattr(guard, "classify_url", lambda url: guard.MASTER)
    with pytest.raises(B.Refused):
        B.open_engine("postgres://fixture.invalid/x", production=True)
    monkeypatch.setattr(guard, "classify_url", lambda url: guard.LOCAL_POSTGRES)
    with pytest.raises(B.Refused):
        B.open_engine("postgres://fixture.invalid/x", production=True)
    # --org on a held clinic without --include-held selects nothing, not the org.
    from sqlalchemy import create_engine as _ce

    from app.db import Base as _Base

    eng = _ce("sqlite:///:memory:")
    _Base.metadata.create_all(eng)
    from sqlalchemy.orm import sessionmaker as _sm

    held_db = _sm(bind=eng)()
    held = Organization(name="Fixture Held Ref Clinic", slug="fixture-held-ref-clinic")
    held_db.add(held)
    held_db.commit()
    out: list[str] = []
    B.backfill_db(held_db, org_id=held.id, execute=False, out=out.append)
    assert held.id not in B.backfill_db(held_db, org_id=held.id, execute=False,
                                        out=lambda ln: None)["orgs"]
    with pytest.raises(B.Refused):
        B.backfill_db(held_db, include_held=True, execute=False, out=lambda ln: None)


def test_linked_to_inactive_row_is_printed(db_session):
    """links to an inactive canonical row say so."""
    db = db_session
    org = _org(db, "Fixture Inactive Clinic", "fixture-inactive-clinic")
    old = _spec(db, org, "Cardiology")
    old.is_active = False
    _office(db, org, "Fixture Inactive Office", "Cardiology")
    db.commit()

    _, lines = run(db)
    assert any('linked to inactive "Cardiology"' in ln for ln in lines)


def test_office_text_wins_over_stale_specialty_id(db_session):
    """text 'Cardiology' with an id pointing at Dermatology links
    Cardiology; the text keeps its own vocabulary form; the disagreement
    is counted and printed per org."""
    db = db_session
    org = _org(db, "Fixture Stale Id Clinic", "fixture-stale-id-clinic")
    cardio = _spec(db, org, "Cardiology")
    derm = _spec(db, org, "Dermatology")
    o = _office(db, org, "Fixture Stale Office", "Cardiology")
    o.specialty_id = derm.id
    db.commit()

    report, lines = run(db)
    got = _links(db, OfficeSpecialty, org.id, "office_id", o.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in got] == [(cardio.id, True)]
    db.refresh(o)
    assert o.specialty == "Cardiology" and o.specialty_id == cardio.id
    assert report["orgs"][org.id]["disagree"] == 1
    assert any("whose text and specialty id disagree: 1" in ln for ln in lines)


def test_null_text_with_specialty_id_is_not_linked(db_session):
    """null-like text with an id set stays unlinked; the text is
    untouched and counted on the no-specialty line."""
    db = db_session
    org = _org(db, "Fixture Null Id Clinic", "fixture-null-id-clinic")
    cardio = _spec(db, org, "Cardiology")
    o = _office(db, org, "Fixture Null Id Office", "null")
    o.specialty_id = cardio.id
    db.commit()

    report, lines = run(db)
    assert _links(db, OfficeSpecialty, org.id, "office_id", o.id) == []
    db.refresh(o)
    assert o.specialty == "null" and o.specialty_id == cardio.id
    assert report["orgs"][org.id]["disagree"] == 0
    assert any("no specialty" in ln.lower() for ln in lines)


def test_blank_text_office_links_by_specialty_id(db_session):
    """blank text falls back to specialty_id; no disagreement."""
    db = db_session
    org = _org(db, "Fixture Blank Fallback Clinic", "fixture-blank-fallback-clinic")
    cardio = _spec(db, org, "Cardiology")
    o = Office(org_id=org.id, provider_name="Fixture Blank Fallback Office",
               specialty="   ", location="Fixture Town", specialty_id=cardio.id)
    db.add(o)
    db.commit()

    report, lines = run(db)
    got = _links(db, OfficeSpecialty, org.id, "office_id", o.id)
    assert [(l.specialty_id, bool(l.is_main)) for l in got] == [(cardio.id, True)]
    assert report["orgs"][org.id]["disagree"] == 0
    assert any("whose text and specialty id disagree: 0" in ln for ln in lines)


def test_unknown_name_printed_once_with_count(db_session):
    """an unknown name appears once in the summary with its count,
    not once per row."""
    db = db_session
    org = _org(db, "Fixture Unknown Once Clinic", "fixture-unknown-once-clinic")
    _office(db, org, "Fixture Unknown Once Office A", "Mystery Specialty")
    _office(db, org, "Fixture Unknown Once Office B", "Mystery Specialty")
    db.commit()

    _, lines = run(db)
    hits = [ln for ln in lines if 'unknown "Mystery Specialty"' in ln]
    assert len(hits) == 1 and "x2" in hits[0]


# --- ledger timestamps and re-runs ---


def _dump_tables(db):
    """Every backfill-touched table as sorted full-column tuples."""
    db.expire_all()
    out = {}
    for model in (Office, Practice, Provider, Subspecialty, Specialty, Tag,
                  OfficeSpecialty, PracticeSpecialty, ProviderSpecialty,
                  SubspecialtySpecialty):
        cols = [c.key for c in model.__table__.columns]
        out[model.__tablename__] = sorted(
            (tuple(getattr(r, c) for c in cols) for r in db.query(model).all()),
            key=repr)
    return out


def test_execute_then_undo_leaves_touched_rows_byte_identical_incl_updated_at(
        db_session, tmp_path):
    """the ledger records every updated_at the backfill bumps
    (offices, practices, providers) and the undo restores it exactly, so
    execute-then-undo leaves every touched row byte-identical."""
    from datetime import datetime

    pin = datetime(2020, 5, 4, 3, 2, 1)
    db = db_session
    org = _org(db, "Fixture Stamp Clinic", "fixture-stamp-clinic")
    _spec(db, org, "Cardiology")
    combined = _spec(db, org, "Hematology and Oncology")
    o = _office(db, org, "Fixture Stamp Office", "PT/OT")
    g = _group(db, org)
    p = Practice(org_id=org.id, group_id=g.id, name="Fixture Stamp Practice",
                 specialty_id=combined.id)
    v = Provider(org_id=org.id, full_name="Fixture Stamp Person",
                 specialty_id=combined.id)
    s = Subspecialty(org_id=org.id, name="Fixture Stamp Sub",
                     specialty_id=combined.id)
    db.add_all([p, v, s])
    db.flush()
    for row in (o, p, v):
        row.updated_at = pin
    db.commit()

    before = _dump_tables(db)
    ledger_file = tmp_path / "ledger.json"
    _, lines = run(db, ledger_path=str(ledger_file))
    assert any("1 orgs changed" in ln for ln in lines)

    payload = json.loads(ledger_file.read_text())
    stamped = [c for c in payload["changes"] if "updated_at" in c.get("before", {})]
    assert {c["table"] for c in stamped} == {"offices", "practices", "providers"}
    for entry in stamped:
        assert entry["before"]["updated_at"] == pin.isoformat()
        assert entry["after"]["updated_at"] != pin.isoformat()

    B.undo_db(db, payload, execute=True, out=lambda ln: None)
    assert _dump_tables(db) == before


def test_rerun_with_ledger_path_says_nothing_to_do_zero_orgs(db_session, tmp_path):
    """a re-run that changes nothing never prints
    'N orgs changed', with or without a ledger path."""
    db = db_session
    org = _org(db, "Fixture Rerun Clinic", "fixture-rerun-clinic")
    _spec(db, org, "Cardiology")
    _office(db, org, "Fixture Rerun Office", "Cardiology")
    db.commit()

    first = tmp_path / "first.json"
    _, lines1 = run(db, ledger_path=str(first))
    assert any("1 orgs changed" in ln for ln in lines1)

    second = tmp_path / "second.json"
    _, lines2 = run(db, ledger_path=str(second))
    assert any("Nothing to do: 0 orgs changed" in ln for ln in lines2)
    assert not any("orgs changed; ledger" in ln for ln in lines2)


# ─── keep the row's own text ──────

def test_backfill_keeps_renamed_keyed_row_text(db_session, tmp_path):
    """a steward's rename of the keyed row wins -- a zero-link
    office takes the row's own name, not the vocabulary canonical, unless
    --keep-text restores the office's own text."""
    db = db_session
    org = _org(db, "Fixture Rename Clinic", "fixture-rename-clinic")
    row = _spec(db, org, "Heart Care", vocab_key="specialty:cardiology")
    o = _office(db, org, "Fixture Rename Office", "Cardiovascular Disease")
    db.commit()

    run(db, ledger_path=str(tmp_path / "ledger.json"))
    db.refresh(o)
    db.refresh(row)
    assert o.specialty_id == row.id
    assert o.specialty == "Heart Care"

    o2 = _office(db, org, "Fixture Keep Office", "Cardiovascular Disease")
    db.commit()
    # The second office relinks (fresh zero-link row); --keep-text keeps
    # its own typed text instead.
    run(db, ledger_path=str(tmp_path / "ledger2.json"), keep_text=True)
    db.refresh(o2)
    assert o2.specialty_id == row.id
    assert o2.specialty == "Cardiovascular Disease"


def test_backfill_created_row_text_is_canonical(db_session, tmp_path):
    """a newly created row is already the canonical name, so
    OBGYN still becomes Obstetrics and Gynecology."""
    db = db_session
    org = _org(db, "Fixture OBGYN Clinic", "fixture-obgyn-clinic")
    o = _office(db, org, "Fixture OBGYN Office", "OBGYN")
    db.commit()

    run(db, ledger_path=str(tmp_path / "ledger.json"))
    db.refresh(o)
    assert o.specialty == "Obstetrics and Gynecology"
    created = db.query(Specialty).filter_by(
        org_id=org.id, vocab_key="specialty:obstetrics-and-gynecology").one()
    assert o.specialty_id == created.id
