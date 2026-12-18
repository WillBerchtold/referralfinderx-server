"""What the API process checks and sets up as it starts (app/main.py calls each one once, at import).

- `refuse_test_only_settings`: a production start refuses the two settings that exist for tests only.
- `configure_app_logging`: the `app.*` loggers write their INFO lines to stderr.
- `AccessLogNoQueryFilter`: uvicorn's access log keeps the path and drops the query string.
"""
import logging

from . import turnstile
from .app_env import is_production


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


def configure_app_logging() -> None:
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
        handler._rfx_app_handler = True  # type: ignore[attr-defined]
        app_logger.addHandler(handler)


class AccessLogNoQueryFilter(logging.Filter):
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
