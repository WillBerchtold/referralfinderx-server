"""Directory sources (app/sources/): the interface contract, FileSource's checks, the DIRECTORY_SOURCE setting,
the seed command, the sync into the review queue, and the list import's two cut points.

The seed and tenant tests run on SQLite, and on a local Postgres when RFX_TEST_PG_URL (or RFX_TEST_PG_DSN) is
set. Every value is invented.
"""
from __future__ import annotations

import io
import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import insurer_reference, migrations, snapshots, touch
from app.admin import cli
from app.engine_user import engine_user_id
from app.list_import import ListLead
from app.list_import_add import add_list_offices
from app.models import (
    ChangeRequest,
    InsuranceNode,
    InsurancePlan,
    Office,
    OfficeClosure,
    OfficeInsuranceStatus,
    OfficeScheduledClosure,
    Organization,
    Role,
    Snapshot,
    Status,
    Town,
    UsageEvent,
    User,
)
from app.sources import (
    Candidate,
    CheckRequest,
    ClosedState,
    Closure,
    DirectorySource,
    FileSource,
    FileSourceError,
    Finding,
    Match,
    NullSource,
    SourceConfigError,
    SourceOffice,
    configured_source,
    file_source,
)
from app.sources.seed import SEED_CHANGE_TYPE, SEED_EVENT, SeedRefused, notes_of, seed
from app.sources.sync import SYNC_EVENT, sync

from .conftest import auth_headers
from .geo_rows import found_by_the_list

# The small eight-office example (sample-data/small/): most seed tests here run on it, so they stay quick. The
# full sample directory beside it (528 offices) has its own seed tests below and is the map tests'
# (tests/map_points_fixture.py).
SAMPLE = Path(__file__).resolve().parent.parent / "sample-data" / "small"
FULL_SAMPLE = SAMPLE.parent
PG_URL = (os.environ.get("RFX_TEST_PG_URL") or os.environ.get("RFX_TEST_PG_DSN") or "").strip()
AT = datetime(2026, 12, 1, tzinfo=timezone.utc)


def office(key: str, **over) -> dict:
    """One invented office record in the web sample's shape, extra fields and all; `key` is its ref."""
    rec = {
        "ref": key, "name": f"Example Office {key}", "specialty": "Cardiology", "subspecialty": "",
        "town": "Exampleton", "state": "OH", "county": "Example County", "zip": "43001",
        "street": "1 Example Street", "lat": 40.0, "lon": -83.0, "phone": "(614) 555-0101",
        "fax": "(614) 555-0102", "website": "https://office.example", "email": "desk@example.org",
        "new_patients": "accepted", "pedi": "declined", "spanish": "unknown", "languages": ["Portuguese"],
        "booking_delay": "1-2 weeks", "insurance": {"Example Plan": "accepted"}, "ages": None,
        "notes": "Call a day ahead.", "verify": None, "clinicians": [{"name": "Invented Person", "credentials": "NP"}],
    }
    rec.update(over)
    return rec


def folder(path: Path, offices: list, findings: list | None = None, closures: list | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "offices.json").write_text(json.dumps({"_about": "invented", "seed": 1, "offices": offices}))
    if findings is not None:
        (path / "findings.json").write_text(json.dumps({"findings": findings}))
    if closures is not None:
        (path / "closures.json").write_text(json.dumps({"closures": closures}))
    return path


# --- the interface contract, for both shipped sources -------------------------------------------------------


@pytest.fixture(params=["null", "file"])
def any_source(request, tmp_path):
    if request.param == "null":
        return NullSource()
    return FileSource(folder(tmp_path / "src", [office("a-1"), office("a-2", name="Second Example Office")],
                             findings=[{"ref": "a-1", "changes": {"phone": "614-555-0109"}}],
                             closures=[{"ref": "a-2", "reason": "Moved away"}]))


def test_each_source_keeps_the_contract(any_source):
    assert isinstance(any_source, DirectorySource)
    assert isinstance(any_source.name, str) and any_source.name
    offered = any_source.fetch_offices()
    assert isinstance(offered, list) and all(isinstance(o, SourceOffice) for o in offered)
    assert any_source.fetch_offices(states=["ZZ"]) == []
    for o in offered:
        found = any_source.find_office(Candidate(name=o.name, town=o.town, state=o.state))
        assert isinstance(found, Match) and found.ref == o.ref
    assert any_source.find_office(Candidate(name="No Such Office", town="Nowhere")) is None
    asked = [CheckRequest(office_id=1, name="Example", town="Exampleton", state="OH")]
    assert any_source.request_check("example-clinic", asked) == 1
    refs = [o.ref for o in offered]
    assert all(isinstance(f, Finding) and f.ref in refs for f in any_source.findings("example-clinic", refs))
    assert all(isinstance(c, Closure) and c.ref in refs for c in any_source.closures("example-clinic", refs))
    assert any_source.findings("example-clinic", []) == [] and any_source.closures("example-clinic", []) == []


def test_the_null_source_offers_and_finds_nothing():
    null = NullSource()
    assert null.fetch_offices() == [] and null.find_office(Candidate(name="Anything")) is None
    assert null.findings("x", ["a"]) == [] and null.closures("x", ["a"]) == []


def test_the_sample_folder_loads_and_carries_points():
    offered = FileSource(SAMPLE).fetch_offices()
    assert 5 <= len(offered) <= 12
    assert all(o.lat is not None and o.lon is not None and o.ref for o in offered)
    assert all("555-01" in o.phone for o in offered)


# --- FileSource's checks --------------------------------------------------------------------------------------


def _refusal(tmp_path, records, **files) -> str:
    with pytest.raises(FileSourceError) as caught:
        FileSource(folder(tmp_path / "bad", records, **files)).load()
    return str(caught.value)


@pytest.mark.parametrize("over, field", [
    ({"state": "Ohio"}, "state"), ({"state": "ZZ"}, "state"), ({"name": ""}, "name"), ({"town": None}, "town"),
    ({"name": 7}, "name"), ({"zip": "4300"}, "zip"), ({"phone": "555-01"}, "phone"),
    ({"website": "javascript:alert(1)"}, "website"), ({"lat": None}, "lat"), ({"lon": "x"}, "lon"),
    ({"lat": 95.0}, "lat"), ({"pedi": "maybe"}, "pedi"), ({"ref": "has space"}, "ref"), ({"ref": ""}, "ref"),
])
def test_a_bad_field_refuses_the_whole_folder_naming_the_field_not_the_value(tmp_path, over, field):
    said = _refusal(tmp_path, [office("ok-1"), office("bad-1", **over)])
    assert "record 2" in said and field in said
    for value in over.values():
        if isinstance(value, str) and value:
            assert value not in said


def test_a_repeated_ref_is_refused(tmp_path):
    assert "earlier record" in _refusal(tmp_path, [office("x-1"), office("x-1", name="Other Example")])


@pytest.mark.parametrize("value", ["SYNTHETIC DOB 01/01/1900", "SYNTHETIC SSN 000-00-0000"])
@pytest.mark.parametrize("field", ["name", "street", "specialty"])
def test_patient_information_in_a_value_is_refused_and_never_echoed(tmp_path, field, value):
    said = _refusal(tmp_path, [office("p-1", **{field: value})])
    assert "patient information" in said and value not in said


@pytest.mark.parametrize("field, value", [("name", "<b>Example</b>"), ("town", "Example<script>"),
                                          ("booking_delay", "<img src=x>")])
def test_markup_in_a_value_is_refused(tmp_path, field, value):
    said = _refusal(tmp_path, [office("m-1", **{field: value})])
    assert field in said and value not in said


def test_a_file_over_the_size_cap_is_refused_before_it_is_read(tmp_path, monkeypatch):
    path = folder(tmp_path / "big", [office(f"b-{i}") for i in range(50)])
    monkeypatch.setattr(file_source, "MAX_FILE_BYTES", 1024)
    with pytest.raises(FileSourceError, match="larger than"):
        FileSource(path).load()


def test_not_json_and_a_wrong_shape_are_refused(tmp_path):
    path = tmp_path / "nj"
    path.mkdir()
    (path / "offices.json").write_text("{not json")
    with pytest.raises(FileSourceError, match="not valid JSON"):
        FileSource(path).load()
    (path / "offices.json").write_text(json.dumps([office("a")]))
    with pytest.raises(FileSourceError, match="'offices' list"):
        FileSource(path).load()


def test_unknown_fields_are_ignored_and_never_reach_the_record(tmp_path):
    loaded = FileSource(folder(tmp_path / "u", [office("u-1", surprise={"nested": "<b>"})]))
    (only,) = loaded.fetch_offices()
    assert only.ref == "u-1" and not hasattr(only, "surprise") and not hasattr(only, "clinicians")
    assert (only.notes, only.languages) == ("Call a day ahead.", ("Portuguese",))


@pytest.mark.parametrize("over, field", [
    ({"notes": "<b>Call</b> ahead"}, "notes"), ({"notes": "SYNTHETIC SSN 000-00-0000"}, "record"),
    ({"notes": "x" * (file_source.MAX_OFFICE_NOTES + 1)}, "notes"), ({"languages": "Portuguese"}, "languages"),
    ({"languages": ["Portuguese", 7]}, "languages"), ({"languages": ["<b>"]}, "languages"),
    ({"languages": ["Portuguese"] * (file_source.MAX_LANGUAGES + 1)}, "languages"),
])
def test_notes_and_languages_pass_the_same_screens(tmp_path, over, field):
    said = _refusal(tmp_path, [office("ok-1"), office("bad-1", **over)])
    assert "record 2" in said and field in said


def test_insurance_answers_take_their_line_from_the_insurers_list(tmp_path):
    path = folder(tmp_path / "i", [office("i-1", insurance={"Example Plan": "accepted", "Other Plan": None},
                                          closed={"reason": "Practice merged", "closed_on": "2026-06-15",
                                                  "notes": "Patients moved with their records.",
                                                  "successor_ref": "i-2"}),
                                   office("i-2", insurance=None)])
    data = json.loads((path / "offices.json").read_text())
    data["insurers"] = [{"name": "Example Plan", "line": "Commercial"}]
    (path / "offices.json").write_text(json.dumps(data))
    first, second = FileSource(path).fetch_offices()
    assert first.insurance == (("Example Plan", "Commercial", "accepted"), ("Other Plan", "", "unknown"))
    assert first.closed == ClosedState(reason="Practice merged", closed_on=date(2026, 6, 15),
                                       notes="Patients moved with their records.", successor_ref="i-2")
    assert (second.insurance, second.closed) == ((), None)


@pytest.mark.parametrize("over, field", [
    ({"insurance": ["Example Plan"]}, "insurance"), ({"insurance": {"Example Plan": "maybe"}}, "insurance"),
    ({"insurance": {"<b>": "accepted"}}, "insurance"), ({"insurance": {"SYNTHETIC SSN 000-00-0000": "accepted"}},
                                                         "insurance"),
    ({"closed": "yes"}, "closed"), ({"closed": {"reason": ""}}, "closed.reason"),
    ({"closed": {"reason": "Closed", "closed_on": "06/15/2026"}}, "closed.closed_on"),
    ({"closed": {"reason": "Closed", "successor_ref": "not a ref"}}, "closed.successor_ref"),
    ({"closed": {"reason": "Closed", "notes": "<script>x</script>"}}, "closed.notes"),
])
def test_insurance_answers_and_closed_state_pass_the_same_screens(tmp_path, over, field):
    said = _refusal(tmp_path, [office("ok-1"), office("bad-1", **over)])
    assert "record 2" in said and field in said


@pytest.mark.parametrize("findings, closures, needle", [
    ([{"ref": "f-1", "changes": {"notes": "x"}}], None, "cannot change"),
    ([{"ref": "f-1", "changes": {}}], None, "at least one field"),
    ([{"ref": "f-1", "changes": {"phone": "SYNTHETIC SSN 000-00-0000"}}], None, "changes.phone"),
    (None, [{"ref": "f-1", "reason": ""}], "reason is required"),
    (None, [{"ref": "f-1", "reason": "Closed", "closed_on": "12/01/2026"}], "closed_on"),
])
def test_bad_findings_and_closures_are_refused(tmp_path, findings, closures, needle):
    said = _refusal(tmp_path, [office("f-1")], findings=findings, closures=closures)
    assert needle in said


# --- the setting ---------------------------------------------------------------------------------------------


def test_the_setting_defaults_to_no_source_and_fails_closed(tmp_path):
    assert isinstance(configured_source({}), NullSource)
    assert isinstance(configured_source({"DIRECTORY_SOURCE": " None "}), NullSource)
    good = folder(tmp_path / "s", [office("s-1")])
    chosen = configured_source({"DIRECTORY_SOURCE": "file", "DIRECTORY_SOURCE_PATH": str(good)})
    assert isinstance(chosen, FileSource)
    for environ in ({"DIRECTORY_SOURCE": "engine"}, {"DIRECTORY_SOURCE": "files"},
                    {"DIRECTORY_SOURCE": "file"},
                    {"DIRECTORY_SOURCE": "file", "DIRECTORY_SOURCE_PATH": str(tmp_path / "missing")},
                    {"DIRECTORY_SOURCE": "file", "DIRECTORY_SOURCE_PATH": str(tmp_path)}):
        with pytest.raises(SourceConfigError):
            configured_source(environ)


def test_the_list_import_fails_closed_on_a_bad_setting(db_session, seeded, monkeypatch):
    monkeypatch.setenv("DIRECTORY_SOURCE", "unknown")
    with pytest.raises(SourceConfigError):
        add_list_offices(db_session, seeded["org"], [], ["RI"], at=AT)


# --- databases: SQLite, and the local Postgres when it is set --------------------------------------------------


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.skipif(
    not PG_URL, reason="needs RFX_TEST_PG_URL (a local throwaway Postgres)"))])
def built(request, tmp_path):
    """An engine on a fresh database built by the baseline migration."""
    if request.param == "sqlite":
        engine = create_engine(f"sqlite:///{tmp_path / 'ds.db'}", connect_args={"check_same_thread": False})
        migrations.upgrade(engine)
        yield engine
        engine.dispose()
        return
    admin_url = make_url(PG_URL)
    name = f"c_ds_{uuid.uuid4().hex[:10]}"
    server = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(admin_url.set(database=name))
    try:
        migrations.upgrade(engine)
        yield engine
    finally:
        engine.dispose()
        with server.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        server.dispose()


def _clinic(db: Session, slug: str) -> Organization:
    org = Organization(name=f"Example Clinic {slug}", slug=slug)
    db.add(org)
    db.flush()
    db.add(User(org_id=org.id, username=f"{slug}-master", email=f"{slug}@example.org",
                auth_email=f"{slug}@example.org", role=Role.owner))
    db.commit()
    return org


def _state(db: Session, org_id: str) -> dict:
    return {
        "offices": sorted((o.provider_name, o.source_ref) for o in db.query(Office).filter_by(org_id=org_id)),
        "towns": db.query(Town).filter_by(org_id=org_id).count(),
        "requests": db.query(ChangeRequest).filter_by(org_id=org_id).count(),
        "events": db.query(UsageEvent).filter_by(org_id=org_id).count(),
        "snapshots": db.query(Snapshot).filter_by(org_id=org_id).count(),
    }


def test_a_seed_dry_run_changes_nothing(built):
    with Session(built) as db:
        org = _clinic(db, "dry-clinic")
        before = _state(db, org.id)
        report = seed(db, org, FileSource(SAMPLE), apply=False)
        assert report.added == len(FileSource(SAMPLE).fetch_offices()) and not report.applied
        db.expire_all()
        assert _state(db, org.id) == before


def test_a_seed_adds_once_with_refs_points_history_and_one_audit_row(built):
    offered = FileSource(SAMPLE).fetch_offices()
    with Session(built) as db:
        org = _clinic(db, "seed-clinic")
        first = seed(db, org, FileSource(SAMPLE), apply=True)
        assert (first.added, first.with_point, first.already_seeded) == (len(offered), len(offered), 0)
        # No insurance tree is loaded here, so every answer is left out and counted.
        assert (first.insurance_answers, first.insurance_left_out, first.plans_added) == (0, 7 * len(offered), 0)
        again = seed(db, org, FileSource(SAMPLE), apply=True)
        assert (again.added, again.already_seeded, again.snapshot_id) == (0, len(offered), None)
        rows = {o.source_ref: o for o in db.query(Office).filter_by(org_id=org.id)}
        assert set(rows) == {o.ref for o in offered}
        for rec in offered:
            got = rows[rec.ref]
            assert (got.provider_name, got.phone, got.postal_code) == (rec.name, rec.phone, rec.postal_code)
            assert (got.lat, got.lon) == (rec.lat, rec.lon)
            assert got.new_patients == Status(rec.new_patients) and got.pedi == Status(rec.pedi)
            assert got.notes == notes_of(rec) and got.verified_at is None
        history = db.query(ChangeRequest).filter_by(org_id=org.id).all()
        assert len(history) == len(offered)
        assert all(r.change_type == SEED_CHANGE_TYPE and r.status != "Pending" and r.submitted_by is None
                   for r in history)
        events = db.query(UsageEvent).filter_by(org_id=org.id, event_type=SEED_EVENT).all()
        assert len(events) == 1
        assert events[0].user_id == engine_user_id(db, org.id)
        details = events[0].details
        assert details["added"] == len(offered)
        assert all(isinstance(v, int) for k, v in details.items() if k != "snapshot_id")


def test_restoring_the_seed_snapshot_removes_the_untouched_seeded_offices(built):
    with Session(built) as db:
        org = _clinic(db, "undo-clinic")
        db.add(Office(org_id=org.id, provider_name="Already There Example", location="Exampleton"))
        db.commit()
        report = seed(db, org, FileSource(SAMPLE), apply=True)
        snap = db.get(Snapshot, report.snapshot_id)
        edited = db.query(Office).filter(Office.org_id == org.id, Office.source_ref.isnot(None)).first()
        db.add(ChangeRequest(org_id=org.id, change_type="update", office_id=edited.id,
                             payload={"phone": "614-555-0199"}, status="Pending"))
        db.commit()
        master = db.query(User).filter_by(org_id=org.id, role=Role.owner).one()
        snapshots.restore_snapshot(db, org.id, snap, master)
        db.commit()
        left = sorted(o.provider_name for o in db.query(Office).filter_by(org_id=org.id))
        assert left == sorted(["Already There Example", edited.provider_name])
        assert db.query(ChangeRequest).filter_by(org_id=org.id, change_type=SEED_CHANGE_TYPE).count() == 1


def _rows_of(db: Session, org_id: str) -> dict:
    ids = [oid for (oid,) in db.query(Office.id).filter_by(org_id=org_id)]
    return {
        "offices": len(ids),
        "insurance": db.query(OfficeInsuranceStatus).filter(OfficeInsuranceStatus.office_id.in_(ids)).count(),
        "closures": db.query(OfficeClosure).filter(OfficeClosure.office_id.in_(ids)).count(),
        "scheduled": db.query(OfficeScheduledClosure).filter_by(org_id=org_id).count(),
    }


def test_restoring_the_seed_snapshot_removes_seeded_insurance_answers_and_closures(built):
    """A seeded office holding insurance answers, a closure (naming a seeded successor) or a scheduled closure is
    removed with those rows. An office edited since the seed keeps its rows, and so does the successor its closure
    names. Another clinic's seeded offices and rows are never touched."""
    with Session(built) as db:
        org, other = _clinic(db, "rows-clinic"), _clinic(db, "rows-other-clinic")
        report = seed(db, org, FileSource(SAMPLE), apply=True)
        seed(db, other, FileSource(SAMPLE), apply=True)
        for clinic in (org, other):
            plan = InsurancePlan(org_id=clinic.id, name="Example Line")
            db.add(plan)
            db.flush()
            offices = sorted(db.query(Office).filter_by(org_id=clinic.id), key=lambda o: o.source_ref)
            for o in offices:
                db.add(OfficeInsuranceStatus(office_id=o.id, plan_id=plan.id, status=Status.accepted))
            closed, successor, edited, named_by_edited, scheduled = offices[:5]
            for office, names in ((closed, successor), (edited, named_by_edited)):
                office.is_closed = True
                db.add(OfficeClosure(office_id=office.id, closed_on=date(2026, 7, 1), reason="Example reason",
                                     successor_office_id=names.id))
            db.add(OfficeScheduledClosure(office_id=scheduled.id, org_id=clinic.id, effective_on=date(2027, 1, 4)))
            if clinic is org:
                touch.stamp(edited, "notes")
                kept = sorted([edited.source_ref, named_by_edited.source_ref])
        db.commit()
        other_before = _rows_of(db, other.id)
        master = db.query(User).filter_by(org_id=org.id, role=Role.owner).one()
        snapshots.restore_snapshot(db, org.id, db.get(Snapshot, report.snapshot_id), master)
        db.commit()
        db.expire_all()
        assert sorted(r for (r,) in db.query(Office.source_ref).filter_by(org_id=org.id)) == kept
        assert _rows_of(db, org.id) == {"offices": 2, "insurance": 2, "closures": 1, "scheduled": 0}
        assert _rows_of(db, other.id) == other_before


def test_a_seed_never_touches_another_clinic_and_a_core_is_refused(built):
    with Session(built) as db:
        a, b = _clinic(db, "clinic-a"), _clinic(db, "clinic-b")
        before_b = _state(db, b.id)
        seed(db, a, FileSource(SAMPLE), apply=True)
        db.expire_all()
        assert _state(db, b.id) == before_b
        core = Organization(name="Example Core", slug="example-core", kind="core")
        db.add(core)
        db.commit()
        with pytest.raises(SeedRefused):
            seed(db, core, FileSource(SAMPLE), apply=True)


def test_notes_name_the_languages_other_than_spanish():
    base = SourceOffice(ref="n-1", name="Example", town="Exampleton", state="OH")
    assert notes_of(base) == ""
    assert notes_of(SourceOffice(**{**base.__dict__, "notes": "Call ahead.", "languages": ("Spanish",)})) \
        == "Call ahead."
    assert notes_of(SourceOffice(**{**base.__dict__, "languages": ("Spanish", "Somali", "Russian")})) \
        == "Staff also speak Somali and Russian."


# --- the full sample directory: the same 528 offices the web app's sample mode shows ----------------------------

# Spot checks by ref, values as the web app's sample shows them: story records (refs story-<id>) and generated
# ones. (name, town, state, phone, new patients, pedi, spanish, notes)
FULL_SAMPLE_SPOTS = {
    "story-1": ("Orrisvale Physical Therapy", "Caledonia", "WI", "(262) 555-0110", "accepted", "accepted",
                "accepted", "Fax referrals to the Caledonia office; they route to the right site."),
    "story-36": ("Pellmoor Acupuncture Collective", "Waukesha", "WI", "(262) 555-0146", "declined", "unknown",
                 "unknown", ""),
    "story-812": ("Ashlowe Family Pediatrics", "Madras", "OR", "(541) 555-0150", "accepted", "accepted", "unknown",
                  ""),
    "story-821": ("Juniperwick Pediatrics", "Whiteaker", "OR", "(458) 555-0161", "accepted", "accepted",
                  "accepted", ""),
    "columbus-01": ("Sorrelby Institute", "Columbus", "OH", "(614) 555-0188", "accepted", "accepted", "accepted",
                    "Interpreter available on request; call a day ahead. Staff also speak Portuguese."),
}


def _load_insurance_tree(db: Session) -> None:
    """The insurance tree `python -m app.admin db load-reference` loads, without the geography."""
    db.execute(InsuranceNode.__table__.insert(), insurer_reference.load().rows())
    db.commit()


def _answers(db: Session, org_id: str) -> dict:
    """{office ref: {insurer: status}} of the clinic's insurance answers, by the insurer of each plan's line."""
    out: dict = {}
    rows = (db.query(Office.source_ref, InsuranceNode.insurer, OfficeInsuranceStatus.status)
            .join(OfficeInsuranceStatus, OfficeInsuranceStatus.office_id == Office.id)
            .join(InsurancePlan, InsurancePlan.id == OfficeInsuranceStatus.plan_id)
            .join(InsuranceNode, InsuranceNode.id == InsurancePlan.insurance_node_id)
            .filter(Office.org_id == org_id))
    for ref, insurer, status in rows:
        out.setdefault(ref, {})[insurer] = status.value
    return out


# Insurance answers spot-checked by ref, as the file holds them.
FULL_SAMPLE_INSURANCE = {
    "story-1": {"Ashcombe Health": "accepted", "Bramblecote Health Plan": "accepted",
                "Northfield Health Plan": "accepted", "Tarnwell Health": "accepted", "Upland Crest Health": "accepted",
                "Medicare": "accepted", "Medicaid": "unknown"},
    "story-816": dict.fromkeys(("Ashcombe Health", "Bramblecote Health Plan", "Northfield Health Plan",
                                "Tarnwell Health", "Upland Crest Health", "Medicare", "Medicaid"), "unknown"),
    "columbus-01": {"Ashcombe Health": "unknown", "Bramblecote Health Plan": "accepted",
                    "Northfield Health Plan": "accepted", "Tarnwell Health": "accepted",
                    "Upland Crest Health": "accepted", "Medicare": "accepted", "Medicaid": "accepted"},
}


def test_seeding_the_full_sample_gives_its_528_offices_once_and_a_restore_removes_them(built):
    data = json.loads((FULL_SAMPLE / "offices.json").read_text())
    records = {r["ref"]: r for r in data["offices"]}
    lines = {item["name"]: item["line"] for item in data["insurers"]}
    with Session(built) as db:
        _load_insurance_tree(db)
        org = _clinic(db, "full-sample-clinic")
        first = seed(db, org, FileSource(FULL_SAMPLE), apply=True)
        assert (first.offered, first.added, first.with_point, first.repeated) == (528, 528, 528, 0)
        assert (first.insurance_answers, first.insurance_left_out, first.plans_added, first.closed) == \
            (528 * 7, 0, 7, 3)
        rows = {o.source_ref: o for o in db.query(Office).filter_by(org_id=org.id)}
        assert set(rows) == set(records)
        for ref, rec in records.items():
            got = rows[ref]
            assert (got.provider_name, got.phone, got.fax) == (rec["name"], rec["phone"], rec["fax"])
            assert (got.new_patients.value, got.pedi.value, got.spanish.value) == \
                (rec["new_patients"], rec["pedi"], rec["spanish"])
        for ref, (name, town, state, phone, new_patients, pedi, spanish, notes) in FULL_SAMPLE_SPOTS.items():
            got = rows[ref]
            town_row = db.get(Town, got.town_id)
            assert (got.provider_name, town_row.name, town_row.state, got.phone) == (name, town, state, phone)
            assert (got.new_patients.value, got.pedi.value, got.spanish.value) == (new_patients, pedi, spanish)
            assert got.notes == notes
        # Insurance answers: every office's equal the file's, on plans of the line the file's insurers list names.
        answers = _answers(db, org.id)
        assert answers == {ref: rec["insurance"] for ref, rec in records.items()}
        for ref, expected in FULL_SAMPLE_INSURANCE.items():
            assert answers[ref] == expected == records[ref]["insurance"]
        plans = db.query(InsurancePlan).filter_by(org_id=org.id).all()
        assert sorted((p.insurance_node.insurer, p.insurance_node.line or p.insurance_node.insurer) for p in plans) \
            == sorted(lines.items())
        assert all(not p.hidden and p.name == p.insurance_node.name for p in plans)
        # Closed state: the file's closed records, with the successor by ref; a closing day is not loaded.
        closures = {db.get(Office, c.office_id).source_ref: c for c in db.query(OfficeClosure).join(
            Office, Office.id == OfficeClosure.office_id).filter(Office.org_id == org.id)}
        assert set(closures) == {"story-34", "story-36", "story-816"}
        for ref, closure in closures.items():
            closed = records[ref]["closed"]
            assert rows[ref].is_closed and rows[ref].touched_at is None
            assert (closure.reason, closure.closed_on.isoformat(), closure.notes) == \
                (closed["reason"], closed["closed_on"], closed["notes"])
        assert closures["story-36"].successor_office_id == rows["story-25"].id
        assert closures["story-34"].successor_office_id is None
        assert not rows["story-819"].is_closed
        assert sum(o.is_closed for o in rows.values()) == 3
        again = seed(db, org, FileSource(FULL_SAMPLE), apply=True)
        assert (again.added, again.already_seeded, again.snapshot_id) == (0, 528, None)
        assert (again.insurance_answers, again.plans_added, again.closed) == (0, 0, 0)
        assert db.query(Office).filter_by(org_id=org.id).count() == 528
        assert _answers(db, org.id) == answers and db.query(InsurancePlan).filter_by(org_id=org.id).count() == 7
        master = db.query(User).filter_by(org_id=org.id, role=Role.owner).one()
        snapshots.restore_snapshot(db, org.id, db.get(Snapshot, first.snapshot_id), master)
        db.commit()
        db.expire_all()
        assert _rows_of(db, org.id) == {"offices": 0, "insurance": 0, "closures": 0, "scheduled": 0}
        assert db.query(OfficeInsuranceStatus).count() == db.query(OfficeClosure).count() == 0
        # The plans the seed added are hidden, never deleted, as every restore does with a plan added after it.
        assert all(p.hidden for p in db.query(InsurancePlan).filter_by(org_id=org.id))


# --- sync: findings and closures into the review queue ---------------------------------------------------------


def _source_with_news(tmp_path) -> FileSource:
    offices = json.loads((SAMPLE / "offices.json").read_text())["offices"]
    first, second, third = offices[0]["ref"], offices[1]["ref"], offices[2]["ref"]
    path = tmp_path / "news"
    path.mkdir()
    (path / "offices.json").write_text((SAMPLE / "offices.json").read_text())
    (path / "findings.json").write_text(json.dumps({"findings": [
        {"ref": first, "changes": {"phone": "(614) 555-0177", "new_patients": "declined"},
         "note": "Phone changed on the practice's site"},
        {"ref": second, "changes": {"name": offices[1]["name"]}},          # no change
        {"ref": "not-held-anywhere", "changes": {"fax": "614-555-0100"}},
    ]}))
    far = (date.today() + timedelta(days=800)).isoformat()
    (path / "closures.json").write_text(json.dumps({"closures": [
        {"ref": second, "reason": "The practice has closed", "closed_on": "2026-11-30"},
        {"ref": third, "reason": "Closing much later", "closed_on": far},   # refused: too far ahead
    ]}))
    return FileSource(path)


def test_findings_and_closures_land_in_the_queue_as_the_system_and_only_for_that_clinic(built, tmp_path):
    source = _source_with_news(tmp_path)
    with Session(built) as db:
        a, b = _clinic(db, "sync-a"), _clinic(db, "sync-b")
        seed(db, a, source, apply=True)
        seed(db, b, source, apply=True)
        offices_b = sorted((o.id, o.phone, o.is_closed) for o in db.query(Office).filter_by(org_id=b.id))
        dry = sync(db, a, source, apply=False)
        assert (dry.queued_changes, dry.queued_closures) == (1, 1)
        assert db.query(ChangeRequest).filter_by(status="Pending").count() == 0
        report = sync(db, a, source, apply=True)
        assert (report.queued_changes, report.queued_closures, report.unchanged, report.refused) == (1, 1, 1, 1)
        pending = db.query(ChangeRequest).filter_by(status="Pending").all()
        system_a = engine_user_id(db, a.id)
        assert len(pending) == 2
        assert all(r.org_id == a.id and r.submitted_by == system_a for r in pending)
        ids_a = {o.id for o in db.query(Office).filter_by(org_id=a.id)}
        assert all(r.office_id in ids_a for r in pending)
        update = next(r for r in pending if r.change_type == "update")
        assert set(update.payload) == {"phone", "new_patients"}
        assert update.changes_summary == "Phone changed on the practice's site"
        closing = next(r for r in pending if r.change_type == "close_office")
        assert closing.payload == {"reason": "The practice has closed", "closed_on": "2026-11-30"}
        # Nothing was written to an office, and clinic B is untouched.
        db.expire_all()
        assert all(not o.is_closed for o in db.query(Office).filter_by(org_id=a.id))
        assert sorted((o.id, o.phone, o.is_closed) for o in db.query(Office).filter_by(org_id=b.id)) == offices_b
        assert db.query(ChangeRequest).filter(ChangeRequest.org_id == b.id,
                                              ChangeRequest.status == "Pending").count() == 0
        assert db.query(UsageEvent).filter_by(org_id=b.id, event_type=SYNC_EVENT).count() == 0
        # A second sync files nothing twice.
        again = sync(db, a, source, apply=True)
        assert (again.queued_changes, again.queued_closures, again.already_queued) == (0, 0, 2)
        assert db.query(UsageEvent).filter_by(org_id=a.id, event_type=SYNC_EVENT).count() == 2


def test_a_steward_sees_and_approves_a_finding_like_any_request(client, db_session, seeded, tmp_path):
    source = _source_with_news(tmp_path)
    org = seeded["org"]
    seed(db_session, org, source, apply=True)
    sync(db_session, org, source, apply=True)
    headers = auth_headers("steward@example.org")
    queue = client.get("/change-requests", headers=headers)
    assert queue.status_code == 200, queue.text[:300]
    finding = db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="update",
                                                        status="Pending").one()
    assert finding.id in {r["id"] for r in queue.json()}
    done = client.post(f"/change-requests/{finding.id}/approve", headers=headers, json={})
    assert done.status_code == 200, done.text[:300]
    db_session.expire_all()
    changed = db_session.get(Office, finding.office_id)
    assert changed.new_patients == Status.declined and "0177" in changed.phone
    history = client.get("/history", headers=headers, params={"change_type": SEED_CHANGE_TYPE})
    assert history.status_code == 200, history.text[:300]


def test_the_seed_snapshot_restores_through_the_route(client, db_session, seeded):
    org = seeded["org"]
    before = sorted(o.id for o in db_session.query(Office).filter_by(org_id=org.id))
    report = seed(db_session, org, FileSource(SAMPLE), apply=True)
    assert report.added > 0
    done = client.post(f"/snapshots/{report.snapshot_id}/restore", headers=auth_headers("owner@example.org"))
    assert done.status_code == 200, done.text[:300]
    db_session.expire_all()
    assert sorted(o.id for o in db_session.query(Office).filter_by(org_id=org.id)) == before


# --- the list import's cut points ----------------------------------------------------------------------------


class RecordingSource(FileSource):
    def __init__(self, path):
        super().__init__(path)
        self.asked: list = []

    def request_check(self, org, offices):
        self.asked.append((org, list(offices)))
        return len(offices)


def test_a_list_row_the_source_knows_gets_its_id_and_point_and_keeps_the_typed_values(db_session, seeded):
    org = seeded["org"]
    rec = json.loads((SAMPLE / "offices.json").read_text())["offices"][0]
    db_session.add(Town(org_id=org.id, name=rec["town"], state=rec["state"]))
    db_session.commit()
    source = RecordingSource(SAMPLE)
    typed_phone = "614-555-0142"
    leads = [ListLead(row_no=1, provider_name=rec["name"], location=rec["town"], phone=typed_phone,
                      state=rec["state"]),
             ListLead(row_no=2, provider_name="Unknown Example Practice", location=rec["town"], phone="",
                      state=rec["state"])]
    added = add_list_offices(db_session, org, leads, [rec["state"]], at=AT, source=source)
    db_session.commit()
    by_name = {o.provider_name: o for o in added.added}
    known = by_name[rec["name"]]
    assert (known.source_ref, known.lat, known.lon, known.phone) == (rec["ref"], rec["lat"], rec["lon"], typed_phone)
    assert by_name["Unknown Example Practice"].source_ref is None
    assert added.matched == 1 and added.checks_accepted == 2
    ((asked_org, asked),) = source.asked
    assert asked_org == org.slug
    assert {(c.office_id, c.ref) for c in asked} == {(known.id, rec["ref"]),
                                                    (by_name["Unknown Example Practice"].id, "")}


def test_the_null_source_leaves_a_list_add_as_it_was(db_session, seeded):
    org = seeded["org"]
    db_session.add(Town(org_id=org.id, name="Exampleton", state="OH"))
    db_session.commit()
    added = add_list_offices(db_session, org, [ListLead(row_no=1, provider_name="Plain Example",
                                                        location="Exampleton", phone="", state="OH")],
                             ["OH"], at=AT, source=NullSource())
    (only,) = added.added
    assert only.source_ref is None and added.matched == 0 and added.checks_accepted == 1


# --- the admin command ----------------------------------------------------------------------------------------


def _admin(url: str, *argv: str, environ: dict | None = None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), environ={"DATABASE_URL": url, **(environ or {})}, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_the_seed_and_sync_commands(tmp_path):
    url = f"sqlite:///{tmp_path / 'cmd.db'}"
    assert _admin(url, "db", "upgrade")[0] == 0
    engine = create_engine(url)
    with Session(engine) as db:
        _clinic(db, "cmd-clinic")
    code, out, _ = _admin(url, "seed", "--org", "cmd-clinic", "--source", str(SAMPLE))
    assert code == 0 and "Dry run" in out and "would be added" in out
    code, out, _ = _admin(url, "seed", "--org", "cmd-clinic", "--source", str(SAMPLE), "--apply")
    assert code == 0 and "Restoring snapshot" in out
    code, _out, err = _admin(url, "seed", "--org", "cmd-clinic", "--source", str(tmp_path / "nowhere"))
    assert code == cli.REFUSED and "offices.json" in err
    code, _out, err = _admin(url, "source", "sync", "--org", "cmd-clinic", environ={"DIRECTORY_SOURCE": "engine"})
    assert code == cli.REFUSED and "DIRECTORY_SOURCE" in err
    code, out, _ = _admin(url, "source", "sync", "--org", "cmd-clinic", "--apply",
                          environ={"DIRECTORY_SOURCE": "file", "DIRECTORY_SOURCE_PATH": str(SAMPLE)})
    assert code == 0 and "queued for review" in out
    code, _out, err = _admin(url, "seed", "--org", "no-such-clinic", "--source", str(SAMPLE))
    assert code == cli.REFUSED
    engine.dispose()


def test_a_town_without_its_number_is_found_before_and_after_the_seed_and_the_upgrade(built, tmp_path):
    """Rows an earlier version kept without a Census number, offices of such towns seeded now, and the upgrade."""
    def admin(*argv):
        out, err = io.StringIO(), io.StringIO()
        url = built.url.render_as_string(hide_password=False)
        assert cli.main(list(argv), environ={"DATABASE_URL": url}, stdout=out, stderr=err) == 0, err.getvalue()
        return out.getvalue()

    admin("db", "load-reference", "--insurance", "sample")
    old = {("Columbus", "OH"): "3918000", ("Rochester", "NY"): None, ("Saint Paul", "MN"): None,
           ("Springfield", "NJ"): None}
    source = FileSource(folder(tmp_path / "src", [
        office("a", town="Rochester", state="NY", county="Monroe", zip="14604"),
        office("b", town="Rochester", state="NY", county="Monroe", zip="14626"),
        office("c", town="Lincoln", state="ME", county="Penobscot", zip=""),
        office("d", town="Lincoln", state="ME", county="", zip="")]))
    with Session(built) as db:
        org = _clinic(db, "older")
        for name, state in old:
            row = Town(org_id=org.id, name=name, state=state)
            db.add(row)
            db.flush()
            db.add(Office(org_id=org.id, provider_name=f"Old {name}", location=name, town_id=row.id))
        db.commit()
        found = found_by_the_list(db, org.id)
        assert found["Columbus"] == {"Old Columbus"} and found["Saint Paul"] == {"Old Saint Paul"}
        assert seed(db, org, source, apply=True).added == 4
        assert db.query(Office).filter(Office.org_id == org.id, Office.town_id.is_(None)).count() == 0
        found_by_the_list(db, org.id)
    assert "1 stored town got its Census number." in admin("db", "upgrade-reference", "--apply")
    with Session(built) as db:
        org_id = db.query(Organization.id).filter_by(slug="older").scalar()
        held = [(t.name, t.state, t.geoid) for t in db.query(Town).filter_by(org_id=org_id).order_by(Town.id)]
        assert held[:4] == [(*town, geoid) for town, geoid in old.items()]
        assert held[4:] == [("Rochester", "NY", "3605563000"), ("Lincoln", "ME", "2301939475"),
                            ("Lincoln", "ME", None)]
        found_by_the_list(db, org_id)
