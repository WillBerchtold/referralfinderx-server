"""The schema migration runner.

The database schema is built and changed only by the revisions listed in
`REVISIONS`, applied in order by `python -m app.admin db upgrade`. Each applied
revision leaves one row in the `schema_migrations` table, so the runner always
knows where a database stands:

* `status(engine)` reads it and changes nothing;
* `upgrade(engine)` applies every revision the database does not have yet, in
  order, in one transaction together with their `schema_migrations` rows, so
  a failure leaves the database exactly as it was before the command;
* `check_at_head(engine)` is what the API calls when it starts: it refuses to
  serve (`SchemaNotAtHead`, one plain sentence) unless every revision in
  `REVISIONS` is applied and nothing else is.

The runner refuses, and changes nothing, when the database records a revision
this code does not know (it was upgraded by newer code; running older code on
it could corrupt data), and when it finds application tables but no
`schema_migrations` table (a database built some other way; the runner will
not guess what is in it).

**The baseline.** Revision `0001_baseline` creates the whole schema on an empty
database. Its SQL was generated once from the models (`app/models.py`) for each
supported database, SQLite and PostgreSQL, and is kept frozen in
`app/migrations/sql/`: a later change to the models never alters what the
baseline creates. A schema change is a new revision appended to `REVISIONS`.
`tests/test_migrations.py` checks that the baseline plus every later revision
builds exactly the schema the models describe, on SQLite and on PostgreSQL.

On PostgreSQL the baseline also turns on row-level security on every table,
with no policies, and revokes table access from the `anon` and `authenticated`
roles when those roles exist (they do on a Supabase project). The API connects
as the table owner role, which row-level security does not restrict; any other
client that reaches the database with those public roles, such as the
project's REST endpoint, reads and writes nothing.

No third-party migration library is used: the runner is this file and the
revision files, so the project needs no new dependency.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Column, DateTime, MetaData, String, Table, create_engine, event, inspect, text
from sqlalchemy.engine import Connection, Engine

#: Every revision, oldest first. Append only; never edit or reorder an entry
#: that has shipped.
REVISIONS: tuple[str, ...] = (
    "0001_baseline",
    "0002_sign_in_setup_links",
    "0003_geo_town_name_lookup",
    "0004_office_points",
    "0005_office_place_suggestions",
    "0006_office_point_unreadable",
)

HEAD = REVISIONS[-1]

SQL_DIR = Path(__file__).resolve().parent / "sql"

#: Supported database dialects (the SQLAlchemy dialect names).
DIALECTS = ("sqlite", "postgresql")

# Its own metadata, not the models' `Base`: the bookkeeping table is the
# runner's, and `Base.metadata.create_all` never builds it.
_runner_metadata = MetaData()
schema_migrations = Table(
    "schema_migrations",
    _runner_metadata,
    Column("revision", String(64), primary_key=True),
    Column("applied_at", DateTime(timezone=True), nullable=False),
)

# Any number, the same in every process: two `db upgrade` runs at once on
# PostgreSQL take turns rather than both applying the same revision.
_PG_LOCK_KEY = 7_303_202_601


class MigrationError(RuntimeError):
    """The runner refused to act; the message says why, in plain words."""


class SchemaNotAtHead(RuntimeError):
    """The database is not at the schema this code expects."""


@dataclass
class Status:
    dialect: str
    has_table: bool
    applied: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    foreign_tables: list[str] = field(default_factory=list)

    @property
    def at_head(self) -> bool:
        return self.has_table and not self.pending and not self.unknown

    def describe(self) -> str:
        """One plain paragraph saying where the database stands."""
        if self.unknown:
            return ("The database records revisions this code does not know: "
                    + ", ".join(self.unknown)
                    + ". It was upgraded by newer code; run that code, not this one.")
        if not self.has_table and self.foreign_tables:
            return ("The database has tables but no schema_migrations table, so it was not built by "
                    "this runner. Use an empty database, or move the data into one built with "
                    "`python -m app.admin db upgrade`.")
        if not self.has_table:
            return "The database is empty. Run `python -m app.admin db upgrade` to build the schema."
        if self.pending:
            return (f"The database is at {self.applied[-1] if self.applied else 'no revision'}; "
                    f"{len(self.pending)} revision(s) to apply: " + ", ".join(self.pending)
                    + ". Run `python -m app.admin db upgrade`.")
        return f"The database is at the current revision, {HEAD}."


def _module(revision: str):
    return importlib.import_module(f"{__name__}.r{revision}")


def baseline_sql(dialect: str, revision: str = "0001_baseline") -> list[str]:
    """The frozen statements of `revision` for `dialect`, in order.

    Statements in the file are separated by a line holding only `;;`, so a
    statement may itself contain semicolons (a function body)."""
    if dialect not in DIALECTS:
        raise MigrationError(f"Unsupported database: {dialect}. Supported: {', '.join(DIALECTS)}.")
    path = SQL_DIR / f"{revision}.{dialect}.sql"
    statements = []
    for chunk in path.read_text(encoding="utf-8").split("\n;;\n"):
        lines = [ln for ln in chunk.splitlines() if not ln.lstrip().startswith("--")]
        statement = "\n".join(lines).strip()
        if statement:
            statements.append(statement)
    return statements


def _read_status(conn: Connection) -> Status:
    dialect = conn.dialect.name
    names = set(inspect(conn).get_table_names())
    has_table = "schema_migrations" in names
    applied: list[str] = []
    if has_table:
        applied = [r for (r,) in conn.execute(text("SELECT revision FROM schema_migrations"))]
    known = set(REVISIONS)
    unknown = sorted(r for r in applied if r not in known)
    applied_known = [r for r in REVISIONS if r in set(applied)]
    pending = [r for r in REVISIONS if r not in set(applied)]
    foreign = sorted(names - {"schema_migrations"}) if not has_table else []
    return Status(dialect=dialect, has_table=has_table, applied=applied_known, pending=pending,
                  unknown=unknown, foreign_tables=foreign)


def status(engine: Engine) -> Status:
    """Where the database stands. Reads only."""
    with engine.connect() as conn:
        return _read_status(conn)


def check_at_head(engine: Engine) -> None:
    """Raise `SchemaNotAtHead` unless the database is exactly at `HEAD`."""
    try:
        current = status(engine)
    except Exception as exc:  # the database cannot be read at all
        raise SchemaNotAtHead(f"Refusing to start: the database could not be read ({type(exc).__name__}).") from exc
    if not current.at_head:
        raise SchemaNotAtHead("Refusing to start: " + current.describe())


def record(conn: Connection, revision: str) -> None:
    """Write `revision`'s row in `schema_migrations` (creating the table when
    missing). Used by `upgrade`, and by the test suite's copied SQLite schema,
    which `tests/test_migrations.py` proves identical to the baseline."""
    _runner_metadata.create_all(conn, tables=[schema_migrations], checkfirst=True)
    conn.execute(schema_migrations.insert().values(revision=revision, applied_at=datetime.now(timezone.utc)))


def upgrade(engine: Engine, *, dry_run: bool = False) -> list[str]:
    """Apply every pending revision, in order; return the ones applied (or,
    with `dry_run`, the ones that would be). Applying is idempotent: a
    database already at head is left untouched and `[]` is returned."""
    dialect = engine.dialect.name
    if dialect not in DIALECTS:
        raise MigrationError(f"Unsupported database: {dialect}. Supported: {', '.join(DIALECTS)}.")
    done: list[str] = []
    runner = _transactional_sqlite(engine) if dialect == "sqlite" else engine
    try:
        with runner.begin() as conn:
            done = _upgrade_in(conn, dialect, dry_run)
    finally:
        if runner is not engine:
            runner.dispose()
    return done


def _transactional_sqlite(engine: Engine) -> Engine:
    """An engine on the same SQLite file whose transactions cover DDL too.

    Python's sqlite3 driver opens a transaction only before data changes, so a
    CREATE TABLE would commit on its own and a failed upgrade could leave half
    a schema behind. This engine turns the driver's own handling off and
    begins every transaction itself (the recipe in SQLAlchemy's SQLite notes).
    An in-memory database cannot be reopened, so it is used as given."""
    database = engine.url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return engine
    own = create_engine(engine.url)

    @event.listens_for(own, "connect")
    def _no_driver_transactions(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(own, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return own


def _upgrade_in(conn: Connection, dialect: str, dry_run: bool) -> list[str]:
    """`upgrade`'s work, inside the caller's transaction."""
    done: list[str] = []
    if dialect == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PG_LOCK_KEY})
    current = _read_status(conn)
    if current.unknown or (not current.has_table and current.foreign_tables):
        raise MigrationError(current.describe())
    if dry_run:
        return list(current.pending)
    for revision in current.pending:
        _module(revision).upgrade(conn)
        record(conn, revision)
        done.append(revision)
    return done
