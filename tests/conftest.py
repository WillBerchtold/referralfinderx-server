import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The maintenance scripts in tools/ (route_audit, db_url_guard, the backfills) are imported by name.
sys.path.append(str(Path(__file__).resolve().parent.parent / "tools"))
# First, before any app module reads its settings: the no-live guard (tests/no_live.py). No test reaches a database
# off this machine, a live host or a production .env file; inherited production settings are removed for the session.
from .no_live import install as _install_no_live  # noqa: E402
from .no_live import scrub_environ as _scrub_environ

_scrub_environ()
_install_no_live()
os.environ["AUTH_DEV_MODE"] = "1"
os.environ["APP_ENV"] = "development"  # the development sign-in starts only when this says so
os.environ["RATE_LIMIT_DISABLED"] = "1"
os.environ.pop("SUPABASE_JWT_SECRET", None)
os.environ.pop("SUPABASE_URL", None)
# The mail backend is the log default unless a test chooses another; settings inherited from the machine never apply.
for _name in [n for n in os.environ if n.startswith("SMTP_")] + ["MAIL_BACKEND", "MAIL_FROM", "MAIL_REPLY_TO"]:
    os.environ.pop(_name, None)
# The API's hourly closing-day pass starts with the app unless SCHEDULED_CLOSURES=0;
# off for the suite, so no TestClient starts a background loop. A test that wants it sets the variable itself.
os.environ.setdefault("SCHEDULED_CLOSURES", "0")
# The map's address lookups (app/map_places.py) are off for the suite: no pass starts and nothing is sent. A test
# that reads the switch on sets the variable itself; the sending is tested with saved answers, never the service.
os.environ.setdefault("ADDRESS_LOOKUPS", "0")
# Pin DATABASE_URL to a throwaway SQLite file for the whole test session, set
# before any test module is collected, so no test can ever reach a database
# named in the environment of the machine running the suite. app.auth
# re-checks AUTH_DEV_MODE against the live DATABASE_URL on every
# importlib.reload (tests/test_mfa.py).
#
# One file per test process, in a temp folder, never ./referralfinderx.db in
# the working folder: under pytest-xdist every worker gets its own.
# The xdist workers inherit the controller's environment, so a value this
# file set in another process (RFX_TEST_DB_PID) is replaced, never shared; a
# DATABASE_URL someone set by hand is kept.
_db_pid = os.environ.get("RFX_TEST_DB_PID")
if "DATABASE_URL" not in os.environ or (_db_pid and _db_pid != str(os.getpid())):
    os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp(prefix='rfx-test-db-')}/referralfinderx.db"
    os.environ["RFX_TEST_DB_PID"] = str(os.getpid())

# The API refuses to start unless its database is at the current schema
# revision, so the per-process file made above is built the way an install is:
# by the migration runner (`python -m app.admin db upgrade`).
if os.environ.get("RFX_TEST_DB_PID") == str(os.getpid()):
    from app import migrations as _migrations
    from app.db import engine as _session_engine

    _migrations.upgrade(_session_engine)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import sessionmaker

from app.db import Base, get_db
from app.main import app
from app.models import (
    ChangeRequest,
    CustomColumn,
    InsurancePlan,
    LocationMapping,
    Notification,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    OfficeInsuranceStatus,
    Organization,
    PersonalNote,
    Role,
    SavedFilter,
    Specialty,
    Status,
    Subspecialty,
    SupportTicket,
    TicketMessage,
    UsageEvent,
    User,
)
from app.snapshots import create_snapshot

from ._schema_template import empty_schema_file

# One empty-schema SQLite file per process, copied for each test: create_all
# on 80 tables cost ~0.6 s a test, the copy well under 1 ms, and it was most
# of the suite's time on GitHub. The template and its key live in
# tests/_schema_template.py, shared with the test files that build their own
# engine.
_empty_schema_file = empty_schema_file


# Did this test's own phases all pass? Read by db_session's teardown.
_PHASES_PASSED = pytest.StashKey[dict]()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    item.stash.setdefault(_PHASES_PASSED, {})[report.when] = report.passed
    return report


def _remove_sqlite_files(db: Path) -> None:
    for path in (db, *(db.with_name(db.name + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


@pytest.fixture()
def db_session(request, tmp_path):
    _empty_schema_file(tmp_path / "test.db")
    engine = create_engine(f"sqlite:///{tmp_path}/test.db", connect_args={"check_same_thread": False})

    # SQLite ships with FK enforcement off; production Postgres does not. The
    # pragma is per-connection, so apply it from a connect listener rather than
    # once -- the pool can hand out more than one connection over a test.
    @event.listens_for(engine, "connect")
    def _enforce_fks(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    # No create_all here. On the copied template it was a
    # no-op that still inspected every table (~15 ms a test, ~4 min of a serial
    # run): the template's key holds every table name in the metadata at copy
    # time, so the copy already has every table create_all could add.
    TestingSession = sessionmaker(bind=engine)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        # Every test wrote a ~2.4 MB database here, ~38 GB a full
        # run, and pytest kept the last three runs' folders. Once the test has passed
        # (setup and call), the engine's pooled connections are closed and the file is
        # deleted; a failed test keeps it, with its folder, for whoever debugs it.
        # pytest.ini's tmp_path_retention_policy = failed removes the rest of a passed
        # test's folder too; this covers a run that overrides that option.
        engine.dispose()
        phases = request.node.stash.get(_PHASES_PASSED, {})
        if phases.get("setup") and phases.get("call"):
            _remove_sqlite_files(tmp_path / "test.db")


@pytest.fixture()
def seeded(db_session):
    # Synthetic, never a real health center.
    org = Organization(name="Synthetic Community Health", slug="synthetic-community-health")
    db_session.add(org)
    db_session.flush()

    users = {
        "lite": User(org_id=org.id, username="lite", email="lite@example.org",
                     auth_email="lite@example.org", role=Role.lite),
        "staff": User(org_id=org.id, username="staff", email="staff@example.org",
                      auth_email="staff@example.org", role=Role.staff),
        "steward": User(org_id=org.id, username="steward", email="steward@example.org",
                        auth_email="steward@example.org", role=Role.steward),
        "owner": User(org_id=org.id, username="owner", email="owner@example.org",
                      auth_email="owner@example.org", role=Role.owner),
    }
    for u in users.values():
        db_session.add(u)
    db_session.flush()

    ashcombe = InsurancePlan(org_id=org.id, name="Ashcombe Health")
    nfp_medicaid = InsurancePlan(org_id=org.id, name="NFP Medicaid")
    db_session.add_all([ashcombe, nfp_medicaid])
    db_session.flush()

    db_session.add(LocationMapping(org_id=org.id, town="Waukesha", region="Waukesha County"))
    db_session.add(LocationMapping(org_id=org.id, town="New Berlin", region="Waukesha County"))

    o1 = Office(org_id=org.id, provider_name="Dunholt Cardiology", specialty="Cardiology",
                location="Waukesha", region="Waukesha County", pedi=Status.declined)
    o2 = Office(org_id=org.id, provider_name="Rivenmoor Cardio", specialty="Cardiology",
                location="New Berlin", region="Waukesha County", pedi=Status.accepted)
    db_session.add_all([o1, o2])
    db_session.flush()

    db_session.add(OfficeInsuranceStatus(office_id=o1.id, plan_id=ashcombe.id, status=Status.accepted))
    db_session.add(OfficeInsuranceStatus(office_id=o1.id, plan_id=nfp_medicaid.id, status=Status.declined))
    db_session.add(OfficeInsuranceStatus(office_id=o2.id, plan_id=nfp_medicaid.id, status=Status.accepted))
    db_session.commit()

    return {"org": org, "users": users, "offices": {"cardio_pdvc": o1, "cardio_cranston": o2},
            "plans": {"Ashcombe Health": ashcombe, "NFP Medicaid": nfp_medicaid}}


@pytest.fixture()
def sqlite_real_savepoints(db_session):
    """Opt in: the test database opens a real transaction (BEGIN) before its first statement, as Postgres does.

    pysqlite's default opens one only before INSERT/UPDATE/DELETE, so a SAVEPOINT that is the transaction's first
    write starts the transaction itself and its RELEASE commits -- a later rollback cannot undo it, which Postgres
    never does. SQLAlchemy's documented pysqlite recipe; opt-in, because a read now holds SQLite's shared lock until
    the session ends its transaction. Used where a flow writes inside `begin_nested()`
    (for example `ticket_flow.send_to_vendor`)."""
    engine = db_session.get_bind()
    db_session.close()
    engine.dispose()

    @event.listens_for(engine, "connect")
    def _no_pysqlite_transactions(dbapi_conn, _record):
        dbapi_conn.isolation_level = None
        # That held shared lock means a write on a second connection (the first sign-in stamp,
        # `auth._stamp_first_sign_in`) can never get through while the request's session is open: the holder is
        # the same thread, waiting on the response. pysqlite's 5 s busy wait could only end in "database is
        # locked", which the stamp logs and drops, so every request paid 5 s for nothing. No wait: the same refusal, at once.
        dbapi_conn.execute("PRAGMA busy_timeout = 0")

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    return db_session


@pytest.fixture()
def client(db_session, seeded):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _s0t_password_change_is_proven(request, monkeypatch):
    """POST /me/password-changed asks the sign-in
    service for proof of a recent change (`GET /auth/v1/user`) before it changes anything. The file
    tests/test_own_password_change_sessions.py describes the route after a real,
    proven change, so for that one module the proof answers "proven" here
    instead of reaching the network. The proof's own cases (proven, not recent, unreachable) are in
    tests/test_kept_session_limits.py, which stubs the sign-in service itself."""
    if request.module.__name__.rsplit(".", 1)[-1] != "test_own_password_change_sessions":
        return
    from app.routers import password_changed

    monkeypatch.setattr(password_changed, "prove_recent_change", lambda *_a, **_k: password_changed.PROVEN)


RESERVED_EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "reserved-categories.json"


@pytest.fixture()
def filled_reserved_list(monkeypatch):
    """The hidden-categories mechanism with a filled list (the shipped list is empty): the setting points at
    tests/fixtures/reserved-categories.json for this test only."""
    from app import vocabulary
    monkeypatch.setenv("RESERVED_CATEGORIES_FILE", str(RESERVED_EXAMPLE))
    vocabulary.reset_cache_for_tests()
    yield RESERVED_EXAMPLE
    monkeypatch.delenv("RESERVED_CATEGORIES_FILE", raising=False)
    vocabulary.reset_cache_for_tests()


def auth_headers(email: str) -> dict:
    return {"X-Dev-User-Email": email}


# ── Two-tenant fixtures ──────────────────────────────────────────────────────
#
# `seeded` builds one organization.
# A tenant boundary cannot be tested against one organization: there is no
# second set of identifiers for a route to refuse. These fixtures build that
# second set, and give the first organization a matching set of rows, so the
# two are genuinely parallel and any check can run in either direction.
#
# Two things make a leak detectable mechanically:
#
# - Every text value a tenant owns carries that tenant's MARKER. A marker found
#   in the other tenant's response means a value crossed.
# - Every uuid-keyed row is recorded by id. An id found in the other tenant's
#   response means a row crossed, even if none of its text did.
#
# tests/test_tenant_isolation.py scans for both. Add a table to the application
# and it belongs here too, or the walk will not see it.

from .tenant_seed import MARKER_A, MARKER_B, _core_insert, _seed_tenant  # noqa: E402,F401  (re-exported)


@pytest.fixture()
def tenant_pair(db_session, seeded):
    """Two organizations holding the same shapes of row, told apart by marker.

    Organization A is `seeded`'s, extended; organization B is new, with its own
    account at every role. Returns {"a": bundle, "b": bundle}; every bundle key
    names a row the isolation walk substitutes into a path parameter.
    """
    org_b = Organization(name="Second Tenant", slug="second-tenant")
    db_session.add(org_b)
    db_session.flush()

    users_b = {
        role: User(org_id=org_b.id, username=f"b-{role}",
                   email=f"{role}@second-tenant.example.org", auth_email=f"{role}@second-tenant.example.org",
                   role=Role(role))
        for role in ("lite", "staff", "steward", "owner")
    }
    db_session.add_all(users_b.values())
    db_session.flush()

    return {
        "a": _seed_tenant(db_session, seeded["org"], seeded["users"], MARKER_A),
        "b": _seed_tenant(db_session, org_b, users_b, MARKER_B),
    }


def pytest_configure(config):
    # Tests that need a real Postgres. Skipped unless RFX_TEST_PG_DSN is set.
    config.addinivalue_line("markers", "pg: needs a real Postgres (RFX_TEST_PG_DSN); skipped otherwise")


# FastAPI keeps three module-level lru_caches (4096 entries each) in
# fastapi.dependencies.models that classify a dependency callable as generator / async
# generator / coroutine. Their key holds the callable itself, so every test's
# `app.dependency_overrides[get_db] = override_get_db` closure -- and with it that test's
# Session, Engine and SQLite page cache -- stayed alive for the rest of the process:
# about 1.3 MB per client test, 13.9 GB RSS by 69% of a serial run (OOM-killed in a 16 GB
# container) and the growth CI's four-calls-per-shard split works around. The caches
# only memoise `inspect` answers, recomputed on the next miss, so clearing them after
# each test changes nothing a test can see.
def _fastapi_callable_caches():
    try:
        from fastapi.dependencies import models as _fdm
    except ImportError:  # pragma: no cover
        return []
    return [obj for obj in vars(_fdm).values() if callable(getattr(obj, "cache_clear", None))]


_FASTAPI_CALLABLE_CACHES = _fastapi_callable_caches()


# Every ORM mapper keeps an LRU cache of its compiled
# INSERT/UPDATE/DELETE statements (`Mapper._compiled_cache`, 100 entries), keyed by the dialect. Each test's engine
# has its own dialect, so those entries can never be hit again, but they kept the last ~100 tests' dialects alive,
# about 1 MB each with SQLAlchemy's per-type memos (+201 MB over one file's 210 tests, ~1.1 GB
# per worker by the end of a whole run). Emptying them after each test costs nothing a test can see: the next
# statement compiles again, as it would have for the new dialect anyway.
def _clear_mapper_statement_caches():
    for mapper in Base.registry.mappers:
        cache = getattr(mapper, "_compiled_cache", None)
        if cache is not None:
            cache.clear()


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item, nextitem):
    for cached in _FASTAPI_CALLABLE_CACHES:
        cached.cache_clear()
    _clear_mapper_statement_caches()
