"""
Database engine/session setup.

Local dev defaults to a SQLite file (zero-install). Production points
DATABASE_URL at a Postgres database. Every model uses
plain SQLAlchemy Core types that work identically on both, so the same
code path is exercised in tests and in production -- no SQLite-only
shortcuts.
"""
import os

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./referralfinderx.db")

_IS_SQLITE = DATABASE_URL.startswith("sqlite")


def _env_int(name: str, default: int, *, floor: int) -> int:
    """A whole number from the environment, at least `floor`; the default when
    unset, empty or not a number, so a dashboard typo cannot stop the API."""
    try:
        return max(floor, int(os.environ.get(name, "").strip()))
    except ValueError:
        return default


# SQLAlchemy's compiled-statement cache, per engine. Every filter combination
# of the office list is a new statement shape and each cached shape holds
# ~300 KB of statement objects; SQLAlchemy's default of 500, trimmed only at
# 1.5 x, lets one engine hold ~750 shapes, about 214 MB, and a scan of the
# office list fills it. 100 holds at most 150 shapes (~50 MB); a shape that
# fell out compiles again in a millisecond or two. The read-only master
# engine uses the same number.
QUERY_CACHE_SIZE = _env_int("DB_QUERY_CACHE_SIZE", 100, floor=0)

if _IS_SQLITE:
    connect_args = {"check_same_thread": False}
    engine_kwargs = {}
else:
    # Postgres sits a network hop away, often behind a connection pooler. When
    # that hop stalls, requests hang rather than erroring, and sessions are left
    # "idle in transaction" at BEGIN with no statement following. The settings
    # below bound both. A hung request is worse than a failed one -- the
    # client cannot retry what has not answered, and the sign-in form spun on it
    # with nothing to show the user.
    connect_args = {
        # Bound the handshake. Without this a connect to an unreachable host
        # waits on the OS default, which is minutes.
        "connect_timeout": 10,
        # The one that actually breaks a stalled read. A dead peer that never
        # sends FIN leaves recv() waiting for ever; keepalives notice at roughly
        # idle + interval x count, so about 80s, and fail the socket instead.
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
        # Server-side backstops, per session. statement_timeout is deliberately
        # generous: nothing here should approach it, and the expensive routes
        # are expensive in Python (/offices/similar scores in SequenceMatcher),
        # not in the query. Raise it if a Master export ever trips it.
        "options": "-c statement_timeout=120000 -c idle_in_transaction_session_timeout=60000",
    }
    engine_kwargs = {
        # Check the connection is alive before handing it out. Without this the
        # pool serves a socket that died while idle, and the query blocks on a
        # peer that will never answer, which turns a blip into an outage.
        "pool_pre_ping": True,
        # Retire connections well before any pooler or firewall drops them
        # silently.
        "pool_recycle": 1800,
        # Each pool number is an env setting with a safe default. Up to 15
        # connections per process (5 kept, 10 more under load): 15 per process
        # must fit under the pooler's client limit and the database's
        # max_connections; a second API instance doubles it, so check both
        # before raising these.
        #
        # The wait is 10 s, down from SQLAlchemy's 30. Under load at 0.5 CPU a
        # 30 s wait lets every checkout wait the full 30 s, and the server never
        # recovers. The stall itself is closed in app/main.py (a cap on
        # requests in flight, and a thread pool at least that large, so a
        # request holding a connection can always get a thread back); with
        # that in place a real wait is a queue of at most the cap behind 15
        # connections -- a few seconds at worst -- so 10 s only ends a wait
        # that something else has already broken, and app/main.py answers it
        # as a 503 with Retry-After rather than a 500.
        "pool_size": _env_int("DB_POOL_SIZE", 5, floor=1),
        "max_overflow": _env_int("DB_MAX_OVERFLOW", 10, floor=0),
        "pool_timeout": _env_int("DB_POOL_TIMEOUT", 10, floor=1),
    }

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    # No traceback or SQLAlchemy log can carry a row's bound parameters --
    # notes, ticket bodies, anything else this application stores as free
    # text. Without this, an unhandled database error logs the statement
    # *and its parameters* through uvicorn.error, which would put patient-
    # shaped text into the server log from a code path no route controls.
    hide_parameters=True,
    query_cache_size=QUERY_CACHE_SIZE,
    **engine_kwargs,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# The two imports below run for their effect, in this order (each registers a listener); `isort: split`
# keeps the import sorter from merging or reordering them.

# Imported for its effect: registers the after-flush screen that leaves a
# `text_flags` row for instruction-like text in a clinic free-text field (app/text_flag_screen.py). It never
# refuses a save and never changes the text. It imports the models only inside the listener, so no cycle.
from . import text_flag_screen  # noqa: E402, F401

# isort: split

# Imported for its effect: registers the patient-information flush guard on
# every SQLAlchemy Session in this process (see app/phi_guard.py). Imported
# last and from here, not from app/phi_guard.py importing this module, so
# there is no import cycle -- phi_guard is pure and never touches the engine
# or a session directly.
from . import phi_guard  # noqa: E402, F401
