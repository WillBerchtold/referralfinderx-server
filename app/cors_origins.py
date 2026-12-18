"""The web-app origins the API's CORS layer admits (app/main.py reads the list once, at import).

Known web app origins only: FRONTEND_URL, plus every origin in CORS_ORIGINS
(comma-separated, for example the app and the public website). Everyone else
is refused. Never list a host name nobody owns: anyone could register it and
then call the API from a browser. The local dev server's origin is listed
only off a production server (`app/app_env.py`), so production never admits
a page served from someone's own machine. With nothing set, the list is the
local dev origin alone. Read at import, like FRONTEND_URL.
"""
import os
import re

from .app_env import is_production

LOCAL_DEV_ORIGIN = "http://localhost:5173"


def configured_origins() -> list[str]:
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


def allowed_origins() -> list[str]:
    candidates = [os.environ.get("FRONTEND_URL", "").rstrip("/"), *configured_origins()]
    if not is_production():
        candidates.append(LOCAL_DEV_ORIGIN)
    return list(dict.fromkeys(origin for origin in candidates if origin))
