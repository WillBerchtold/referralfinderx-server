import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from collections import OrderedDict, defaultdict, deque
from datetime import datetime, timezone

import anyio.to_thread

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import alerts, client_ip, markup_guard, phi_guard
from . import map_places, scheduled_closures
from . import auth as auth_module
from . import auth_provider, mailer, turnstile
from .app_env import is_production
from .app_name import APP_NAME
from .auth import MFA_ENFORCED, get_current_user, require_verified_user
from .db import Base, engine, get_db
from .models import User
from . import migrations
from .routers import (
    catalog, change_requests, directory, history, logs, notes,
    notifications, offices, phi_review, saved_filters, snapshots,
    specialties, teams, tickets, users, vocabulary as vocabulary_router,
)
from .routers import forgot_password as forgot_password_router
from .routers import password_changed as password_changed_router
from .routers import sign_out as sign_out_router
from .routers import sign_in_link as sign_in_link_router
from . import user_sessions
from .routers.users import AUTH_EMAIL_DOMAIN, _email_in_use
from . import training as training_router
from .schemas import (
    MAX_UI_PREFS_CHARS,
    MeOrgOut, MeOut, MeTeamOut, MeUpdate, SignInAddressIn, SignInAddressOut,
)

logger = logging.getLogger(__name__)

# Choose the mail backend now, so a bad MAIL_BACKEND or a missing setting stops the start instead of the first mail.
try:
    mailer.configure(os.environ)
except mailer.MailConfigError as exc:
    raise RuntimeError(f"Refusing to start: {exc}") from None


def refuse_test_only_settings(environ) -> None:
    """Two settings exist for tests and local runs only. On a production server
    (`APP_ENV`, app/app_env.py) either one stops the start: every rate limit
    off, or a published Turnstile test secret (which Cloudflare passes for a
    public dummy token, so the bot check on the reset route would pass)."""
    if not is_production(environ):
        return
    if environ.get("RATE_LIMIT_DISABLED") == "1":
        raise RuntimeError("Refusing to start: RATE_LIMIT_DISABLED=1 is for the test suite, never a server.")
    if (environ.get("TURNSTILE_SECRET_KEY") or "").strip() in turnstile.TEST_SECRETS:
        raise RuntimeError("Refusing to start: TURNSTILE_SECRET_KEY is a published test secret.")


refuse_test_only_settings(os.environ)


def _configure_app_logging() -> None:
    """Send the `app.*` loggers' INFO lines (the self-service reset outcome,
    the sweep's counts) to a log. With no handler attached they would fall
    through to the root logger's WARNING default, and a plain uvicorn start
    command adds no
    logging config. The `app` logger passes INFO and up
    to stderr, the same stream uvicorn's own lines go to, in uvicorn's shape.
    It still propagates (test capture keeps working); one handler, however
    often this module is imported. None of those lines carries a token, a
    password or PHI (each logs an address, a count or an outcome)."""
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    if not any(getattr(h, "_rfx_app_handler", False) for h in app_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        handler._rfx_app_handler = True
        app_logger.addHandler(handler)


_configure_app_logging()

# Refuse to serve unless the database schema is exactly at the revision this
# code expects (app/migrations). The API never builds or changes the schema
# itself, on any database: `python -m app.admin db upgrade` does, before the
# API starts (docs/first-run.md). One log line names what is wrong; the
# process then exits and a host that keeps the previous instance keeps it.
try:
    migrations.check_at_head(engine)
except migrations.SchemaNotAtHead as exc:
    logging.getLogger("app.startup").error("%s", exc)
    raise

# Interactive docs are off unless explicitly switched on. In production they
# would serve nothing but a complete, machine-readable map of every endpoint, parameter
# and schema to anyone who asked -- the reconnaissance step of an attack,
# pre-packaged. Defaulting to off rather than keying off an "is production" flag
# means a missing environment variable fails closed.
API_DOCS_ENABLED = os.environ.get("ENABLE_API_DOCS") == "1" or os.environ.get("AUTH_DEV_MODE") == "1"


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Background loops that run inside this process, each cancelled on shutdown."""
    # The hourly pass that closes each office on its approved day
    # (app/scheduled_closures.py). On unless SCHEDULED_CLOSURES=0, read at start-up; the test suite sets it to 0
    # (tests/conftest.py) and a test that wants the loop asks for it. Cancelled on shutdown.
    closures = None
    if scheduled_closures.enabled():
        closures = asyncio.create_task(scheduled_closures.run_forever())
        logger.info("Scheduled closures started (hourly)")
    # The pass that places offices on the map from their street addresses (app/map_places.py), for the clinics
    # whose Master turned the map on. Off for the whole server when ADDRESS_LOOKUPS=0 (the test suite sets it).
    places = None
    if map_places.allowed():
        places = asyncio.create_task(map_places.run_forever())
        logger.info("Address lookups started")
    try:
        yield
    finally:
        for task in (closures, places):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


app = FastAPI(
    title=f"{APP_NAME} API",
    lifespan=_lifespan,
    docs_url="/docs" if API_DOCS_ENABLED else None,
    redoc_url="/redoc" if API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if API_DOCS_ENABLED else None,
    # A trailing-slash address (`/snapshots/`) must answer the same
    # 404 whoever asks, not a redirect that varies with the User-Agent.
    redirect_slashes=False,
)


@app.exception_handler(phi_guard.PhiRefused)
async def _phi_refused_handler(request: Request, exc: phi_guard.PhiRefused) -> JSONResponse:
    """A handled exception is never logged by Starlette, so a refusal this way
    never reaches a log line either -- the write path's whole point."""
    return phi_guard.refusal_response(request, exc)


@app.exception_handler(markup_guard.MarkupRefused)
async def _markup_refused_handler(request: Request, exc: markup_guard.MarkupRefused) -> JSONResponse:
    """Text shaped like web-page code in a typed field: 422 `markup_refused`, naming the field only, never the value.
    A handled exception, so it never reaches a log line either."""
    return markup_guard.refusal_response(exc)


@app.exception_handler(phi_guard.PhiPayloadTooDeep)
async def _phi_payload_too_deep_handler(
    request: Request, exc: phi_guard.PhiPayloadTooDeep
) -> JSONResponse:
    """A payload nested past `phi_guard.MAX_WALK_DEPTH` -- refused before the
    walk goes any further, naming only the top-level field it started from.
    A handled exception, so this never reaches a log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} is nested too deeply"})


@app.exception_handler(phi_guard.InvalidText)
async def _invalid_text_handler(request: Request, exc: phi_guard.InvalidText) -> JSONResponse:
    """A lone UTF-16 surrogate code point -- refused at the door rather than
    reaching the database driver, which cannot encode it. Naming only the
    top-level field, the same discipline the other
    two handlers above keep. A handled exception, so this never reaches a
    log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} contains text that cannot be saved"})


@app.exception_handler(phi_guard.TextTooLong)
async def _text_too_long_handler(request: Request, exc: phi_guard.TextTooLong) -> JSONResponse:
    """A value longer than `phi.MAX_INPUT_CODEPOINTS` -- refused before
    `phi.detect` is ever asked to scan it. Naming only the
    top-level field, the same discipline the other three handlers here
    keep -- never the value, never its length. A handled exception, so this
    never reaches a log line either."""
    return JSONResponse(status_code=400, content={"detail": f"{exc.field} is too long"})


# Every RequestValidationError's `loc` past the request-body field name is
# dynamic -- a dict key or a list index a *client* supplied (a change-request
# payload key doubling as an insurance plan name, a custom-column name) --
# never a fixed schema name past that point, so it is exactly as untrusted as
# a value would be. `["body", "custom", "<a patient-shaped custom-column
# name>"]` is the same echo `detail[].input` is stripped for, just carried in
# `loc` instead of `input`: the masking below is the same discipline extended
# to the other place a submitted string can ride along in a 422.
_MASKED_LOC_SEGMENT = "*"


def _mask_dynamic_loc(loc: list) -> list:
    if len(loc) <= 2:
        return loc
    return list(loc[:2]) + [_MASKED_LOC_SEGMENT] * (len(loc) - 2)


# A `field_validator` that raises `ValueError` feeds `msg` straight through --
# pydantic v2 composes it as "Value error, " + str(the exception). Stripping
# the "Value error, " prefix and capping the length is not enough: a
# validator's *own* interpolated text -- a submitted identifier, a rejected
# SSN-shaped string -- would ride straight through to the 422 body. There is
# no safe way
# to tell "this validator's dynamic text is a fixed app ceiling" from "this
# validator's dynamic text is the submitted value" by inspecting the string
# alone, so this stops trying to: every `msg` is checked against an explicit
# allow-list of this app's own known, fixed-vocabulary validator sentences
# (`_VALUE_ERROR_SENTENCES` below -- literal text for the ones with no
# dynamic part, and a narrow digits-only regex for the handful that report a
# fixed numeric ceiling, e.g. "at most 500 characters", which is app config,
# never client input). Anything that does not match one of those -- a
# validator this list has not seen, or one that echoes a submitted value such
# as "rejected SYNTHETIC SSN 000-00-0000" -- gets one fixed, generic sentence
# instead. A validator added later that composes its message from the bad
# value is masked by default.
_VALUE_ERROR_PREFIX = "Value error, "
_GENERIC_VALUE_ERROR_MSG = "That value is not valid."

# (pattern, sentence) pairs, tried in order. `sentence` of `None` means "the
# matched text itself is the sentence" -- safe there too, because those
# patterns only ever admit digits as their dynamic part (an app-owned
# ceiling, such as "at most 500 characters", never something a client
# typed). Sourced by reading (never editing) every `raise ValueError(` across
# the app -- schemas.py -- so a 422 from
# any of those routes keeps its real message; a route this list has not seen
# gets the generic sentence.
_VALUE_ERROR_LITERAL_SENTENCES = [
    # app/schemas.py
    "This change request is too large to submit",
    "That filter combination is too large to save",
    "Username must be lowercase letters, numbers, dots, underscores, or hyphens only",
    "That preference set is too large to save",
    "This field is required",
    "Enter a valid work email address",
    # The short-identifier bound (catalog names, towns, regions, saved
    # filter names). Fixed sentences, none of which carries submitted text.
    "A name cannot contain control characters",
    "A name cannot start with '/'",
    "A name cannot contain a backslash",
    "A name cannot contain '..'",
    "A name cannot contain '<' or '>'",
    # app/schemas.py
    "Enter a valid email address",
    "That address is reserved and cannot be used here",
    "specialties must be a list of names",
    "specialties holds more than 10 names",
    "specialties cannot hold a blank name",
    "specialties holds a name that is too long",
    # POST /vocabulary/library/add
    "Each name may be sent once.",
    # app/team_schemas.py
    "Give the team a name",
    # app/schemas.py InsurancePlanCreate
    "Pick one insurer from the list.",
    "Send hidden: true or false.",
]

# Fixed message shapes whose only dynamic part is a digit-only ceiling from
# this app's own config.
_VALUE_ERROR_DIGIT_SHAPES = [
    r"channels: at most \d+ items",
    r"packet: at most \d+ items",
    r"packet item label: at most \d+ characters",
]

_VALUE_ERROR_SENTENCES: list[tuple[re.Pattern, str | None]] = [
    (re.compile(r"^" + re.escape(sentence) + r"$"), sentence)
    for sentence in _VALUE_ERROR_LITERAL_SENTENCES
] + [
    (re.compile(r"^" + shape + r"$"), None) for shape in _VALUE_ERROR_DIGIT_SHAPES
]


def _rebuild_value_error_msg(msg: object) -> str:
    text = str(msg)
    if text.startswith(_VALUE_ERROR_PREFIX):
        text = text[len(_VALUE_ERROR_PREFIX):]
    for pattern, sentence in _VALUE_ERROR_SENTENCES:
        if pattern.match(text):
            # A literal entry's sentence is the pattern itself; a digit-shape
            # entry has no submitted content in it either (only digits from
            # this app's own ceilings matched the pattern), so the matched
            # text itself is exactly as safe to return.
            return sentence if sentence is not None else text
    return _GENERIC_VALUE_ERROR_MSG


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's default handler echoes the submitted value back in
    `detail[].input` -- a validation echo of exactly the free text the
    patient-information check keeps off the wire (an over-length note, say,
    would otherwise return the patient-shaped text it failed on). Stripped
    for every 422, not only the guarded fields, since the web app never reads
    `input` anyway.

    `loc` is masked past the request-body field name for the same reason (see
    `_mask_dynamic_loc`), and a `value_error`'s `msg` is rebuilt rather than
    passed through verbatim (see `_rebuild_value_error_msg`)."""
    cleaned = []
    for err in exc.errors():
        err = dict(err)
        err.pop("input", None)
        if "loc" in err:
            err["loc"] = _mask_dynamic_loc(list(err["loc"]))
        if err.get("type") == "value_error" and "msg" in err:
            err["msg"] = _rebuild_value_error_msg(err["msg"])
        cleaned.append(err)
    return JSONResponse(status_code=422, content=jsonable_encoder({"detail": cleaned}))

# Known web app origins only: FRONTEND_URL, plus every origin in CORS_ORIGINS
# (comma-separated, for example the app and the public website). Everyone else
# is refused. Never list a host name nobody owns: anyone could register it and
# then call the API from a browser. The local dev server's origin is listed
# only off a production server (`app/app_env.py`), so production never admits
# a page served from someone's own machine. With nothing set, the list is the
# local dev origin alone. Read at import, like FRONTEND_URL.
_LOCAL_DEV_ORIGIN = "http://localhost:5173"


def _configured_origins() -> list[str]:
    """CORS_ORIGINS, split on commas. Each entry must be a bare http(s) origin
    (scheme and host, optional port, no path); a wildcard or anything else
    stops the API from starting, since credentials are allowed."""
    origins = []
    for raw in os.environ.get("CORS_ORIGINS", "").split(","):
        origin = raw.strip().rstrip("/")
        if not origin:
            continue
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?", origin):
            raise RuntimeError(
                "CORS_ORIGINS holds an entry that is not a bare http(s) origin "
                "(scheme://host[:port], no wildcard, no path).")
        origins.append(origin)
    return origins


def _allowed_origins() -> list[str]:
    candidates = [os.environ.get("FRONTEND_URL", "").rstrip("/"), *_configured_origins()]
    if not is_production():
        candidates.append(_LOCAL_DEV_ORIGIN)
    return list(dict.fromkeys(origin for origin in candidates if origin))


ALLOWED_ORIGINS = _allowed_origins()

# NOTE: CORS is registered at the *bottom* of this module, deliberately. See the
# comment there -- middleware order is load-bearing and registering it here
# would silently break every throttled response.

# In-memory, per-process request throttle -- adequate for a single API
# instance; a distributed limiter (Redis, etc.) would be the right call at a
# scale where that stops being true. Keyed by the client's address
# (app/client_ip.py: the connection's peer, or the hop your own proxies
# recorded) so one account or one script can't hammer the API unbounded even
# with a valid session.
_RATE_LIMIT_WINDOW_S = 60
_RATE_LIMIT_MAX_REQUESTS = 120

# A handful of routes cost far more than an average request, so the global
# budget is the wrong ceiling for them: 120 calls a minute is unremarkable for
# /offices, and a denial-of-service for a route that can occupy a CPU for half a
# minute. These get a second, much smaller bucket of their own, checked in
# addition to the global one. Same window, so the sweep below stays correct.
#
# /offices/similar is the measured worst case -- see the note in
# routers/offices.py, which clocks a 50KB probe at about 36 seconds. /logs/export
# streams up to 50,000 rows and defaults to all of history.
_EXPENSIVE_ROUTES = {
    "/offices/similar": 10,
    "/logs/export": 5,
    # Not expensive -- abuse-sensitive. The one pre-auth route that answers a
    # question about accounts (see sign_in_address below); a small bucket
    # bounds how fast anyone can ask it.
    "/sign-in-address": 15,
    # Self-service password reset (routers/forgot_password.py): public,
    # mail-sending, and a question about accounts. The smallest bucket of
    # all; the route adds a per-account cooldown and a daily cap of its own.
    "/auth/forgot-password": 5,
}

# Templated keys of _EXPENSIVE_ROUTES, matched by shape (one path segment
# per placeholder, no slash inside it).
_TEMPLATED_LIMITS = tuple(
    (re.compile("^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(key)) + "$"), key)
    for key in _EXPENSIVE_ROUTES if "{" in key
)


def _limit_path(path: str) -> str:
    """The key a path is limited under: itself, or the template of an
    expensive route it matches."""
    if path in _EXPENSIVE_ROUTES:
        return path
    for pattern, key in _TEMPLATED_LIMITS:
        if pattern.match(path):
            return key
    return path

# --- Who a request is counted against ----------------------------------------
#
# A clinic's staff share one office address. Counted by address alone, a
# hundred signed-in people would share one person's 120 a minute. Several kinds
# of key live in the one `_request_log` table, each with its own number (one key
# can hold only one number, which is why they are separate keys):
#
#   addr:<address>  at 120 -- no bearer
#   bad:<address>   at 120 -- a bearer that failed the check (kept apart from
#                   addr:, which the public sign-in lookup also spends, so
#                   laptops waking with expired tokens do not use up the
#                   lookup's allowance)
#   user:<sub>      at 120 -- a verified bearer; does NOT spend addr:
#   ceil:<address>  at the ceiling below -- a bearer the limiter has not seen
#                   verified is charged BEFORE it is looked at; a bearer it has
#                   (the cache below) is charged only once its own user:
#                   budget admits it, so a runaway tab's refusals are its own
#                   and cannot spend the whole office's ceiling
#
# The public routes below never look at a bearer at all: one shared
# per-address bucket, today's numbers, whoever is signed in. They answer
# questions about accounts and send mail on our behalf, so a per-person copy of
# their budget would multiply exactly what the small buckets exist to bound.
_PUBLIC_ROUTES = frozenset({
    "/sign-in-address",
    "/auth/forgot-password"})

# The outer ceiling per address. It is both the office-wide cap on signed-in
# traffic and the attempt key that bounds token checking: a flood of bad
# bearers buys at most this many checks a minute. 5,500 is set from a load
# test: 100 staff at the app's real request rate peaked at ~1,800 a minute, so
# 3x that, rounded. Pick a new number when the real peak comes within a third
# of it.
def _env_limit(name: str, default: int) -> int:
    """A limit from the environment: at least 1, and the default when the
    variable is unset, empty or not a whole number -- a typo in the dashboard
    must not stop the API from starting, nor turn a cap off."""
    try:
        return max(1, int(os.environ.get(name, "").strip()))
    except ValueError:
        return default


_RATE_LIMIT_ADDRESS_CEILING = _env_limit("RATE_LIMIT_ADDRESS_CEILING", 5500)

# The heavy routes (the three _EXPENSIVE_ROUTES that are not public): a verified person
# keeps today's allowance from _EXPENSIVE_ROUTES AND the office as a whole is
# capped, so a hundred staff cannot multiply a CPU-bound route by a hundred.
# Set from a load test: similar stays 30 (90 a minute held the burst), and the
# export drops to 2 -- even 5 a minute from one Master overloaded the server
# at 1 CPU, while at 2 no export timed out. Each is settable without a deploy
# of new code.
_HEAVY_ROUTE_OFFICE_CAPS = {
    "/offices/similar": _env_limit("RATE_LIMIT_OFFICE_CAP_SIMILAR", 30),
    "/logs/export": _env_limit("RATE_LIMIT_OFFICE_CAP_LOGS_EXPORT", 2),
}

# Tokens the limiter has already verified, so it can tell a
# known caller from a stranger without checking the signature again: SHA-256
# of the token -> (sub, exp). Kept until the token's own expiry and never
# longer, bounded in size (oldest out first), and only ever written after a
# successful check -- never keyed on an unverified claim. It decides whose
# budget a request spends and nothing else: the route still verifies the
# token itself, so a cached entry can never let a request in that the
# verifier would refuse. ~10,000 entries is a few MB.
_TOKEN_CACHE_SIZE = _env_limit("RATE_LIMIT_TOKEN_CACHE_SIZE", 10_000)
_verified_tokens: "OrderedDict[bytes, tuple[str, float]]" = OrderedDict()
_wall_clock = time.time  # the clock `exp` is measured on; tests move it

# Opt-out for the test suite only: one process/one TestClient means every
# test would otherwise share a single request budget. Never set outside tests.
_RATE_LIMIT_ENABLED = os.environ.get("RATE_LIMIT_DISABLED") != "1"

# How many proxies of our own sit in front of this app (TRUSTED_PROXY_HOPS) and
# when CF-Connecting-IP is believed: app/client_ip.py.

# Ceiling on distinct clients tracked at once. Reached only under a spoofing
# attempt or a genuine traffic spike; either way the dict must not grow without
# bound in a 512MB instance. A bearer-carrying request makes two keys (ceil: and
# bad: or user:), so a spray of bad bearers fills it at about 10,000 addresses
# rather than 20,000.
_MAX_TRACKED_CLIENTS = 20_000
_SWEEP_INTERVAL_S = 30.0

# An IPv6 address is keyed by its /64 (client_ip.limit_key), and one source can hold a
# whole /48 -- 65,536 /64s -- so on its own it could keep every slot above full and have every new client refused.
# The keys whose address falls in one IPv6 /48 may hold at most this share of the table; past it, only that
# prefix's new keys are refused. IPv4 and non-address keys (user:, office:) are not grouped.
_V6_GROUP_PREFIX = 48
_MAX_KEYS_PER_V6_GROUP = _MAX_TRACKED_CLIENTS // 20

_request_log: dict[str, deque] = {}
_v6_group_keys: dict[str, int] = {}  # {IPv6 /48: keys of _request_log inside it}
_last_sweep = 0.0


def _v6_group(key: str) -> str | None:
    """The IPv6 /48 a limiter key's address falls in, or None (IPv4, a subject, an office, unparsable)."""
    kind, _, rest = key.partition(":")
    if not rest or kind not in ("addr", "ceil", "bad"):
        return None
    try:
        net = ipaddress.ip_network(rest.split("\x00", 1)[0], strict=False)
    except ValueError:
        return None
    if net.version != 6:
        return None
    return str(net.supernet(new_prefix=_V6_GROUP_PREFIX)) if net.prefixlen > _V6_GROUP_PREFIX else str(net)


def _client_key(request) -> str:
    """The client's address, as app/client_ip.py reads it.

    Never text the caller wrote: with no proxies configured it is the
    connection's peer address, and behind them the hop our own outermost proxy
    recorded, counted from the right of X-Forwarded-For. A caller-written
    value would buy a fresh rate-limit bucket per request and a `_request_log`
    entry per made-up value. CF-Connecting-IP replaces the hop only when the
    hop is inside TRUSTED_PROXY_RANGES.
    """
    return client_ip.client_address(request) or "unknown"


def _sweep(now: float) -> None:
    """Drop buckets with nothing left inside the window.

    Without this, entries pruned of expired timestamps would stay once empty,
    so the number of keys would be bounded only by the number of distinct
    client addresses ever seen -- which, with a spoofable key, is unbounded.
    """
    stale = [key for key, log in _request_log.items()
             if not log or now - log[-1] > _RATE_LIMIT_WINDOW_S]
    for key in stale:
        del _request_log[key]
    _v6_group_keys.clear()  # recounted from what is left, so the per-prefix share never drifts
    for key in _request_log:
        group = _v6_group(key)
        if group is not None:
            _v6_group_keys[group] = _v6_group_keys.get(group, 0) + 1


# Innermost of the app's own middleware stack -- registered first, so it sits
# closest to the routes. The nesting order, outermost first: the preflight
# headers, CORS, GZip, security_headers, reject_null_bytes, the in-flight cap,
# rate_limit, body_size_limit, db_error_guard, then the routes.
@app.middleware("http")
async def db_error_guard(request: Request, call_next):
    """An uncaught `DBAPIError` -- typically a bug letting a wrongly-shaped
    value reach SQL, or a genuine constraint violation nobody anticipated --
    can carry the offending row's text verbatim: psycopg2 inlines parameters
    client-side, so a parse or type error quotes the statement in
    "LINE 1: ...", and a NOT NULL or CHECK violation's "DETAIL: Failing row
    contains (...)" does too. `hide_parameters=True`
    (db.py) hides only SQLAlchemy's own bound-parameter suffix, never the
    driver's own message -- `str(exc)`/`repr(exc)` still carry it, which is
    exactly why neither is logged below.

    A `@app.exception_handler` would not help here: Starlette re-raises an
    exception with no registered handler so `uvicorn.error` can log its
    traceback, which is the leak this closes. A middleware step, wrapping
    `call_next`, catches it before that re-raise ever happens. Registered
    early (see the file's own note on CORS/middleware ordering below) so the
    security-header and CORS middlewares still see this as an ordinary
    response and decorate it the same as any other.

    Every route that catches its own expected `IntegrityError` (users.py,
    this module's own `/me`) does so locally, before it would ever reach
    here -- this only ever fires for the ones nobody anticipated.
    """
    try:
        return await call_next(request)
    except PoolTimeoutError:
        # No database connection came free within the pool's wait (app/db.py,
        # 10 s). Not a DBAPIError, so it would otherwise escape as a 500 after
        # the whole wait. It is the server being busy, not a bug: a 503 the
        # client may retry.
        logger.warning("No database connection came free in time; answered 503")
        return JSONResponse(
            {"detail": "The server is busy. Try again in a moment."},
            status_code=503,
            headers={"Retry-After": "1"},
        )
    except DBAPIError as exc:
        # A *connection-level* failure is not this application's bug and not a
        # permanent one. A connection pooler can close idle client sockets and
        # reopen them a second later; a request holding one of those
        # connections at that instant would answer a flat 500 "Something went
        # wrong" -- a dead end for a caller whose very next attempt would
        # work. `pool_pre_ping` (db.py) cannot
        # cover it: it proves the socket alive at checkout, not for the
        # statement that follows.
        #
        # SQLAlchemy already tells the two cases apart -- it sets
        # `connection_invalidated` when its own dialect recognized the error
        # as a disconnect and threw the connection out of the pool -- so this
        # answers 503 with `Retry-After: 1` there, and keeps 500 for every
        # other database error, which really is a bug or an unanticipated
        # constraint. In both cases the driver's message never reaches the log
        # (see above), only the class and pgcode. A scanner can rely on that
        # split: a 500 is a defect, a 503 a declared transient.
        if getattr(exc.orig, "pgcode", None) == "23505":
            # A unique key refused a second copy of a row (two POST
            # /specialties of one name at once meet uq_specialties_org_name). A
            # route's own check cannot always answer first when two requests
            # race. Nothing was written: a 409,
            # never a 500. A route that maps its own keys (snapshots'
            # RESTORE_KEYS) answers before this.
            logger.warning("Unique key refused a duplicate (pgcode=23505); answered 409")
            return JSONResponse({"detail": "That already exists."}, status_code=409)
        if getattr(exc.orig, "pgcode", None) == "23514":
            # A check constraint refused the caller's value (for example
            # ck_offices_website_url on PATCH /offices/{id}). The row is
            # unchanged and the request, not
            # the server, is at fault, so it is a 422, never a 500. The routes
            # check the known shapes first (phi_guard.office_shape_problem);
            # this is the backstop for any check they do not know of.
            logger.warning("Check constraint refused a value (pgcode=23514); answered 422")
            return JSONResponse({"detail": "That value is not allowed here."}, status_code=422)
        if getattr(exc.orig, "pgcode", None) in ("23503", "23001"):
            # A foreign key refused the change because a row it points at, or
            # a row pointing at it, changed underneath it (for example DELETE
            # /specialties/{name}?replacement=..., PATCH /specialties/rename
            # and POST /offices racing in one clinic). The org-scoped keys
            # refuse a cross-clinic link
            # the same way (test_link_tables_tenancy). The transaction rolled back,
            # so nothing was written: a 409 the caller can retry, never a 500.
            logger.warning("Foreign key refused a change (pgcode=%s); answered 409", exc.orig.pgcode)
            return JSONResponse(
                {"detail": "That changed while you were working. Refresh and try again."}, status_code=409)
        if getattr(exc.orig, "pgcode", None) == "22003":
            # A number past the column's range
            # (GET /offices?offset=2**63 -> 'bigint out of range'). The request is at fault and nothing was read
            # or written: a 422, never a 500. The list routes also bound offset (le=1_000_000); this is the
            # backstop for any number they do not.
            logger.warning("A number was out of range (pgcode=22003); answered 422")
            return JSONResponse({"detail": "That number is out of range."}, status_code=422)
        disconnected = bool(getattr(exc, "connection_invalidated", False))
        logger.error(
            "Database error: %s (pgcode=%s, disconnect=%s)",
            type(exc.orig).__name__, getattr(exc.orig, "pgcode", None), disconnected,
        )
        if disconnected:
            return JSONResponse(
                {"detail": "The database connection dropped. Try again."},
                status_code=503,
                headers={"Retry-After": "1"},
            )
        return JSONResponse({"detail": "Something went wrong. Try again."}, status_code=500)


# Ceiling on a single request body. Nothing else in the stack imposes one:
# uvicorn does not cap bodies by default and there is no proxy config in this
# repo, so without it a multi-megabyte JSON document would be accepted, parsed
# into memory and persisted -- on an instance with 512MB to its name.
#
# 1MB is roughly two orders of magnitude above the largest legitimate request
# (a 50-office bulk edit), so this is a backstop rather than a working limit.
# The per-field ceilings in schemas.py are what shape real input.
_MAX_BODY_BYTES = 1_000_000


@app.middleware("http")
async def body_size_limit(request, call_next):
    """Refuse oversized bodies before they are read, by their declared
    Content-Length.

    A chunked request declares no length, so this middleware cannot see it --
    but it is capped all the same: `reject_null_bytes` (below) reads the body
    in chunks and answers 413 past the same _MAX_BODY_BYTES.
    tests/test_mail_log_boot_guard_and_body_cap.py pins both the cap and these words.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > _MAX_BODY_BYTES:
                return JSONResponse({"detail": "Request body is too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)
    return await call_next(request)


class _AccessLogNoQueryFilter(logging.Filter):
    """Drops the query string from a `uvicorn.access` log line, keeping the
    method, path, protocol and status. The shared-notes search box sends the
    search term as a query parameter (`GET /offices?search_field=notes&
    name=...`, `SEARCHABLE` in routers/offices.py), and uvicorn's default
    access log would otherwise write it into the server's log line for every
    such request.

    A record from `uvicorn.access` carries a 5-tuple in `record.args`:
    `(client_addr, method, full_path, http_version, status_code)` -- see
    `uvicorn.logging.AccessFormatter.formatMessage` and the `%s - "%s %s
    HTTP/%s" %d` call sites in `uvicorn.protocols.http.{h11,httptools}_impl`.
    `full_path` is the one that can carry a query string
    (`get_path_with_query_string`); everything else here is already safe.
    Mutating `record.args` in place, rather than the rendered message, means
    this works whatever formatter (or none, as in a test) ends up attached to
    the logger.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path = args[2]
            if isinstance(path, str) and "?" in path:
                record.args = (args[0], args[1], path.split("?", 1)[0], args[3], args[4])
        return True


# Registered at import time -- always before the first request, whether this
# module is imported by uvicorn's own startup, by a test's TestClient, or by
# tools/route_audit.py -- and never cleared by uvicorn's own logging setup: Python's
# `logging.config.dictConfig` only replaces a named logger's *filters* when its
# own config for that logger supplies a "filters" list, which uvicorn's default
# LOGGING_CONFIG does not for "uvicorn.access". `addFilter` is idempotent
# enough for this module's purposes -- a second import within the same process
# is a no-op import, not a second call to this line.
logging.getLogger("uvicorn.access").addFilter(_AccessLogNoQueryFilter())


def _over_limit(key: str, limit: int, now: float) -> bool:
    """Whether `key` has already used its allowance in the current window.

    Records the request when it does not. Returns True to mean "refuse this",
    including the saturation case where no new key can be admitted at all.
    """
    log = _request_log.get(key)
    if log is None:
        # Still over the ceiling after a sweep means every tracked client is
        # active. Refuse the new key rather than admit it: growing the table is
        # the failure this limiter exists to prevent, and a 429 is the honest
        # answer to "the server is saturated".
        if len(_request_log) >= _MAX_TRACKED_CLIENTS:
            return True
        if not _request_log:
            _v6_group_keys.clear()
        group = _v6_group(key)
        if group is not None:
            if _v6_group_keys.get(group, 0) >= _MAX_KEYS_PER_V6_GROUP:
                return True  # code audit F9: this /48 has its share; the table stays open for everyone else
            _v6_group_keys[group] = _v6_group_keys.get(group, 0) + 1
        log = _request_log[key] = deque()

    while log and now - log[0] > _RATE_LIMIT_WINDOW_S:
        log.popleft()
    if len(log) >= limit:
        return True
    log.append(now)
    return False


# --- Probing signals ---------------------------------------------------------
#
# Two things this layer can see that no route can, and that are worth a Master
# account's attention:
#
# 1. The limiter refusing a *new* client because its table is full. That is the
#    saturation path in `_over_limit`, and it means either a genuine traffic
#    spike or somebody spraying addresses to exhaust a 512MB instance's memory.
# 2. One client key accruing refused requests. A person with an expired token
#    gets one or two before the client refreshes; twenty in five minutes is
#    somebody trying tokens.
#
# What this is NOT, and the distinction matters: these are not failed password
# attempts. Passwords live at Supabase and a wrong one never reaches this
# process at all -- see the module docstring in app/alerts.py. These are
# requests arriving with a missing, invalid, expired or revoked token.
#
# The counters are in-process and approximate, exactly like the rate limiter
# above and for the same reason: one API instance. They are also gated on the
# same `_RATE_LIMIT_ENABLED` switch, because that flag means "this process is
# not doing per-client accounting" -- one test process sharing one table would
# make both features meaningless and this one would write real notifications
# while doing it.

# How far back a burst is counted. Long enough that a slow probe still adds up,
# short enough that yesterday's expired session does not.
_PROBE_WINDOW_S = 300

# Refused requests from one client key inside that window before Master is told.
# Sized against the noisiest legitimate case: a browser left open on a revoked
# session polls /notifications once a minute and re-fails a handful of calls per
# poll, which stays well under this. A probe clears it in seconds.
_PROBE_AUTH_FAILURE_THRESHOLD = 20

# Silence for one alert key after it fires. A sustained probe would otherwise
# cross the threshold on every single request and fill Master's inbox with the
# same sentence -- an alert channel nobody can read is an alert channel nobody
# reads. An hour keeps a day-long probe to 24 messages while still saying
# clearly that it is still going.
_PROBE_ALERT_COOLDOWN_S = 3600

# Same ceiling reasoning as _MAX_TRACKED_CLIENTS: these dicts are keyed by a
# value a client can influence, so they must not grow without bound.
_MAX_TRACKED_PROBE_CLIENTS = 5_000

# Ceiling on how much of a client key is repeated back in an alert. The key
# goes into a logged payload, so it is bounded whatever it holds.
_MAX_ALERT_CLIENT_CHARS = 64

# The two event names these alerts carry. Prefixed `probe.` so they are visibly
# not ADMIN_EVENT_TYPES: nothing here is an action somebody took, so none of it
# belongs in the audit trail, which records actors.
_PROBE_AUTH_FAILURES = "probe.auth_failures"
_PROBE_LIMITER_SATURATED = "probe.limiter_saturated"

_auth_failures: dict[str, deque] = {}
_probe_alerted_at: dict[str, float] = {}


def _would_saturate(key: str) -> bool:
    """Whether admitting `key` is the case `_over_limit` refuses outright.

    Read before the call, because `_over_limit` answers True for an ordinary
    over-budget client and for a saturated table alike, and only the second one
    is worth telling anybody about.
    """
    return key not in _request_log and len(_request_log) >= _MAX_TRACKED_CLIENTS


def _counts_as_auth_failure(request, response) -> bool:
    """Whether this refusal is the kind a probe produces.

    401 and 403 both count -- a bad token is a 401, an account that does not
    exist for a valid token is a 403, and a probe produces whichever the server
    happens to answer.

    The one 403 excluded is `mfa_required`, which app/auth.py marks on the
    request. That refusal means a signed-in person has not finished signing in,
    which is the ordinary state of every account on the day enforcement is
    switched on. Counting it would alert Master about the rollout.
    """
    if response.status_code not in (401, 403):
        return False
    # A session a newer sign-in ended (401 `signed_in_elsewhere`) is a person, not a probe.
    if getattr(request.state, "signed_in_elsewhere", False):
        return False
    return not getattr(request.state, "mfa_challenge", False)


def _sweep_auth_failures(now: float) -> None:
    """Drop client keys with nothing left inside the probe window."""
    stale = [key for key, log in _auth_failures.items()
             if not log or now - log[-1] > _PROBE_WINDOW_S]
    for key in stale:
        del _auth_failures[key]


def _record_auth_failure(key: str, now: float) -> bool:
    """Count one refusal against `key`. True when it has crossed the threshold.

    Returns False rather than raising when the table is full: the point of this
    counter is to notice a probe, and failing a legitimate request because we
    could not find room to count somebody else's would be a worse outcome than
    missing the alert.
    """
    log = _auth_failures.get(key)
    if log is None:
        if len(_auth_failures) >= _MAX_TRACKED_PROBE_CLIENTS:
            _sweep_auth_failures(now)
        if len(_auth_failures) >= _MAX_TRACKED_PROBE_CLIENTS:
            return False
        log = _auth_failures[key] = deque()

    while log and now - log[0] > _PROBE_WINDOW_S:
        log.popleft()
    log.append(now)
    return len(log) >= _PROBE_AUTH_FAILURE_THRESHOLD


def _probe_throttled(alert_key: str, now: float) -> bool:
    """Whether `alert_key` already alerted inside the cooldown.

    Records the alert when it did not, so this both answers the question and
    starts the next cooldown -- the two cannot drift apart that way.
    """
    expired = [k for k, at in _probe_alerted_at.items()
               if now - at >= _PROBE_ALERT_COOLDOWN_S]
    for key in expired:
        del _probe_alerted_at[key]

    if alert_key in _probe_alerted_at:
        return True
    if len(_probe_alerted_at) >= _MAX_TRACKED_PROBE_CLIENTS:
        # Full of live cooldowns. Staying quiet is the safe direction: the
        # alternative is evicting somebody else's cooldown and re-alerting.
        return True
    _probe_alerted_at[alert_key] = now
    return False


def _probe_alert_details(address: str) -> dict:
    """The details of one auth-failure probe alert. An IPv6 source is counted by its /64: its network
    address stands for it here."""
    return {"client": address[:_MAX_ALERT_CLIENT_CHARS], "window_minutes": max(1, _PROBE_WINDOW_S // 60),
            "threshold": _PROBE_AUTH_FAILURE_THRESHOLD}


async def _send_probe_alert(event_type: str, summary: str, details: dict) -> None:
    """Write one probe alert without ever affecting the request that found it.

    Two layers of protection, both deliberate.
    `alert_owners_out_of_band` swallows and logs its own failures, and this
    swallows anything that escapes it anyway. The counters here fire on refused
    requests, which is precisely when the system is already under stress; an
    alert that turns a clean 401 into a 500 would make the incident worse and
    hide the refusal that mattered.

    Run in a thread because it is a synchronous database write and this is the
    event loop. Throttled to at most one per alert key per cooldown, so the cost
    is a handful of writes an hour at worst.
    """
    try:
        await run_in_threadpool(
            alerts.alert_owners_out_of_band, event_type, summary, details)
    except Exception:
        logger.exception("Could not send the %s alert", event_type)


async def _report_saturation(now: float) -> None:
    """Tell Master the limiter is refusing new clients, at most once a cooldown.

    One alert key for the whole table rather than one per refused client: the
    table being full is a single fact about this process, and keying it by the
    client that happened to arrive next would send one alert per new address --
    which, when the cause is address spraying, is the flood the throttle exists
    to prevent.
    """
    if _probe_throttled(_PROBE_LIMITER_SATURATED, now):
        return
    await _send_probe_alert(
        _PROBE_LIMITER_SATURATED,
        f"The request limiter is tracking its maximum of {_MAX_TRACKED_CLIENTS:,} "
        "clients and is refusing new ones. Either traffic is unusually high or "
        "somebody is sending many different addresses.",
        {"tracked_clients": _MAX_TRACKED_CLIENTS},
    )


def _bearer_token(request) -> str | None:
    """The bearer token a request carries, read the way app/auth.py reads it.
    None when there is no `Authorization: Bearer ...` header."""
    authorization = request.headers.get("authorization")
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1]


def _token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


def _cached_subject(token: str) -> str | None:
    """The subject of a token this limiter verified earlier and that has not
    yet expired; None for a stranger."""
    digest = _token_digest(token)
    entry = _verified_tokens.get(digest)
    if entry is None:
        return None
    subject, expires_at = entry
    if expires_at <= _wall_clock():
        del _verified_tokens[digest]
        return None
    return subject


def _remember_token(token: str, claims: dict) -> None:
    """Cache a token that just passed the check, until its own `exp`."""
    expires_at = claims.get("exp")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return
    now = _wall_clock()
    if expires_at <= now:
        return
    if len(_verified_tokens) >= _TOKEN_CACHE_SIZE:
        for digest in [d for d, (_s, exp) in _verified_tokens.items() if exp <= now]:
            del _verified_tokens[digest]
        while len(_verified_tokens) >= _TOKEN_CACHE_SIZE:
            _verified_tokens.popitem(last=False)
    _verified_tokens[_token_digest(token)] = (claims["sub"], float(expires_at))


def _spent(key: str, limit: int, now: float) -> bool:
    """Whether `key` has no allowance left, without recording anything."""
    log = _request_log.get(key)
    if log is None:
        return False
    while log and now - log[0] > _RATE_LIMIT_WINDOW_S:
        log.popleft()
    return len(log) >= limit


async def _limiter_claims(token: str) -> dict | None:
    """The token's verified claims, or None to count the request by address.

    The same verifier the routes use (no second implementation), with its
    refusal log switched off: the route checks a refused token again and logs
    it there, so one refusal is one line. Run in the thread pool, because the
    JWKS cache can hold its lock across a fetch of up to 10 s
    (app/auth_provider/supabase.py JWKS_FETCH_TIMEOUT_SECONDS) and on the event loop that would stall
    every request on this worker.

    Every failure falls back to the address. The verifier raises
    HTTPException(401) rather than returning one, and an HTTPException raised
    in this middleware would reach Starlette's server-error layer as a 500;
    anything else unexpected is caught too, because the limiter must never be
    the thing that fails a request -- the route runs the same check and
    surfaces the real error. Never keyed on an unverified claim.
    """
    provider = auth_provider.current()
    if not provider.verifies_tokens:
        return None  # no verifier configured (local dev): nothing to trust
    try:
        claims = await run_in_threadpool(provider.verify_token, token, log_refusal=False)
    except HTTPException:
        return None
    except Exception:  # noqa: BLE001 -- see the docstring
        logger.debug("The limiter could not check a token; counted by address", exc_info=True)
        return None
    subject = claims.get("sub") if isinstance(claims, dict) else None
    if not isinstance(subject, str) or not subject:
        return None
    return claims


async def _refused(key: str, limit: int, now: float) -> bool:
    """`_over_limit`, plus the saturation alert when the reason is a full
    table rather than this key's own budget. Every key kind counts toward that
    table's ceiling."""
    saturated = _would_saturate(key)
    if _over_limit(key, limit, now):
        if saturated:
            await _report_saturation(now)
        return True
    return False


@app.middleware("http")
async def rate_limit(request, call_next):
    """Throttle per client, and watch what the throttling turns up.

    Two jobs in one middleware because they share a client key and a switch.
    The limiter decides whether to serve the request; the probe counters read
    what came back and, on a burst of refusals from one client or a limiter
    table at its ceiling, alert Master once per cooldown. Neither counter can
    fail a request -- see `_send_probe_alert`.

    Who is counted (see _PUBLIC_ROUTES and the key list above): path first; an unknown bearer
    spends `ceil:<address>` before it is checked; a verified bearer spends
    `user:<sub>` (and, on a heavy route, the person's and the office's own
    buckets), and a bearer already known verified spends the ceiling only
    when its own budget admits it; a failed bearer spends `bad:<address>`;
    no bearer spends `addr:<address>`.
    """
    global _last_sweep
    if not _RATE_LIMIT_ENABLED or request.url.path == "/health":
        return await call_next(request)

    # Preflights are the browser asking permission, not the application doing
    # work, and CORSMiddleware answers them without ever reaching a route.
    # Counting them halved the real ceiling for anyone editing records: every
    # JSON write sends Content-Type: application/json, which forces a preflight,
    # so a documented 120/minute was closer to 60 in practice.
    if request.method == "OPTIONS":
        return await call_next(request)

    # An IPv6 address counts by its /64 (client_ip.limit_key).
    address = client_ip.limit_key(_client_key(request))
    path = _limit_path(request.url.path)
    now = time.monotonic()

    if now - _last_sweep > _SWEEP_INTERVAL_S or len(_request_log) > _MAX_TRACKED_CLIENTS:
        _sweep(now)
        _last_sweep = now

    # Path first: a public route never looks at a bearer (see _PUBLIC_ROUTES).
    bearer = None if path in _PUBLIC_ROUTES else _bearer_token(request)
    ceiling = f"ceil:{address}"

    subject = None
    known = False
    if bearer is not None:
        subject = _cached_subject(bearer)
        known = subject is not None
        if known:
            # A token already verified: no check, and the ceiling is charged
            # only after the person's own budget admits the request (below),
            # so a runaway tab's refusals cost the office nothing. A spent
            # ceiling still refuses it, without recording anything.
            if _spent(ceiling, _RATE_LIMIT_ADDRESS_CEILING, now):
                return JSONResponse({"detail": "Too many requests"}, status_code=429)
        else:
            # A stranger: the outer ceiling, charged before any token work, so
            # a spent ceiling is a 429 that costs no signature check at all.
            if await _refused(ceiling, _RATE_LIMIT_ADDRESS_CEILING, now):
                return JSONResponse({"detail": "Too many requests"}, status_code=429)
            claims = await _limiter_claims(bearer)
            if claims is not None:
                subject = claims["sub"]
                _remember_token(bearer, claims)
                # Verified once: auth's get_current_user reads these back for
                # this same token instead of checking it a second time
                # (the provider's `claims_for`). A cached token is not stashed: the route
                # checks it itself, so each request is still one check.
                request.state.verified_token = (bearer, claims)

    if subject is not None:
        if await _refused(f"user:{subject}", _RATE_LIMIT_MAX_REQUESTS, now):
            return JSONResponse({"detail": "Too many requests"}, status_code=429)
        office_cap = _HEAVY_ROUTE_OFFICE_CAPS.get(path)
        # The person's own allowance first, so one person past theirs does
        # not also spend the office's (nor, for a known token, the ceiling).
        if office_cap is not None and await _refused(
                f"user:{subject}\x00{path}", _EXPENSIVE_ROUTES[path], now):
            return JSONResponse(
                {"detail": "Too many requests for this endpoint"}, status_code=429)
        if known and await _refused(ceiling, _RATE_LIMIT_ADDRESS_CEILING, now):
            return JSONResponse({"detail": "Too many requests"}, status_code=429)
        if office_cap is not None and await _refused(
                f"office:{address}\x00{path}", office_cap, now):
            return JSONResponse(
                {"detail": "Too many requests for this endpoint"}, status_code=429)
    else:
        # No bearer spends addr:; a bearer that failed the check spends bad:,
        # its own 120, so expired tokens on wake cannot
        # use up the allowance the public sign-in lookup shares with every
        # anonymous request. Both stay bounded per address.
        general = f"addr:{address}" if bearer is None else f"bad:{address}"
        if await _refused(general, _RATE_LIMIT_MAX_REQUESTS, now):
            return JSONResponse({"detail": "Too many requests"}, status_code=429)
        expensive_limit = _EXPENSIVE_ROUTES.get(path)
        if expensive_limit is not None:
            # Namespaced by path so the two budgets are independent -- spending
            # the small one must not lock the client out of the rest of the API.
            if await _refused(f"addr:{address}\x00{path}", expensive_limit, now):
                return JSONResponse(
                    {"detail": "Too many requests for this endpoint"}, status_code=429)

    response = await call_next(request)

    # After the response, because the status code is the signal. Nothing here
    # can change what goes back to the caller. Keyed by address, whoever was
    # signed in: a probe is a source trying tokens.
    if _counts_as_auth_failure(request, response):
        if _record_auth_failure(address, now) and not _probe_throttled(f"auth:{address}", now):
            details = _probe_alert_details(address)
            await _send_probe_alert(
                _PROBE_AUTH_FAILURES,
                f"{_PROBE_AUTH_FAILURE_THRESHOLD} or more requests from {details['client']} were "
                f"refused for missing or invalid sign-in in the last {details['window_minutes']} minutes.",
                details,
            )

    return response


# --- Requests in flight --------------------------------------------------------
#
# Without a cap, a load test at 0.5 CPU held all 15 database connections, every
# checkout waited its full 30 s, the thread pool's queue grew to thousands of
# tasks, the CPU went idle and memory climbed until the process was killed.
#
# Why: a request takes its connection in one thread-pool hop (the account
# lookup) and needs more hops for the route and the session close. anyio's
# default pool is 40 threads. Once 40 threads are all blocked waiting for one
# of 15 connections, the requests HOLDING those connections queue for a
# thread behind thousands of new arrivals -- nobody can finish, so nobody
# gives a connection back.
#
# The guard is an invariant, not a tuning: at most _MAX_IN_FLIGHT requests are
# inside the app at once, and the thread pool has at least that many threads
# plus headroom. One request uses at most one thread at a time (FastAPI runs a
# request's sync steps one after another), so every request in flight -- in
# particular every one holding a connection -- can always get a thread, and
# connections always come back. Waiting for a connection is then a short
# queue (at most the cap behind 15), bounded by the pool's 10 s wait
# (app/db.py). Anything past the cap gets an immediate 503 with Retry-After
# instead of joining a queue that grows until memory runs out.
#
# 80 in flight: at the target size (1 CPU) a clinic's worst morning burst
# reaches about 62-77 requests inside the app (40 running + up to 22-37 waiting
# for a thread), so 80 refuses nothing a measured clinic sends, while bounding the
# small server. 88 threads (cap + 8): the headroom covers thread users outside
# the count (/health, which is never refused here, and the probe alert write).
# A blocked thread costs a little memory, no CPU.
#
# All three are env settings with these defaults; the database ones live in
# app/db.py. If the database's pooler allows more than 15 connections a process, raising DB_MAX_OVERFLOW shortens the queue; the
# cap and threads do not need to change with it.
_THREAD_HEADROOM = 8
_MAX_IN_FLIGHT = _env_limit("MAX_REQUESTS_IN_FLIGHT", 80)
# Never fewer threads than the cap plus headroom: fewer would let threads
# starve connection holders again, so a smaller setting is raised to it.
_THREADPOOL_SIZE = max(_MAX_IN_FLIGHT + _THREAD_HEADROOM,
                       _env_limit("THREADPOOL_SIZE", _MAX_IN_FLIGHT + _THREAD_HEADROOM))
_BUSY_LOG_INTERVAL_S = 60.0

_in_flight = 0
_busy_logged_at = 0.0


class _InFlightCap:
    """Plain ASGI, so a request counts until its body has been sent (a
    streamed export holds its place for its whole stream). One event loop per
    process, so a plain counter is exact."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _in_flight, _busy_logged_at
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The thread limiter belongs to the running event loop, so it is sized
        # from inside it, on the first request (and kept there).
        limiter = anyio.to_thread.current_default_thread_limiter()
        if limiter.total_tokens != _THREADPOOL_SIZE:
            limiter.total_tokens = _THREADPOOL_SIZE
        if scope.get("path") == "/health":
            # A busy server is not a dead one: the host's health check must not
            # restart it for being at its cap.
            await self.app(scope, receive, send)
            return
        if _in_flight >= _MAX_IN_FLIGHT:
            now = time.monotonic()
            if now - _busy_logged_at > _BUSY_LOG_INTERVAL_S:
                _busy_logged_at = now
                logger.warning("At the cap of %d requests in flight; answering 503", _MAX_IN_FLIGHT)
            response = JSONResponse(
                {"detail": "The server is busy. Try again in a moment."},
                status_code=503,
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return
        _in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            _in_flight -= 1


# Registered right after rate_limit, so it sits just outside it: the limiter's
# own thread hop (the token check) is inside the count, and a 503 from here
# still passes out through reject_null_bytes, security_headers, GZip and CORS
# and carries their headers.
app.add_middleware(_InFlightCap)


# NUL-byte guard. Registered right after rate_limit and the in-flight cap and
# before security_headers -- so it sits inside security_headers (see the
# nesting order above db_error_guard), and a refusal here still comes back
# through security_headers and picks up every header below, instead of a bare,
# header-less response.
#
# What it prevents: psycopg2 refuses a string parameter carrying a
# NUL (0x00) byte client-side, before the query ever reaches PostgreSQL
# (`ValueError`, "A string literal cannot contain NUL (0x00) characters" --
# not `psycopg2.DataError`: `ValueError` is not a `DBAPIError`, so
# `db_error_guard` never catches it either; only the top-level backstop in
# security_headers does), so it would surface as an unhandled 500. This
# middleware removes the cause. A NUL reaches SQL two ways: raw (a client sends the literal
# byte, `%00` once percent-decoded in a path or query segment) or JSON-escaped
# (`"a\u0000b"` in a request body -- `json.dumps` always escapes control
# characters below 0x20, so a JSON client's own encoder produces the six
# ASCII bytes `\u0000`, never a raw 0x00, and FastAPI's own JSON parsing
# decodes that escape straight back into a NUL character before it ever
# reaches a route).
_NULL_DETAIL = "The request contains a null character"


def _null_refusal(request: Request) -> JSONResponse:
    return JSONResponse({"detail": _NULL_DETAIL}, status_code=400)


@app.middleware("http")
async def reject_null_bytes(request: Request, call_next):
    """Refuse a request whose path, query string or body carries a NUL byte.

    The path and raw query are checked unconditionally against the ASGI
    scope's own undecoded bytes (`raw_path`, `query_string`) -- cheap, and
    already fully buffered by the server before this ever runs. The body is
    only read up to `_MAX_BODY_BYTES`: a request already too large is
    `body_size_limit`'s refusal to make (it runs just inside this one), and
    this middleware must never itself become the unbounded read it exists to
    guard against. `request.body()` is safe to call here even though later
    middleware and the route handler read the body again afterwards --
    Starlette's `_CachedRequest` (this app's own middleware are all
    `BaseHTTPMiddleware` dispatch functions) replays the cached bytes to
    everything downstream once `body()` has been awaited once.

    A request with no Content-Length -- a chunked POST, which
    `body_size_limit` cannot see either (its own docstring says so) -- is
    scanned the same way, bounded by hand instead of by a header: at most
    `_MAX_BODY_BYTES + 1` bytes are read off the ASGI stream directly (never
    `request.body()`, which has no such bound), and a chunked body over the
    ceiling is refused 413 -- the same refusal and the same message
    `body_size_limit` gives a declared oversized body, just made here
    instead, since nothing downstream ever sees a Content-Length to catch it
    on. A body within the ceiling is cached onto the request (mirroring what
    `request.body()` caches) so `body_size_limit`, `call_next` and the route
    handler all see the same bytes without re-reading an already-drained
    stream.
    """
    raw_path = request.scope.get("raw_path")
    path_bytes = raw_path if isinstance(raw_path, (bytes, bytearray)) else b""
    query_bytes = request.scope.get("query_string") or b""
    if (b"\x00" in path_bytes or b"%00" in path_bytes.lower()
            or b"\x00" in query_bytes or b"%00" in query_bytes.lower()):
        return _null_refusal(request)

    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            size = None
        if size is not None and 0 < size <= _MAX_BODY_BYTES:
            body = await request.body()
            if b"\x00" in body or b"\\u0000" in body.lower():
                return _null_refusal(request)
    else:
        chunks: list[bytes] = []
        total = 0
        ceiling = _MAX_BODY_BYTES + 1
        oversized = False
        async for chunk in request.stream():
            if not chunk:
                continue
            remaining = ceiling - total
            if remaining <= 0:
                oversized = True
                break
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                total += remaining
                oversized = True
                break
            chunks.append(chunk)
            total += len(chunk)
        if oversized:
            return JSONResponse({"detail": "Request body is too large"}, status_code=413)
        body = b"".join(chunks)
        if b"\x00" in body or b"\\u0000" in body.lower():
            return _null_refusal(request)
        # Cache the fully-drained stream onto the request the same way
        # Starlette's own `request.body()` would, so nothing downstream
        # (body_size_limit, the route) tries to read the ASGI channel again.
        request._body = body
        request._stream_consumed = True

    return await call_next(request)


# Two policies, because the loose one only ever existed to accommodate Swagger
# UI: FastAPI's docs page loads its assets from jsdelivr and bootstraps them
# with an inline <script> it gives no way to customize away from. With the docs
# off, none of that is needed and the API -- pure JSON in every other response --
# can say 'none' and mean it. Keeping the allowances for a page that no longer
# exists would be carrying 'unsafe-inline' in production for nobody's benefit.
_CSP_STRICT = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

_CSP_WITH_DOCS = (
    "default-src 'none'; "
    "script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
    "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
    "img-src 'self' https://fastapi.tiangolo.com data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)

_CSP = _CSP_WITH_DOCS if API_DOCS_ENABLED else _CSP_STRICT

# Every response's security headers, in one place: `security_headers` below sets them on every
# answer that passes through the app, and `_PreflightSecurityHeaders` (outside CORS) fills them
# in on the answers CORS makes itself (a preflight), so the two can never drift apart.
SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
    "Content-Security-Policy": _CSP,
    # This is a JSON API with nothing on it a browser or an intermediate
    # cache should ever store -- every route answers from the database and
    # `Authorization: Bearer`, never a cookie, so there is no session to leak
    # via the back button or a shared cache either. Every response.
    # All three spellings, so every cache honors it: the HTTP/1.1 tokens plus
    # the HTTP/1.0 `Pragma` and a past `Expires`.
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}
_SECURITY_HEADERS_RAW = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in SECURITY_HEADERS.items()]


# The host names this API answers to (API_ALLOWED_HOSTS, comma-separated; unset
# = every host). Set it to the API's public name so the hosting platform's own
# address for the service cannot be used to go around the CDN's rules. The
# refusal is a plain 404, inside security_headers so it carries the same
# headers as any answer. /health is exempt: the host's health check calls the
# instance directly, not by its public name.
_ALLOWED_HOSTS = frozenset(
    h.strip().lower() for h in os.environ.get("API_ALLOWED_HOSTS", "").split(",") if h.strip()
)


def _request_host(request) -> str:
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):  # [v6]:port
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


@app.middleware("http")
async def security_headers(request, call_next):
    """Every response's security headers -- plus the one top-level backstop
    for an exception nothing else caught.

    This middleware is the outermost of this file's own `@app.middleware`
    layers (just inside GZip and CORS), so it is the last point any exception passes
    through before it would otherwise reach Starlette's own
    `ServerErrorMiddleware` -- a layer registered outside every middleware in
    this file, whose bare 500 carries none of the headers below and none of
    the CORS headers either. An unhandled exception there (for example a
    `ValueError` from psycopg2 refusing a NUL byte client-side, which
    `db_error_guard` does not catch and `reject_null_bytes` now prevents)
    would reach the browser as an opaque, header-less 500, logged three times
    over by three different layers each re-raising it. One `logger.exception`
    call here, and one JSON body, replace all of that: whatever escapes every route, every `@app.exception_handler` and
    every inner middleware is logged exactly once and answered exactly once,
    with the same headers a normal response gets.
    """
    if _ALLOWED_HOSTS and request.url.path != "/health" and _request_host(request) not in _ALLOWED_HOSTS:
        response = JSONResponse({"detail": "Not Found"}, status_code=404)
        response.headers.update(SECURITY_HEADERS)
        return response
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled exception")
        response = JSONResponse({"detail": "Something went wrong. Try again."}, status_code=500)
    response.headers.update(SECURITY_HEADERS)
    return response


# Registered right after security_headers and before CORS: GZip must sit
# inside CORS so a compressed body still carries the CORS headers that
# make it readable cross-origin, and outside security_headers/reject_null_bytes
# so it compresses the final response body -- including a JSON 500 from the
# backstop above -- rather than being bypassed by an early return further in.
# BREACH does not apply here: every request carries its session as an
# `Authorization: Bearer` header, never a cookie, so there is no
# attacker-reflected secret in a cookie for a compression-ratio side channel
# to recover.
#
# `minimum_size` cannot skip every small response here, and that is a
# consequence of the middleware order rather than a bug: everything
# GZip wraps below it (`security_headers` down through `db_error_guard`) is a
# `BaseHTTPMiddleware`, and Starlette's own `call_next` reconstructs whatever
# those return as a multi-message streaming response before GZip ever sees
# it, so the first body chunk always arrives flagged `more_body=True` --
# which routes it past the "small response" branch regardless of the
# response's real size (see `starlette.middleware.gzip.IdentityResponder`).
# The header set below still holds for a body that clears `minimum_size` on
# its own terms (a plain response with no `BaseHTTPMiddleware` in front of
# it), and gzip-ing a fifteen-byte `{"status": "ok"}` costs a few dozen bytes
# of overhead, never correctness -- `tests/test_hardening.py` asserts the
# round trip stays correct, not that a small response goes uncompressed.
app.add_middleware(GZipMiddleware, minimum_size=1024)


# Registered last, which puts it outermost: Starlette builds the stack so that
# the most recently added middleware runs first. That ordering is load-bearing.
#
# Registered earlier, CORS would end up *innermost* -- and a 429 from the
# throttle short-circuits before reaching it. The response would go back
# without Access-Control-Allow-Origin, so the browser would discard it and
# report an opaque network failure; the web app would never see a status at
# all, and a rate-limited user would get no explanation. Outermost means
# every response, including the ones generated by middleware, carries the CORS
# headers that make it readable.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    # A cross-origin fetch sends and keeps a cookie only with `credentials: "include"` and this flag. Safe with the
    # explicit origin list above (never "*"); no route authenticates by cookie alone -- every one still needs the
    # bearer token -- so CSRF does not apply.
    allow_credentials=True,
    # Response headers are not readable from a cross-origin fetch unless they
    # are named here. /offices reports its unpaginated total this way; the
    # catalog and specialty adds say new versus already there (X-Add-Result,
    # app/add_result.py). `Date` is the server's clock, which a card's
    # countdown runs on (it is not in /me's body); a cross-origin fetch
    # cannot read it unless it is named here. The map's pins
    # (GET /offices/points) add X-Unplaced-Count.
    expose_headers=["X-Total-Count", "X-Total-Site-Count", "X-Unplaced-Count", "X-Add-Result", "Date"],
)


class _PreflightSecurityHeaders:
    """CORS answers a preflight (`OPTIONS` with Access-Control-Request-Method)
    itself, allowed or refused, so it never reaches `security_headers` and would
    go out with none of them. Plain ASGI, registered right
    after CORS so it sits outside it and CORS stays the outermost of the header-setting
    layers: it adds each of `SECURITY_HEADERS` that a response lacks and leaves every other
    header, the status and the body alone. A normal answer already has them all (from
    `security_headers`), so nothing is doubled."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def fill(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                missing = [(k, v) for k, v in _SECURITY_HEADERS_RAW if k not in present]
                if missing:
                    message = {**message, "headers": headers + missing}
            await send(message)

        await self.app(scope, receive, fill)


app.add_middleware(_PreflightSecurityHeaders)


app.include_router(offices.router)
app.include_router(change_requests.router)
app.include_router(catalog.router)
# The clinic's own areas (/catalog/areas), beside the catalog.
from .routers import areas as areas_router  # noqa: E402
app.include_router(areas_router.router)
app.include_router(specialties.router)
# The shared-vocabulary type-ahead, right
# after the catalog it reads nothing from.
app.include_router(vocabulary_router.router)
app.include_router(snapshots.router)
app.include_router(notes.router)
app.include_router(users.router)
# POST /me/password-changed (own password change ends the other sessions). Added on the
# app itself, beside GET/PATCH /me, so the route table lists it as one route.
app.add_api_route(password_changed_router.ROUTE, password_changed_router.password_changed, methods=["POST"],
                  status_code=204, tags=["me"])
# POST /me/sign-out ends the caller's own session on the server (OWASP ASVS L2, session termination).
app.add_api_route(sign_out_router.ROUTE, sign_out_router.sign_out, methods=["POST"], status_code=204, tags=["me"])
# POST /me/sign-out-everywhere ends every session of the caller's own account, this one included.
app.add_api_route(sign_out_router.ROUTE_EVERYWHERE, sign_out_router.sign_out_everywhere, methods=["POST"],
                  status_code=204, tags=["me"])
app.include_router(logs.router)
app.include_router(saved_filters.router)
app.include_router(notifications.router)
app.include_router(tickets.router)
app.include_router(phi_review.router)
# After offices, which is where /offices/{office_id} is declared. FastAPI
# matches in declaration order; the two never collide (a history request carries
# an extra path segment), but keeping the more specific router later matches how
# every other prefix in this file is ordered.
app.include_router(history.router)
# The directory read API (app/routers/directory.py carries its own
# `prefix="/directory"`, so no prefix argument here).
app.include_router(directory.router)
# The team routes (/teams, /ticket-routes). The router modules are imported at
# the top of this file: importing `tickets` and `teams` imports
# app/ticket_flow.py, which registers its two flush listeners then.
app.include_router(teams.router)
# POST /requests/addition (steward and up for text, staff and up for names; files a support ticket in one commit).
from .routers import addition_requests as addition_requests_router  # noqa: E402
app.include_router(addition_requests_router.router)
# A Master's own spreadsheet of offices, loaded into the clinic's own directory (/list-import).
from .routers import list_load as list_load_router  # noqa: E402
app.include_router(list_load_router.router)
# The map's switch and its progress in Master settings (app/map_places.py).
from .routers import map_places as map_places_router  # noqa: E402
app.include_router(map_places_router.router)
app.include_router(map_places_router.offices_router)
# Self-service password reset: the one public route in its own
# module, POST /auth/forgot-password. Allow-listed in tools/route_audit.py.
app.include_router(forgot_password_router.router)
# POST /auth/oidc/link: a setup link redeemed with a fresh access token from the clinic's own identity system
# (AUTH_PROVIDER=oidc; app/sign_in_links.py). 404 with any other provider.
app.add_api_route(sign_in_link_router.ROUTE, sign_in_link_router.link, methods=["POST"],
                  response_model=sign_in_link_router.SignInLinkOut, tags=["auth"])
# The Master's training
# reads (prefix /training; app/training.py carries the router and its models).
app.include_router(training_router.router)


@app.post("/sign-in-address", response_model=SignInAddressOut)
def sign_in_address(body: SignInAddressIn, db: Session = Depends(get_db)):
    """What address should the sign-in form hand to the identity provider for
    this identifier? Unauthenticated by necessity -- it serves the sign-in
    form. One fixed shape, and never any of the input reflected back:

    - An email matching an account's contact address answers that account's
      sign-in address, as stored. This is what lets a person type the email
      they know instead of the username they were assigned, without the
      application ever seeing their password.
    - Everything else answers {"sign_in": null}, byte for byte the same
      whatever was typed: a username (the client derives that address itself
      and never calls here), an unknown email, and an account whose sign-in
      address IS its contact email (handing it back would echo the input).
      Null tells the form to use what was typed, so a wrong guess fails at
      the identity provider exactly the way a wrong password does.

    The answer never echoes the identifier, not even lower-cased. A caller
    who already knows a contact email learns the sign-in address of the
    username account that keeps it: that is the answer the form needs, so the
    route is bounded instead, by the dedicated rate bucket in
    _EXPENSIVE_ROUTES and the global limiter, both counted by the
    connection's real address (app/client_ip.py). No route answers the
    reverse question.
    """
    identifier = body.identifier.strip().lower()
    if not identifier:
        raise HTTPException(422, "Type a username or email")
    if "@" not in identifier:
        return {"sign_in": None}
    # An address some account SIGNS IN with is that account's, whatever any other row holds as a contact email --
    # so it answers null (use what was typed) and never another account's sign-in address. A contact email set to
    # someone else's sign-in address can never redirect their sign-in.
    if db.query(User.id).filter(func.lower(User.auth_email) == identifier).first() is not None:
        return {"sign_in": None}
    account = db.query(User).filter(User.email == identifier).first()
    if account is not None and account.auth_email and account.auth_email.strip().lower() != identifier:
        return {"sign_in": account.auth_email}
    return {"sign_in": None}


# --- Delivery failures (no webhook route) -----------------------------------
# The API has no webhook route for mail delivery events. Cloudflare Email
# Service publishes its delivery events (message.bounced, .failed,
# .complained, ...) to a Cloudflare Queue, not to an HTTP endpoint, so there
# is nothing to receive, and an unauthenticated door with no caller is not
# left open. A bounce the send call already knows about (the REST
# answer's `permanent_bounces` / `suppressed_recipients`) is refused
# synchronously by app/emailer.py and shows as the route's own 502 or
# `email_sent: false`; a later, asynchronous bounce shows in the Cloudflare
# dashboard (Email Service > Email Sending > Activity) and the Queue if one
# is subscribed. See docs/mail.md.


@app.get("/health")
def health():
    return {"status": "ok"}


def _me_payload(user: User, db: Session | None = None) -> MeOut:
    """Both /me routes answer with the same shape, so the client never has to
    care which one it called. Plus `acting_role` and `teams`, derived now
    and never stored; `release1` True for an organization on the widened
    search, absent otherwise (MeOut's wrap serializer leaves the key out when
    null, so a held clinic's answer has no such key); and `tag_types` True
    only for a held clinic with the typed-tags switch on, absent otherwise
    (0 new statements: the org row is already loaded)."""
    from . import clinic_tags
    from .specialty_links import release1_search_applies

    # Hold the org row for the checks below (`clinic_tags.org_row`, kept
    # for the session's life: the session's identity map is weak, so
    # without a strong reference each check's `db.get` would re-read the
    # row). Loaded first, so this is the one organization read `/me`
    # already paid for; `org` below reuses it.
    org = clinic_tags.org_row(db, user.org_id) if db is not None else None
    # With the identity system's own second step (AUTH_PROVIDER=oidc), checked on every token, the app's
    # authenticator screens never appear.
    update = {"mfa_required": MFA_ENFORCED and not auth_provider.current().second_step_at_provider}
    update["org"] = MeOrgOut(code=org.access_code, name=org.name) if org is not None else None
    # The contract is UTC with an offset, or null. SQLite hands back naive datetimes even for
    # timezone-aware columns; Postgres hands them back in the database
    # session's zone (...-04:00 on the local stack), so every timestamp the
    # answer carries is moved to UTC.
    for field in ("expires_at", "created_at", "tutorial_dismissed_at", "disabled_at"):
        value = getattr(user, field, None)
        if value is not None:
            value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        update[field] = value
    # The card's countdown runs on the server's clock, read from the standard
    # `Date` header every answer carries (uvicorn sends it; CORS exposes it).
    # Not in the body: a per-request clock would make every /me answer differ
    # from the last, which a scanner reads as an answer that varies with the
    # browser.
    update["release1"] = (
        True if (db is not None and release1_search_applies(db, user.org_id)) else None
    )
    update["tag_types"] = (
        True if (db is not None and clinic_tags.tags_only(db, user.org_id)) else None
    )
    # The map's dark switch (the org row read above; no new statement).
    update["map_view"] = bool(org is not None and org.map_view)
    if db is not None:
        from . import teams_access

        update["acting_role"] = teams_access.acting_role(db, user)
        update["teams"] = [
            MeTeamOut(
                id=team.id, name=team.name or "", ceiling=team.ceiling,
                team_role=(lambda r: r.value if r is not None else None)(teams_access.team_role(db, user, team)),
                is_lead=bool(member.is_lead), has_queue=teams_access.can_work_tickets(db, team),
            )
            for team, member in teams_access.teams_of(db, user)
        ]
    return MeOut.model_validate(user, from_attributes=True).model_copy(update=update)


@app.get("/me", response_model=MeOut)
def me(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Deliberately the one authenticated route that does not require a second
    factor. The client cannot render the enrollment screen if the call that tells
    it who it is refuses to answer -- and this exposes the caller's own profile
    and nothing else, so allowing it before enrollment costs nothing.

    It also carries `mfa_required`, which is how the client learns enforcement is
    on without keeping its own copy of the setting.

    `mfa_required` is false when this Microsoft
    sign-in already did Microsoft's own second step (`request.state.
    microsoft_mfa`, never set for a password token)."""
    payload = _me_payload(user, db)
    microsoft = getattr(request.state, "microsoft_mfa", False) is True
    if microsoft:
        payload = payload.model_copy(update={"mfa_required": False})
    # The limit the server applies to this session (app/user_sessions.py `idle_limit`).
    minutes = int(user_sessions.idle_limit(microsoft).total_seconds() // 60)
    return payload.model_copy(update={"session_idle_minutes": minutes})


# The saved preferences merge key by key.
# The MeUpdate validator's own sentence, copied from schemas.py;
# tests/test_me_prefs_merge.py holds the two to the same words.
_UI_PREFS_TOO_LARGE = "That preference set is too large to save"
_REMINDER_PREF = "nudge_reminder"
_REMINDER_STAMPS = ("shown_at", "opened_at")


def _pref_stamp(value) -> datetime | None:
    """A reminder time as an aware UTC datetime, or None when it is absent
    or does not parse (None, a number, an empty or unreadable string). A
    time with no zone is read as UTC. A time that parses but cannot be
    turned into UTC (`9999-12-31T23:59:59-14:00` runs past year 9999,
    `0001-01-01T00:00:00+14:00` before year 1) is unusable too: None, never
    a server error, whether it was sent or is already stored."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _pref_stamp_text(at: datetime) -> str:
    """The same written form the app's own clock gives (`toISOString()`)."""
    return at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _merge_reminder_pref(stored, incoming: dict, now: datetime) -> dict:
    """`nudge_reminder`, one level down: other keys as at the top level (a
    value replaces, an explicit null clears, an omitted key stays).
    `shown_at` and `opened_at` only move forward and never past the
    server's clock: a value that does not parse is absent (the stored time
    stays); a later one is kept; one ahead of the server's clock is stored
    as the server's clock; an older one leaves the stored time. A stored
    time ahead of the server's clock is brought back to it when the key is
    sent again, so a client clock set ahead cannot silence the reminder."""
    out = dict(stored) if isinstance(stored, dict) else {}
    for key, value in incoming.items():
        if key in _REMINDER_STAMPS:
            continue
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    for key in _REMINDER_STAMPS:
        if key not in incoming:
            continue
        new = _pref_stamp(incoming[key])
        if new is None:
            continue
        new = min(new, now)
        old = _pref_stamp(out.get(key))
        if old is not None and old >= new:
            if old > now:
                out[key] = _pref_stamp_text(now)
            continue
        out[key] = _pref_stamp_text(new)
    return out


def _merge_ui_prefs(stored, incoming: dict, now: datetime) -> dict:
    """The stored preferences with the incoming ones laid over them, key by
    key: an omitted key stays, an explicit null clears its key, any other
    value replaces it, and `nudge_reminder` merges one level down. The app
    still sends its whole object; a stale tab's older reminder times lose
    to the newer stored ones."""
    out = dict(stored) if isinstance(stored, dict) else {}
    for key, value in incoming.items():
        if value is None:
            out.pop(key, None)
        elif key == _REMINDER_PREF and isinstance(value, dict):
            out[key] = _merge_reminder_pref(out.get(key), value, now)
        else:
            out[key] = value
    return out


# One plain address -- a local part, one @, a dotted domain of letters, digits and hyphens. Already
# lowercased and trimmed by the schema (`_normalized_contact_email`).
_CONTACT_EMAIL_SHAPE = re.compile(
    r"[^@\s<>()\[\],;:\\\"]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_EMAIL_NOT_USABLE = "That email address cannot be used for this account"
_SIGN_IN_AGAIN_FOR_EMAIL = "Sign out and sign in again, then change your email address within 10 minutes"
# AUTH_PROVIDER=oidc: the web app reads the code and signs the person in again at their identity system
# (prompt=login), which gives the token a new `auth_time`.
RECENT_SIGN_IN_REQUIRED = "recent_sign_in_required"
_SIGN_IN_AGAIN_FOR_EMAIL_OIDC = ("Sign in again with your organization's account (Settings, Account, Sign in again), "
                                 "then change your email address within 10 minutes")


def _recent_sign_in(request: Request) -> bool:
    """The caller's password sign-in was within `auth_module.RECENT_SIGN_IN` (the development sign-in has no
    token to judge). With the clinic's own identity system the time is the token's `auth_time`, when the person
    last proved who they are there; a renewal never moves it."""
    signed_in_at = getattr(request.state, "signed_in_at", None)
    if signed_in_at is None:
        return auth_provider.current().is_development
    return datetime.now(timezone.utc) - signed_in_at <= auth_module.RECENT_SIGN_IN


@app.patch("/me", response_model=MeOut)
def update_me(body: MeUpdate, request: Request, db: Session = Depends(get_db),
              user: User = Depends(require_verified_user)):
    """Self-service profile update -- any signed-in user can change their own
    display name, (optional, for future use) contact email, whether the
    first-run walkthrough still runs for them, and their saved UI preferences
    (e.g. the Search grid's column picker). Username and role aren't editable
    here; those stay Master-controlled (Master Settings) -- MeUpdate has no
    field for either, so there is nothing here that could touch them."""
    if "email" in body.model_fields_set and user.expires_at is not None and body.email != user.email:
        # An expiring account cannot change its
        # email. Keeping the same address is not a change. Checked before
        # touching the row, so a refused patch writes nothing.
        raise HTTPException(403, "An account with an expiry cannot change its email address")
    if "email" in body.model_fields_set and body.email is not None and body.email != (user.email or "").lower():
        # A changed contact email must look like an address, and must not be an address any OTHER account holds as
        # its contact email or its sign-in address -- otherwise one clinic's user could claim another clinic's
        # sign-in address, which `/sign-in-address` and forgot-password would then resolve to the wrong account.
        # One neutral answer for all three refusals, the status of every other validation error here (422); the
        # text never names the reason. Checked before anything is set, so a refused patch writes nothing.
        if not _CONTACT_EMAIL_SHAPE.fullmatch(body.email) or _email_in_use(db, body.email, except_user_id=user.id):
            raise HTTPException(422, _EMAIL_NOT_USABLE)
        # Recovery links (forgot-password, a Master's reset, break-glass) are mailed to this address, so a session
        # that is not freshly signed in cannot move it: the person signs in again first. This keeps a stolen or
        # left-open session from redirecting account mail.
        if not _recent_sign_in(request):
            if auth_provider.current().uses_setup_links:
                raise HTTPException(403, {"code": RECENT_SIGN_IN_REQUIRED, "message": _SIGN_IN_AGAIN_FOR_EMAIL_OIDC})
            raise HTTPException(403, _SIGN_IN_AGAIN_FOR_EMAIL)
    if body.display_name is not None and body.display_name != user.display_name:
        # A changed name is held to the name rule before anything is set; the
        # same name resent saves as before. The engine's signature is reserved
        # too.
        markup_guard.check_person_name("display_name", body.display_name)
    if "ui_prefs" in body.model_fields_set and body.ui_prefs is not None:
        # The strings inside the saved
        # preferences are read back and shown, so web-page code is refused;
        # text the account already holds, sent again, still saves. Checked
        # before anything is set, so a refused patch writes nothing.
        markup_guard.check_json_text("ui_prefs", body.ui_prefs, user.ui_prefs)
    merged_prefs = None
    if "ui_prefs" in body.model_fields_set:
        # The account row is read again under a row
        # lock, so two saves of different keys (two tabs) cannot drop each
        # other's key: the second waits, then merges onto the first.
        user = (db.query(User).filter(User.id == user.id)
                .with_for_update().populate_existing().one())
        if body.ui_prefs is not None:
            merged_prefs = _merge_ui_prefs(user.ui_prefs, body.ui_prefs, datetime.now(timezone.utc))
            # The ceiling is judged on what would be stored. Over it,
            # nothing is written (no field of this request is set yet).
            if len(json.dumps(merged_prefs, default=str)) > MAX_UI_PREFS_CHARS:
                raise HTTPException(422, _UI_PREFS_TOO_LARGE)
    if body.display_name is not None:
        user.display_name = body.display_name
    if "email" in body.model_fields_set:
        # Distinguish "omitted" (leave alone) from "explicitly cleared" --
        # both normalize to None, but only the latter should touch the row.
        user.email = body.email
    if body.tutorial_dismissed is not None:
        user.tutorial_dismissed_at = (
            datetime.now(timezone.utc) if body.tutorial_dismissed else None
        )
    if "ui_prefs" in body.model_fields_set:
        # Same "omitted vs explicitly cleared" distinction as email: a
        # display-name-only PATCH must leave a saved column selection alone.
        # `ui_prefs: null` still clears the whole object; anything else is
        # merged key by key (above).
        user.ui_prefs = merged_prefs
    try:
        db.commit()
    except IntegrityError:
        # Two requests racing for one address: the unique index decides, with the same neutral answer.
        db.rollback()
        raise HTTPException(422, _EMAIL_NOT_USABLE)
    db.refresh(user)
    return _me_payload(user, db)
