"""The API application (`app.main:app`): start-up checks, the middleware stack in its order, the routers, and the
four routes the app serves itself (/health, /sign-in-address, GET and PATCH /me).

Each area lives in a module of its own; this file puts them together:

- app/startup.py          the start-up checks and the log setup
- app/background.py       the background loops that run with the process
- app/error_handlers.py   the exception handlers and the cleaned 422
- app/cors_origins.py     the web-app origins CORS admits
- app/request_guards.py   database errors, the body ceiling, NUL bytes
- app/rate_limiter.py     the per-process rate limiter and its probe alerts
- app/security_headers.py the security headers and the host check
- app/me_prefs.py         how PATCH /me merges saved preferences
- app/routers/            every other route

The values read from the environment, and the per-process tables (the limiter, the requests in flight), are made
here at import, so each process (and each fresh import of this module) starts with its own.

Run the API as ONE worker process (`uvicorn app.main:app`, no `--workers`): the rate limiter keeps its counts in
this process's memory (app/rate_limiter.py), so every added worker would multiply every limit.
"""
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import anyio.to_thread
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import auth as auth_module
from . import (
    auth_provider,
    background,
    error_handlers,
    mailer,
    markup_guard,
    migrations,
    rate_limiter,
    request_guards,
    user_sessions,
)
from . import security_headers as headers
from . import training as training_router
from .app_name import APP_NAME
from .auth import MFA_ENFORCED, get_current_user, require_verified_user
from .cors_origins import allowed_origins as _allowed_origins
from .db import engine, get_db
from .error_handlers import _GENERIC_VALUE_ERROR_MSG as _GENERIC_VALUE_ERROR_MSG
from .error_handlers import _rebuild_value_error_msg as _rebuild_value_error_msg
from .me_prefs import merge_ui_prefs
from .models import User
from .routers import addition_requests as addition_requests_router
from .routers import areas as areas_router
from .routers import (
    catalog,
    change_requests,
    directory,
    history,
    logs,
    notes,
    notifications,
    offices,
    phi_review,
    saved_filters,
    snapshots,
    specialties,
    teams,
    tickets,
    users,
)
from .routers import forgot_password as forgot_password_router
from .routers import list_export as list_export_router
from .routers import list_load as list_load_router
from .routers import map_places as map_places_router
from .routers import password_changed as password_changed_router
from .routers import sign_in_link as sign_in_link_router
from .routers import sign_out as sign_out_router
from .routers import vocabulary as vocabulary_router
from .routers.users import _email_in_use
from .schemas import (
    MAX_UI_PREFS_CHARS,
    MeOrgOut,
    MeOut,
    MeTeamOut,
    MeUpdate,
    SignInAddressIn,
    SignInAddressOut,
)
from .startup import AccessLogNoQueryFilter as _AccessLogNoQueryFilter
from .startup import configure_app_logging as _configure_app_logging
from .startup import refuse_test_only_settings

logger = logging.getLogger(__name__)

# Choose the mail backend now, so a bad MAIL_BACKEND or a missing setting stops the start instead of the first mail.
try:
    mailer.configure(os.environ)
except mailer.MailConfigError as exc:
    raise RuntimeError(f"Refusing to start: {exc}") from None

refuse_test_only_settings(os.environ)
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


app = FastAPI(
    title=f"{APP_NAME} API",
    lifespan=background.lifespan,
    docs_url="/docs" if API_DOCS_ENABLED else None,
    redoc_url="/redoc" if API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if API_DOCS_ENABLED else None,
    # A trailing-slash address (`/snapshots/`) must answer the same
    # 404 whoever asks, not a redirect that varies with the User-Agent.
    redirect_slashes=False,
)

error_handlers.register(app)

# The web-app origins CORS admits (app/cors_origins.py), read once at import, like FRONTEND_URL.
ALLOWED_ORIGINS = _allowed_origins()

# NOTE: CORS is registered at the *bottom* of the middleware below, deliberately. See the
# comment there -- middleware order is load-bearing and registering it earlier
# would silently break every throttled response.


# --- The middleware stack -------------------------------------------------------
#
# Each `@app.middleware` and `add_middleware` below is registered in this order, and the one
# registered LAST runs FIRST. The nesting order, outermost first: the preflight headers, CORS,
# GZip, security_headers, reject_null_bytes, the in-flight cap, rate_limit, body_size_limit,
# db_error_guard, then the routes.


# Innermost of the app's own middleware stack -- registered first, so it sits
# closest to the routes.
@app.middleware("http")
async def db_error_guard(request: Request, call_next):
    """A database error nobody anticipated answers 409, 422, 500 or 503 and logs only its class and
    pgcode, never the driver's text (app/request_guards.py `db_error_guard`)."""
    return await request_guards.db_error_guard(request, call_next)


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
    return await request_guards.body_size_limit(request, call_next, _MAX_BODY_BYTES)


# Registered at import time -- always before the first request, whether this
# module is imported by uvicorn's own startup, by a test's TestClient, or by
# tools/route_audit.py -- and never cleared by uvicorn's own logging setup: Python's
# `logging.config.dictConfig` only replaces a named logger's *filters* when its
# own config for that logger supplies a "filters" list, which uvicorn's default
# LOGGING_CONFIG does not for "uvicorn.access". `addFilter` is idempotent
# enough for this module's purposes -- a second import within the same process
# is a no-op import, not a second call to this line.
logging.getLogger("uvicorn.access").addFilter(_AccessLogNoQueryFilter())


# --- The rate limiter ------------------------------------------------------------
#
# One limiter per process, with its tables in this process's memory (app/rate_limiter.py). This is
# why the API runs as ONE worker: a second worker would keep a second set of counts.
_limiter = rate_limiter.RateLimiter.from_environ()

# The limiter's settings, tables and helpers, under the names this module has always given them.
_RATE_LIMIT_ENABLED = _limiter.enabled
_RATE_LIMIT_WINDOW_S = rate_limiter.WINDOW_S
_RATE_LIMIT_MAX_REQUESTS = rate_limiter.MAX_REQUESTS
_RATE_LIMIT_ADDRESS_CEILING = _limiter.address_ceiling
_EXPENSIVE_ROUTES = rate_limiter.EXPENSIVE_ROUTES
_HEAVY_ROUTE_OFFICE_CAPS = _limiter.heavy_route_office_caps
_PUBLIC_ROUTES = rate_limiter.PUBLIC_ROUTES
_MAX_TRACKED_CLIENTS = _limiter.max_tracked_clients
_MAX_TRACKED_PROBE_CLIENTS = rate_limiter.MAX_TRACKED_PROBE_CLIENTS
_PROBE_WINDOW_S = rate_limiter.PROBE_WINDOW_S
_PROBE_AUTH_FAILURE_THRESHOLD = rate_limiter.PROBE_AUTH_FAILURE_THRESHOLD
_PROBE_ALERT_COOLDOWN_S = rate_limiter.PROBE_ALERT_COOLDOWN_S
_PROBE_AUTH_FAILURES = rate_limiter.PROBE_AUTH_FAILURES
_PROBE_LIMITER_SATURATED = rate_limiter.PROBE_LIMITER_SATURATED
_request_log = _limiter.request_log
_v6_group_keys = _limiter.v6_group_keys
_verified_tokens = _limiter.verified_tokens
_auth_failures = _limiter.auth_failures
_probe_alerted_at = _limiter.probe_alerted_at
_client_key = rate_limiter.client_key
_v6_group = rate_limiter.v6_group
_counts_as_auth_failure = rate_limiter.counts_as_auth_failure
_over_limit = _limiter.over_limit
_sweep = _limiter.sweep
_would_saturate = _limiter.would_saturate
_record_auth_failure = _limiter.record_auth_failure
_probe_throttled = _limiter.probe_throttled
_report_saturation = _limiter.report_saturation


@app.middleware("http")
async def rate_limit(request, call_next):
    """Throttle per client, and alert on what the throttling turns up (app/rate_limiter.py
    `RateLimiter.dispatch`)."""
    return await _limiter.dispatch(request, call_next)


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
_env_limit = rate_limiter.env_limit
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
@app.middleware("http")
async def reject_null_bytes(request: Request, call_next):
    """Refuse a request whose path, query string or body carries a NUL byte, reading at most
    _MAX_BODY_BYTES of the body (app/request_guards.py `reject_null_bytes`)."""
    return await request_guards.reject_null_bytes(request, call_next, _MAX_BODY_BYTES)


# --- Security headers (app/security_headers.py) --------------------------------
_CSP_STRICT = headers.CSP_STRICT
_CSP_WITH_DOCS = headers.CSP_WITH_DOCS
_CSP = _CSP_WITH_DOCS if API_DOCS_ENABLED else _CSP_STRICT

# Every response's security headers, in one place: `security_headers` below sets them on every
# answer that passes through the app, and `PreflightSecurityHeaders` (outside CORS) fills them
# in on the answers CORS makes itself (a preflight), so the two can never drift apart.
SECURITY_HEADERS = headers.header_set(_CSP)
_SECURITY_HEADERS_RAW = headers.raw_headers(SECURITY_HEADERS)

# The host names this API answers to (API_ALLOWED_HOSTS; unset = every host). /health is exempt.
_ALLOWED_HOSTS = headers.allowed_hosts()


@app.middleware("http")
async def security_headers(request, call_next):
    """Every response's security headers, the host check, and the one top-level backstop for an
    exception nothing else caught (app/security_headers.py `apply`)."""
    return await headers.apply(request, call_next, SECURITY_HEADERS, _ALLOWED_HOSTS)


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

# Outside CORS, so a preflight CORS answers itself still carries the security headers.
app.add_middleware(headers.PreflightSecurityHeaders, raw=_SECURITY_HEADERS_RAW)


# --- The routers -------------------------------------------------------------------

app.include_router(offices.router)
app.include_router(change_requests.router)
app.include_router(catalog.router)
# The clinic's own areas (/catalog/areas), beside the catalog.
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
app.include_router(addition_requests_router.router)
# A Master's own spreadsheet of offices, loaded into the clinic's own directory (/list-import).
app.include_router(list_load_router.router)
# The same list back out, as a spreadsheet that import can read (POST /list-export).
app.include_router(list_export_router.router)
# The map's switch and its progress in Master settings (app/map_places.py).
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


# --- The app's own routes ----------------------------------------------------------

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
    null, so a clinic without specialty links has no such key); and `tag_types` True
    only for a clinic without them and with the typed-tags switch on, absent otherwise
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
    update: dict[str, Any] = {"mfa_required": MFA_ENFORCED and not auth_provider.current().second_step_at_provider}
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


# The saved preferences merge key by key (app/me_prefs.py).
# The MeUpdate validator's own sentence, copied from schemas.py;
# tests/test_me_prefs_merge.py holds the two to the same words.
_UI_PREFS_TOO_LARGE = "That preference set is too large to save"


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
            merged_prefs = merge_ui_prefs(user.ui_prefs, body.ui_prefs, datetime.now(timezone.utc))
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
