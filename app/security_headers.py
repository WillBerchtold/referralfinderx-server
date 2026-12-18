"""The security headers every response carries, and the host check that sits with them.

app/main.py builds the header set and the host list once, at import (`header_set`, `allowed_hosts`), and passes them
to `apply` (its `security_headers` middleware) and to `PreflightSecurityHeaders` (the layer outside CORS).
"""
import logging
import os

from fastapi.responses import JSONResponse

# The name these lines have always carried, so a log filter on it keeps matching.
logger = logging.getLogger("app.main")

# Two policies, because the loose one only ever existed to accommodate Swagger
# UI: FastAPI's docs page loads its assets from jsdelivr and bootstraps them
# with an inline <script> it gives no way to customize away from. With the docs
# off, none of that is needed and the API -- pure JSON in every other response --
# can say 'none' and mean it. Keeping the allowances for a page that no longer
# exists would be carrying 'unsafe-inline' in production for nobody's benefit.
CSP_STRICT = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

CSP_WITH_DOCS = (
    "default-src 'none'; "
    "script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
    "style-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
    "img-src 'self' https://fastapi.tiangolo.com data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)


def header_set(csp: str) -> dict[str, str]:
    """Every response's security headers, in one place: `apply` sets them on every
    answer that passes through the app, and `PreflightSecurityHeaders` (outside CORS) fills them
    in on the answers CORS makes itself (a preflight), so the two can never drift apart."""
    return {
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
        "Content-Security-Policy": csp,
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


def raw_headers(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    """`headers` as the lower-cased byte pairs an ASGI message carries."""
    return [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]


def allowed_hosts() -> frozenset[str]:
    """The host names this API answers to (API_ALLOWED_HOSTS, comma-separated; unset
    = every host). Set it to the API's public name so the hosting platform's own
    address for the service cannot be used to go around the CDN's rules. The
    refusal is a plain 404, inside security_headers so it carries the same
    headers as any answer. /health is exempt: the host's health check calls the
    instance directly, not by its public name."""
    return frozenset(
        h.strip().lower() for h in os.environ.get("API_ALLOWED_HOSTS", "").split(",") if h.strip()
    )


def request_host(request) -> str:
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):  # [v6]:port
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


async def apply(request, call_next, headers: dict[str, str], hosts: frozenset[str]):
    """Every response's security headers -- plus the one top-level backstop
    for an exception nothing else caught.

    This is the outermost of app/main.py's own `@app.middleware`
    layers (just inside GZip and CORS), so it is the last point any exception passes
    through before it would otherwise reach Starlette's own
    `ServerErrorMiddleware` -- a layer registered outside every middleware in
    that file, whose bare 500 carries none of the headers below and none of
    the CORS headers either. An unhandled exception there (for example a
    `ValueError` from psycopg2 refusing a NUL byte client-side, which
    `db_error_guard` does not catch and `reject_null_bytes` now prevents)
    would reach the browser as an opaque, header-less 500, logged three times
    over by three different layers each re-raising it. One `logger.exception`
    call here, and one JSON body, replace all of that: whatever escapes every route, every `@app.exception_handler` and
    every inner middleware is logged exactly once and answered exactly once,
    with the same headers a normal response gets.
    """
    if hosts and request.url.path != "/health" and request_host(request) not in hosts:
        response = JSONResponse({"detail": "Not Found"}, status_code=404)
        response.headers.update(headers)
        return response
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled exception")
        response = JSONResponse({"detail": "Something went wrong. Try again."}, status_code=500)
    response.headers.update(headers)
    return response


class PreflightSecurityHeaders:
    """CORS answers a preflight (`OPTIONS` with Access-Control-Request-Method)
    itself, allowed or refused, so it never reaches `security_headers` and would
    go out with none of them. Plain ASGI, registered right
    after CORS so it sits outside it and CORS stays the outermost of the header-setting
    layers: it adds each of the security headers that a response lacks and leaves every other
    header, the status and the body alone. A normal answer already has them all (from
    `security_headers`), so nothing is doubled."""

    def __init__(self, app, raw: list[tuple[bytes, bytes]]):
        self.app = app
        self.raw = raw

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def fill(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                missing = [(k, v) for k, v in self.raw if k not in present]
                if missing:
                    message = {**message, "headers": headers + missing}
            await send(message)

        await self.app(scope, receive, fill)
