"""`tools/ticket_integrity.py --check`: the read-only N1 to N4 check."""
import ticket_integrity
from sqlalchemy import func, select, update

from app import ticket_flow
from app.db import Base
from app.models import SupportTicket, Team

from ._teams_helpers import add_member, clinic, make_org, make_team, make_user, now


def _counts(db):
    return {t.name: db.execute(select(func.count()).select_from(t)).scalar() for t in Base.metadata.sorted_tables}


def _run(db, monkeypatch, capsys, *args):
    import app.db as app_db

    class _Borrowed:
        """The test's own session, with close() a no-op so the fixture keeps it."""

        def __init__(self, s):
            self._s = s

        def __getattr__(self, name):
            return getattr(self._s, name)

        def close(self):
            pass

    monkeypatch.setattr(app_db, "SessionLocal", lambda: _Borrowed(db))
    rc = ticket_integrity.main(list(args))
    return rc, capsys.readouterr().out


def test_a_clean_clinic_passes(db_session, monkeypatch, capsys):
    c = clinic(db_session)
    # Every tenant clinic has its All staff row from the migration: a clean
    # clinic has one.
    make_team(db_session, c["org"], "All staff", ceiling="staff", kind="all_staff")
    db_session.commit()
    t = ticket_flow.file_ticket(db_session, org_id=c["org"].id, raiser=c["rosa"], category="data_problem",
                                subject="SYNTHETIC subject words", body="b")
    ticket_flow.take(db_session, c["dev"], t.id)
    db_session.commit()
    before = _counts(db_session)
    rc, out = _run(db_session, monkeypatch, capsys, "--check")
    assert rc == 0, out
    assert "problems:        0" in out
    assert "SYNTHETIC" not in out
    assert _counts(db_session) == before


def test_each_invariant_is_reported(db_session, monkeypatch, capsys):
    c = clinic(db_session)
    t1 = ticket_flow.file_ticket(db_session, org_id=c["org"].id, raiser=c["rosa"], category="data_problem",
                                 subject="s", body="b")
    t2 = ticket_flow.file_ticket(db_session, org_id=c["org"].id, raiser=c["rosa"], category="prior_auth",
                                 subject="s", body="b")
    db_session.commit()
    # Break things behind the flow's back, through Core (no listener sees it).
    db_session.execute(update(SupportTicket.__table__).where(SupportTicket.__table__.c.id == t1.id)
                       .values(status="in_progress"))                                   # N4
    db_session.execute(update(Team.__table__).where(Team.__table__.c.id == c["prior_auth"].id)
                       .values(ceiling="lite"))                                          # N2
    db_session.commit()
    rc, out = _run(db_session, monkeypatch, capsys, "--check", "--org", c["org"].id)
    assert rc == 1
    assert "N4_no_holder" in out and "N2_queue_cannot_work" in out
    assert t1.id in out and t2.id in out


def test_usage_error_without_check(monkeypatch, capsys):
    assert ticket_integrity.main([]) == 2


# --- tenant clinics with no All staff ---------------------------------------------------


def test_tenant_clinics_with_no_all_staff_are_counted_by_id(db_session, monkeypatch, capsys):
    """A tenant clinic with no All staff row is on the "not yet on teams"
    branch (its people keep their granted roles). Every tenant clinic gets
    All staff from the migration and it is never deleted, so the check counts
    any clinic without one: ids and counts only, never a name."""
    from app.models import Organization

    with_all_staff = clinic(db_session, name="Synthetic Qqintegrity One")
    make_team(db_session, with_all_staff["org"], "All staff", ceiling="staff", kind="all_staff")
    archived = make_org(db_session, name="Synthetic Qqintegrity Two")
    gone = make_team(db_session, archived, "All staff", ceiling="staff", kind="all_staff")
    gone.archived_at = now()
    missing = make_org(db_session, name="Synthetic Qqintegrity Three")
    core = Organization(name="Synthetic Qqintegrity Core", slug="synthetic-qqintegrity-core", kind="core")
    db_session.add(core)
    db_session.commit()
    before = _counts(db_session)

    rc, out = _run(db_session, monkeypatch, capsys, "--check")
    assert rc == 1, out
    # conftest's `seeded` org is not loaded here; the three tenant clinics
    # above are the only ones, and only `missing` has no All staff row. An
    # archived All staff still counts as the clinic's All staff (it is never
    # recreated); the core organization is not a tenant.
    assert "clinics with no All staff: 1" in out
    assert f"no_all_staff: clinic {missing.id}" in out
    assert with_all_staff["org"].id not in out and archived.id not in out and core.id not in out
    assert "Qqintegrity" not in out
    assert _counts(db_session) == before

    result = ticket_integrity.check(db_session)
    assert result["clinics_without_all_staff"] == [missing.id]
    # Kept apart from the per-ticket invariants, which other suites read alone.
    assert result["problems"] == []

    rc_one, out_one = _run(db_session, monkeypatch, capsys, "--check", "--org", with_all_staff["org"].id)
    assert rc_one == 0, out_one
    assert "clinics with no All staff: 0" in out_one
