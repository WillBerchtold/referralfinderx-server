"""Three request guards app/main.py wraps as middleware: database errors, body size, and NUL bytes.

Each one is a plain coroutine `(request, call_next, ...) -> response`. The middleware that calls it, and the order
the layers nest in, stay in app/main.py, which also holds the body ceiling (`_MAX_BODY_BYTES`) and passes it in.
"""
import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# The name these lines have always carried, so a log filter on it keeps matching.
logger = logging.getLogger("app.main")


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
    early (see app/main.py's note on CORS/middleware ordering) so the
    security-header and CORS middlewares still see this as an ordinary
    response and decorate it the same as any other.

    Every route that catches its own expected `IntegrityError` (users.py,
    app/main.py's own `/me`) does so locally, before it would ever reach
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
            logger.warning("Foreign key refused a change (pgcode=%s); answered 409",
                           exc.orig.pgcode)  # type: ignore[attr-defined]  # checked just above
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


async def body_size_limit(request: Request, call_next, max_body_bytes: int):
    """Refuse a body whose declared Content-Length is over `max_body_bytes`, before it is read.
    app/main.py's `body_size_limit` middleware describes the whole cap."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_body_bytes:
                return JSONResponse({"detail": "Request body is too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)
    return await call_next(request)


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


async def reject_null_bytes(request: Request, call_next, max_body_bytes: int):
    """Refuse a request whose path, query string or body carries a NUL byte.

    The path and raw query are checked unconditionally against the ASGI
    scope's own undecoded bytes (`raw_path`, `query_string`) -- cheap, and
    already fully buffered by the server before this ever runs. The body is
    only read up to `max_body_bytes`: a request already too large is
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
    `max_body_bytes + 1` bytes are read off the ASGI stream directly (never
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
        if size is not None and 0 < size <= max_body_bytes:
            body = await request.body()
            if b"\x00" in body or b"\\u0000" in body.lower():
                return _null_refusal(request)
    else:
        chunks: list[bytes] = []
        total = 0
        ceiling = max_body_bytes + 1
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
