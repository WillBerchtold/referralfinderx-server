"""Insurance attribution on the office read.

Every office response carries one `insurance_verified` object -- the fixed
method label and the latest per-plan date -- or null. The citation behind
it (the quote, the page URL, the source class, `fetched_at`, `batch_id`)
never reaches any response, at any access level.
"""
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models import (
    InsurancePlan,
    InsuranceStatusSource,
    Office,
    OfficeInsuranceStatus,
    Status,
)
from app.serializers import (
    _reset_insurance_verified_cache,
    insurance_verified_available,
)

from .conftest import auth_headers

QUOTE = "QUOTE-SENTINEL-insurance"
SOURCE_URL = "https://example.test/insurance-source"

EARLY = date(2026, 10, 1)
LATEST = date(2026, 10, 7)


@pytest.fixture(autouse=True)
def _fresh_catalog_cache():
    """The catalog answer is cached on the process; each test re-probes, so
    the missing-column test cannot leak its False into the route tests."""
    _reset_insurance_verified_cache()
    yield
    _reset_insurance_verified_cache()


@pytest.fixture()
def dated_office(db_session, seeded):
    """The seeded cardio office, with a date on each of its two plans and a
    citation row behind one of them -- the shape the engine loads."""
    org_id = seeded["org"].id
    office = seeded["offices"]["cardio_pdvc"]
    ashcombe = seeded["plans"]["Ashcombe Health"]
    nfp_medicaid = seeded["plans"]["NFP Medicaid"]
    db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id, plan_id=ashcombe.id).one().verified_at = EARLY
    db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id, plan_id=nfp_medicaid.id).one().verified_at = LATEST
    db_session.add(InsuranceStatusSource(
        org_id=org_id, office_id=office.id, plan_id=nfp_medicaid.id,
        source_class="system_site", source_url=SOURCE_URL, quote=QUOTE,
        fetched_at=datetime(2026, 10, 7, tzinfo=timezone.utc), batch_id="seed-007"))
    db_session.commit()
    return office


def test_every_role_sees_the_attribution_and_never_the_citation(client, dated_office):
    for email in ("lite@example.org", "staff@example.org",
                  "steward@example.org", "owner@example.org"):
        resp = client.get(f"/offices/{dated_office.id}", headers=auth_headers(email))
        assert resp.status_code == 200, email
        body = resp.json()
        assert body["insurance_verified"] == {
            "method": "ReferralFinderX data hygiene engine",
            "verified_at": "2026-10-07",
        }, email
        text = resp.text
        assert "ReferralFinderX data hygiene engine" in text
        assert "2026-10-07" in text
        for leaked in (QUOTE, "example.test", "source_class", "system_site", "fetched_at"):
            assert leaked not in text, (email, leaked)


def test_the_list_carries_the_same_object(client, dated_office):
    resp = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    row = next(o for o in resp.json() if o["id"] == dated_office.id)
    assert row["insurance_verified"] == {
        "method": "ReferralFinderX data hygiene engine",
        "verified_at": "2026-10-07",
    }
    assert QUOTE not in resp.text and "example.test" not in resp.text


def test_insurance_verified_is_null_without_dates(client, seeded):
    """The suite's own seed has statuses with no dates: null, not absent."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.get(f"/offices/{office_id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["insurance"] != {}
    assert body["insurance_verified"] is None


def test_missing_column_serves_200_with_null(client, seeded):
    """A database before the engine migration: the catalog says the column
    is absent, the route still answers, and the attribution is null."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    import app.serializers as serializers

    serializers._verified_column_present = False
    try:
        resp = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    finally:
        _reset_insurance_verified_cache()
    assert resp.status_code == 200
    assert resp.json()["insurance_verified"] is None


def test_catalog_helper_reports_a_table_without_the_column(tmp_path):
    """A database whose status table predates the migration: False, no raise."""
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE office_insurance_status"
            " (office_id INTEGER, plan_id INTEGER, status TEXT)")
    session = sessionmaker(bind=engine)()
    try:
        assert insurance_verified_available(session) is False
    finally:
        session.close()
        engine.dispose()


def test_a_new_status_inserts_where_the_date_column_is_absent(db_session, seeded):
    """A database without the per-plan date. Saving a plan must still insert the
    status row, and must not name the missing column."""
    office = seeded["offices"]["cardio_cranston"]
    plan = seeded["plans"]["Ashcombe Health"]
    db_session.execute(text("ALTER TABLE office_insurance_status DROP COLUMN verified_at"))
    db_session.commit()
    db_session.add(OfficeInsuranceStatus(
        office_id=office.id, plan_id=plan.id, status=Status.accepted))
    db_session.commit()
    row = db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id, plan_id=plan.id).one()
    assert row.status == Status.accepted
    # Changing a plan that is already there is an UPDATE, and must not name
    # the missing column either.
    existing = db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id).first()
    existing.status = Status.declined
    db_session.commit()
    assert existing.status == Status.declined


def test_catalog_helper_never_raises():
    class _NoDatabase:
        def get_bind(self):
            raise RuntimeError("no database behind this session")

    assert insurance_verified_available(_NoDatabase()) is False


def test_undated_plans_are_named_apart_from_the_line(client, db_session, seeded):
    """A plan with no date (read only in an insurer's
    directory) is not covered by the 'Verified by' line; the response names
    it under `unconfirmed`, and only when there is one."""
    office = seeded["offices"]["cardio_pdvc"]
    ashcombe = seeded["plans"]["Ashcombe Health"]
    db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=office.id, plan_id=ashcombe.id).one().verified_at = LATEST
    db_session.commit()
    body = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org")).json()
    assert body["insurance_verified"]["verified_at"] == "2026-10-07"
    assert body["insurance_verified"]["unconfirmed"] == ["NFP Medicaid"]


# --- the dates load with the page --------------------------
# The per-plan date is deferred, and a selectin load does not bring a deferred
# column: each status row read its date with a query of its own (221
# statements for a 100-office page against 31 for 5). serializers.
# insurance_statuses_loader undefers it at every office loader in
# routers/offices.py once the catalog has the column.

_LAZY_DATE = "SELECT office_insurance_status.verified_at AS office_insurance_status_verified_at"


def _statements(db_session, client, path, headers):
    from sqlalchemy import event

    seen = []

    def record(_conn, _cursor, statement, *_a):
        seen.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = client.get(path, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 200, resp.text
    return seen, resp.json()


def _date_every_status(db_session, seeded):
    """A dated status for every plan on every office of the clinic, so a
    page holds many insurance rows (the per-row cost shows as a slope)."""
    for n in range(8):
        db_session.add(Office(org_id=seeded["org"].id, provider_name=f"Synthetic Dated Office {n % 3}",
                              location="Waukesha", is_closed=(n == 7)))
    db_session.flush()
    offices = db_session.query(Office).filter(Office.org_id == seeded["org"].id).all()
    plans = list(seeded["plans"].values())
    have = {(r.office_id, r.plan_id): r for r in db_session.query(OfficeInsuranceStatus).all()}
    for office in offices:
        for plan in plans:
            row = have.get((office.id, plan.id))
            if row is None:
                row = OfficeInsuranceStatus(office_id=office.id, plan_id=plan.id, status=Status.accepted)
                db_session.add(row)
            row.verified_at = LATEST
    db_session.commit()
    assert len(offices) * len(plans) >= 20


@pytest.mark.parametrize("path", ["/offices?limit=500", "/offices/groups", "/offices/closed"])
def test_office_lists_read_the_dates_with_the_page(client, db_session, seeded, path):
    _date_every_status(db_session, seeded)
    seen, body = _statements(db_session, client, path, auth_headers("owner@example.org"))
    assert body
    assert not [s for s in seen if s.startswith(_LAZY_DATE)], "a date read per insurance row"


def test_the_single_office_reads_its_dates_with_it(client, db_session, seeded):
    _date_every_status(db_session, seeded)
    office_id = seeded["offices"]["cardio_pdvc"].id
    seen, body = _statements(db_session, client, f"/offices/{office_id}", auth_headers("staff@example.org"))
    assert body["insurance_verified"]["verified_at"] == LATEST.isoformat()
    assert not [s for s in seen if s.startswith(_LAZY_DATE)]


def test_the_list_costs_the_same_for_a_small_and_a_full_page(client, db_session, seeded):
    _date_every_status(db_session, seeded)
    headers = auth_headers("staff@example.org")
    small, rows_small = _statements(db_session, client, "/offices?limit=2", headers)
    full, rows_full = _statements(db_session, client, "/offices?limit=500", headers)
    assert len(rows_small) == 2 and len(rows_full) > 2
    # Flat, not equal: a small page can skip or add an eager load whose
    # id list is empty; what must not happen is a cost per insurance row
    # (before the fix: +1 statement for each of the ~20 dated rows).
    assert len(full) <= len(small) + 2, (len(small), len(full))
    assert all(r["insurance_verified"] is not None for r in rows_full if r["insurance"])


def test_without_the_column_the_loader_never_names_it(client, db_session, seeded):
    """A database before the engine migration: the page SELECTs never name
    the column (it would fail there), and the list still answers."""
    import app.serializers as serializers

    serializers._verified_column_present = False
    try:
        seen, _body = _statements(db_session, client, "/offices?limit=500", auth_headers("staff@example.org"))
    finally:
        _reset_insurance_verified_cache()
    assert not [s for s in seen if "office_insurance_status.verified_at" in s]
