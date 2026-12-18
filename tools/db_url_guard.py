"""
The shared database-URL guard for scripts that connect to a database.

Classifies a *resolved* connection URL (after an `env:<path>` indirection has
already been read) as one of SQLITE, LOCAL_POSTGRES, MASTER (the shared
directory project) or PRODUCTION, and
refuses anything else -- never on a substring of the raw text, always on the
parsed URL (`sqlalchemy.engine.make_url`), case-insensitively, checking every
part (the raw string, the username, the host, the database name, and every
query value), not only the place a project ref is expected to appear.

The rules:
  - a host is read exactly -- a comma or any whitespace in it is refused,
    because libpq reads a comma-joined host as a list and tries each one in
    turn, and a stray host placed first (with a real one placed second just
    to satisfy a naive check) would otherwise be tried first, silently,
    under the real credentials;
  - the pooler host is matched against `_POOLER_HOST_RE` exactly, never with
    `endswith`, which a comma-joined host could also satisfy from its last
    piece alone;
  - PGHOSTADDR, PGSERVICE or PGSERVICEFILE being set in the environment is
    refused outright -- libpq honors them regardless of what the URL itself
    says, so no check on the URL's text can see past them;
  - PGHOST being set while the URL names no host of its own is refused for
    the same reason;
  - a postgresql URL's query parameters are an ALLOW-list (`sslmode`,
    `sslrootcert`, `connect_timeout`, `application_name`), not a refuse-list --
    a refuse-list of libpq's own redirecting parameters would miss `dsn`, which
    can itself carry a whole second connection string.

**Settings.** The two hosted projects this guard recognizes by project ref are
read from the environment each time `classify_url` runs:
  - `DB_GUARD_PRODUCTION_REF`: the production project's ref;
  - `DB_GUARD_SHARED_REF`: the shared directory project's ref (a separate
    project that holds the shared directory; the code calls this class
    MASTER).
Both are empty by default. An empty setting recognizes nothing: no URL is
classified PRODUCTION or MASTER, and a hosted address that would have matched
falls to `UnrecognisedHost` like any other remote host, which every script in
this repository refuses. A set value must be letters and digits only; any
other value is refused. Every structural check below runs whether or not the
settings are set.

**Source and target roles**, for a script that copies from one database into
another:
  - a source may be SQLite, a local Postgres, or the shared directory
    project -- never production;
  - a target may be SQLite, a local Postgres, or (only with the caller's own
    `--target-production` confirmation) production -- never the shared
    directory project, and
    the confirmation flag is refused when the target is not actually
    production, so it never becomes a habit.

This module never opens a connection. It reads text and raises `DbUrlRefused`
before anything is ever attempted."""
import os
import re
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

# Run as `python tools/<name>.py`: the repository root, which holds the `app` package, goes on the path.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.pg_driver  # noqa: E402, F401  (bare postgresql:// stays on psycopg2 under SQLAlchemy 2.1)


class DbUrlRefused(RuntimeError):
    """A URL failed classification or a role check, before any connection was
    attempted."""


class UnrecognisedHost(DbUrlRefused):
    """Raised only by `classify_url`'s final fallback: every structural check
    already passed -- the query allow-list, the redirecting-environment-
    variable checks, the comma/whitespace host check, and the
    production/shared-ref-present-but-wrong-shape checks -- and the host is
    simply not sqlite, not a local Postgres, and not the shared directory
    project's or production's own exact shape. With both ref settings empty
    (the default), every remote host ends here.

    A caller that wants to stay general-purpose for an unrecognized remote
    host (single-database mode's `DATABASE_URL`, which has always run against
    whatever host it names) may catch this subclass specifically and let it
    through. Every other `DbUrlRefused` is a structural attack shape -- a
    disallowed query parameter, a redirecting environment variable, a
    comma-joined host, a ref that names production or the shared directory
    project away from its own exact shape -- and must never be swallowed the same way, in any
    mode."""


# ---------------------------------------------------------------------------
# The two projects this guard recognizes by ref: production, and the shared
# directory project. Both refs are settings, read at classify time.
# ---------------------------------------------------------------------------

PRODUCTION_REF_SETTING = "DB_GUARD_PRODUCTION_REF"
SHARED_REF_SETTING = "DB_GUARD_SHARED_REF"
_REF_RE = re.compile(r"^[a-z0-9]+$")


def _ref_setting(name: str) -> str:
    """The lower-cased ref a setting holds, or "" when it is unset or blank.
    Anything but letters and digits is refused, so a stray value can never
    match the wrong part of a URL."""
    value = (os.environ.get(name) or "").strip().lower()
    if value and not _REF_RE.match(value):
        raise DbUrlRefused(f"Refusing: {name} must hold letters and digits only.")
    return value


def production_ref() -> str:
    """The production project's ref (`DB_GUARD_PRODUCTION_REF`), or ""."""
    return _ref_setting(PRODUCTION_REF_SETTING)


def shared_ref() -> str:
    """The shared directory project's ref (`DB_GUARD_SHARED_REF`), or ""."""
    return _ref_setting(SHARED_REF_SETTING)


_ALLOWED_QUERY_PARAMS = frozenset({"sslmode", "sslrootcert", "connect_timeout", "application_name"})

# Matched exactly, never with `endswith` -- `endswith` also lets a comma-joined host through
# whenever its LAST piece happens to be a real pooler host.
_POOLER_HOST_RE = re.compile(r"^aws-\d+-[a-z0-9-]+\.pooler\.supabase\.com$")

# libpq redirects a connection to whatever these name, regardless of what the
# URL itself says -- no check on the URL's own text can see past them.
_REDIRECTING_ENV_VARS = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")

SQLITE = "sqlite"
LOCAL_POSTGRES = "local_postgres"
MASTER = "master"
PRODUCTION = "production"

# An exact allow-list of drivernames, one family per database this guard
# classifies. A prefix test such as `drivername.startswith("sqlite")` is also
# true for `sqlite+libsql://...` (a REMOTE database) and `sqlitecloud://...`
# (also remote, and not SQLite at all despite the name) -- both would be
# classified SQLITE and handed straight through, past every Postgres-only
# check below (the query allow-list, the redirecting-env-var checks, the
# production/shared-project ref checks), as if they were a local file. So the PARSED
# drivername must be an EXACT, case-sensitive member of a fixed list, and a
# driver this guard was never told about is refused outright.
#
# The repository spells its two drivers as bare "sqlite" and bare
# "postgresql" (psycopg2-binary is the only Postgres driver in
# requirements.txt, and app/pg_driver.py, imported above, keeps a bare
# "postgresql://" URL on it now that SQLAlchemy 2.1's own default is
# psycopg 3). The "+pysqlite" and "+psycopg2" spellings are included because
# they name the SAME two drivers under SQLAlchemy's explicit dialect name
# (pysqlite is the stdlib sqlite3 driver; psycopg2 is the one Postgres driver
# installed), so a URL that spells a driver out is not a new database.
_ALLOWED_SQLITE_DRIVERNAMES = frozenset({"sqlite", "sqlite+pysqlite"})
_ALLOWED_POSTGRESQL_DRIVERNAMES = frozenset({"postgresql", "postgresql+psycopg2"})


def _url_pieces(raw: str, parsed) -> list:
    query_values = []
    for v in parsed.query.values():
        if isinstance(v, (list, tuple)):
            query_values.extend(str(x) for x in v)
        else:
            query_values.append(str(v))
    return [raw, parsed.username or "", parsed.host or "", parsed.database or "", *query_values]


def classify_url(url: str) -> str:
    """One of SQLITE, LOCAL_POSTGRES, MASTER or PRODUCTION. Raises
    `DbUrlRefused` for anything else. PRODUCTION and MASTER are possible only
    when their ref settings are set (see the module docstring).

    Production is the one remote class a copy script may accept as a write
    target, so it gets the strictest reading here, not the loosest. The
    production ref is scanned for everywhere in the URL, but that scan only
    picks *which* class to hold a URL to; it never returns a class by itself.
    Every postgresql URL runs the query allow-list, the
    PGHOSTADDR/PGSERVICE/PGSERVICEFILE/PGHOST checks and the comma/whitespace
    host check first, whatever ref it does or does not carry -- a URL merely
    naming production must never skip the very checks that would otherwise
    catch it redirecting somewhere else. PRODUCTION is then returned only for
    its exact pinned shape: the pooler host with user `postgres.<production
    ref>`, or the production direct host with the plain `postgres` user.
    Anything else that names the production ref anywhere -- a stranger host
    with the ref in a query value, in `application_name`, as the database
    name, on `127.0.0.1`, alongside the shared directory project's own
    shape, upper-cased,
    whatever -- is refused outright rather than classified PRODUCTION. With
    `--target-production`, that label is the one thing this guard's caller
    hands a write to, so a URL that only echoes the ref must never reach
    `create_engine` aimed at a host that is not production at all, under the
    production password.

    The shared directory project's ref gets the same "checked everywhere, not
    only where it is expected" treatment, but with one difference from
    production, on purpose: production is refused wherever its ref appears
    and is not its own exact shape, full stop, because production must never
    be reachable by this guard's caller under any name. The shared directory
    project is not always refused -- a copy script may *read* it -- so a bare
    ref match on a URL that is not actually shaped like that project's own
    address (its pooler
    host, or its direct `db.<ref>.supabase.co` host) is refused outright
    rather than trusted, except in one place: a `127.0.0.1`/`localhost` URL
    that also carries the ref (in its username, its database name, or a query
    value such as `application_name`) is classified MASTER rather than
    silently accepted as an anonymous local Postgres. Otherwise a local tunnel
    or forward would read as a plain local Postgres, with no restriction at
    all, while actually naming the shared directory project. Classifying it
    as MASTER instead means the existing role
    rules do the refusing: MASTER can never be a target, and can only ever be
    a literal `--source-url`/`--target-url` argument through `env:<path>`,
    whatever host it claims to sit on. Production gets no such local-host
    carve-out -- there is no legitimate reason for a production URL to ever
    resolve through a local port, so one that does is simply refused."""
    raw = url or ""
    prod_ref = production_ref()
    shared = shared_ref()
    try:
        parsed = make_url(raw)
    except Exception as exc:
        raise DbUrlRefused(f"Could not parse a database URL ({type(exc).__name__}).") from None

    pieces = _url_pieces(raw, parsed)
    # An empty ref recognizes nothing ("" is a substring of every string).
    production_ref_present = bool(prod_ref) and any(prod_ref in p.lower() for p in pieces)
    master_ref_present = bool(shared) and any(shared in p.lower() for p in pieces)

    # Exact, case-sensitive allow-list membership -- never a prefix test.
    # `drivername` is read as SQLAlchemy parsed it, uncased: a capitalized or otherwise-not-exactly-listed spelling (including one
    # `make_url` still manages to parse with embedded whitespace) is refused
    # here rather than silently normalized and accepted, on purpose -- this
    # guard makes no assumption about which drivers a caller further down
    # treats case-insensitively.
    drivername = parsed.drivername or ""
    if drivername in _ALLOWED_SQLITE_DRIVERNAMES:
        return SQLITE
    if drivername not in _ALLOWED_POSTGRESQL_DRIVERNAMES:
        raise DbUrlRefused(
            "Refusing: a database URL's drivername must be exactly one of "
            + ", ".join(sorted(_ALLOWED_SQLITE_DRIVERNAMES | _ALLOWED_POSTGRESQL_DRIVERNAMES))
            + f" (got {drivername!r}).")

    query_keys = {k.lower() for k in parsed.query.keys()}
    if not query_keys <= _ALLOWED_QUERY_PARAMS:
        raise DbUrlRefused(
            "Refusing: a postgresql URL may only carry sslmode, sslrootcert, "
            "connect_timeout or application_name as query parameters.")

    # Checked against the process environment, not the URL -- libpq honors
    # them regardless of what DATABASE_URL itself names. Run for every
    # postgresql URL, production-shaped or not, before any class is returned.
    for var in _REDIRECTING_ENV_VARS:
        if os.environ.get(var):
            raise DbUrlRefused(
                f"Refusing: {var} is set in the environment, which libpq would use to redirect "
                "this connection regardless of what the URL itself names.")

    host = (parsed.host or "").lower()
    if os.environ.get("PGHOST") and not host:
        raise DbUrlRefused(
            "Refusing: PGHOST is set in the environment and the URL names no host of its own -- "
            "libpq would use PGHOST instead.")

    # A host may never carry a comma or whitespace -- libpq reads a comma-separated host as a LIST
    # and tries each one in turn, trying a stranger host first while every
    # naive check here still reads "allowed" because a real pooler host sits
    # second, purely to satisfy it.
    if "," in host or any(ch.isspace() for ch in host):
        raise DbUrlRefused(
            "Refusing: the URL's host may not contain a comma or whitespace -- libpq reads "
            "a comma-separated host as several hosts and tries each one in turn.")

    username = (parsed.username or "").lower()

    # Production's own two pinned shapes, checked before anything else gets
    # to claim the ref. Note this is narrower than the shared directory
    # project's own shape check below on purpose -- the direct host only
    # counts with the plain "postgres" user here, never "postgres.<ref>" --
    # because production is the one class a write can ever reach, and the
    # fewer shapes accepted, the smaller the surface a stolen or mistyped
    # credential could be aimed at.
    is_production_shape = bool(prod_ref) and ((
        _POOLER_HOST_RE.match(host) is not None
        and username == f"postgres.{prod_ref}"
    ) or (
        host == f"db.{prod_ref}.supabase.co" and username == "postgres"
    ))
    if is_production_shape:
        return PRODUCTION
    if production_ref_present:
        # The production ref names itself somewhere in this URL, but the host
        # and user are not production's own exact shape -- refused outright,
        # never classified PRODUCTION, so this can never be handed to
        # create_engine under --target-production against a host that is not
        # actually production.
        raise DbUrlRefused(
            "Refusing: the production ref appears in this URL, but the host and user are not "
            "production's own exact shape.")

    is_master_shape = bool(shared) and ((
        _POOLER_HOST_RE.match(host) is not None and username == f"postgres.{shared}"
    ) or (
        # NOTE (a): the direct host already names the project in its own
        # hostname, so Supabase's plain "postgres" user for it is not a false
        # host -- it is not only "postgres.<ref>" that may reach it.
        host == f"db.{shared}.supabase.co"
        and username in (f"postgres.{shared}", "postgres")
    ))

    if host in ("127.0.0.1", "localhost"):
        if master_ref_present:
            return MASTER
        return LOCAL_POSTGRES

    if is_master_shape:
        return MASTER
    if master_ref_present:
        # The ref names the shared directory project somewhere in this URL,
        # but the host is not that project's own -- refused outright rather
        # than trusted, so an unrelated remote host cannot borrow its name
        # just by carrying its ref in, say, a query value.
        raise DbUrlRefused(
            "Refusing: the shared directory project's ref appears in this URL, but the host is "
            "not that project's own pooler or direct address.")

    raise UnrecognisedHost("Refusing: unrecognised database host.")


def check_source_role(role: str) -> None:
    """A source may be SQLite, a local Postgres, or the shared directory
    project -- never production."""
    if role == PRODUCTION:
        raise DbUrlRefused("Refusing: production can never be a copy source.")


def check_target_role(role: str, target_production_flag: bool) -> None:
    """A target may be SQLite, a local Postgres, or (only with
    `target_production_flag`) production -- never the shared directory
    project. The flag is
    refused when the target is not actually production, so it never becomes
    a habit that is on by default."""
    if role == MASTER:
        raise DbUrlRefused("Refusing: the shared directory project can never be a copy target.")
    if role == PRODUCTION and not target_production_flag:
        raise DbUrlRefused(
            "Refusing: the target is production. Pass --target-production to confirm, "
            "even for a dry run.")
    if target_production_flag and role != PRODUCTION:
        raise DbUrlRefused(
            "Refusing: --target-production was given but the target is not production.")


# ---------------------------------------------------------------------------
# The shared directory project's write lock.
# ---------------------------------------------------------------------------
# The ONE Postgres advisory-lock id every writer to the shared directory project takes ("RFXMW" as
# bytes, 353367510359). Any other program that writes to that project must take the same id.
MASTER_WRITE_LOCK = 0x5246584D57
MASTER_LOCK_WAIT_SECONDS = 120
_POOLER_TRANSACTION_PORT = 6543


class MasterLockRefused(DbUrlRefused):
    """The shared directory project's write lock could not be taken (held by another writer past the wait, or the
    connection cannot hold a session lock). Raised before any write."""


_HELD_LOCKS: dict = {}


def take_master_write_lock(bind) -> bool:
    """For a writing session on the MASTER, wait (at most `MASTER_LOCK_WAIT_SECONDS`) for the session
    advisory lock `MASTER_WRITE_LOCK`, then keep it until the process ends or `release_master_write_lock`.
    A no-op, False, for SQLite, a local Postgres, production, or anything not classified MASTER.

    The lock is held on a connection of its own (autocommit, never pooled), so it stays held through
    the writer's own commits and pool recycling. The transaction pooler (port 6543) cannot hold a
    session lock: refused. `bind` is an Engine, a Connection or a Session's bind."""
    url = getattr(bind, "url", None)
    if url is None:
        return False
    dialect = getattr(getattr(bind, "dialect", None), "name", "postgresql")
    if dialect != "postgresql":
        return False      # only Postgres has advisory locks (a SQLite file is a test stand-in)
    try:
        role = classify_url(str(url))
    except DbUrlRefused:
        return False
    if role != MASTER:
        return False
    if url.port == _POOLER_TRANSACTION_PORT:
        raise MasterLockRefused(
            "Refusing: port 6543 (the transaction pooler) cannot hold the shared directory project's write "
            "lock; use 5432.")
    key = url.render_as_string(hide_password=True)
    if key in _HELD_LOCKS:
        return True
    import atexit

    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.pool import NullPool

    engine = create_engine(url, poolclass=NullPool, hide_parameters=True)
    conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        conn.execute(text(f"SELECT set_config('lock_timeout', '{int(MASTER_LOCK_WAIT_SECONDS)}s', false)"))
        conn.execute(text(f"SELECT pg_advisory_lock({int(MASTER_WRITE_LOCK)})"))
    except DBAPIError:
        conn.close()
        engine.dispose()
        raise MasterLockRefused(
            "Refusing: another writer holds the shared directory project's write lock. Nothing was "
            "written.") from None
    _HELD_LOCKS[key] = (engine, conn)
    atexit.register(release_master_write_lock)
    return True


def release_master_write_lock() -> None:
    """Let go of every lock this process holds (safe to call twice)."""
    from sqlalchemy import text

    for key in list(_HELD_LOCKS):
        engine, conn = _HELD_LOCKS.pop(key)
        try:
            conn.execute(text(f"SELECT pg_advisory_unlock({int(MASTER_WRITE_LOCK)})"))
        except Exception:  # the connection may already be gone; closing it frees the lock anyway
            pass
        try:
            conn.close()
            engine.dispose()
        except Exception:
            pass
