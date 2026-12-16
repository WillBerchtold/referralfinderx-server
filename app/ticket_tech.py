"""The short technical details note a new ticket carries.

The app reads a few values in the browser when a clinic user sends a new
ticket -- browser and OS, screen and window size, pixel ratio, the app's
appearance and navigation settings, the page path and the app version -- and
shows them in the form before send. They arrive here as outside text: `clean`
keeps only the allowlisted keys, each with its type, cap or range, and drops
everything else, key by key, so a bad value never refuses the ticket. The
result is stored on `support_tickets.tech_details` (null when nothing is left)
and is never read as instructions.

The routes check the retained strings before saving them."""
from __future__ import annotations

import math
import re
from typing import Any

MAX_KEYS = 30  # more keys than this is not the app's note: nothing is kept

_SAFE = re.compile(r"^[A-Za-z0-9 ._()/:;,+-]+$")
_PATH = re.compile(r"^/[A-Za-z0-9._~/-]*$")

TEXT_CAPS = {"browser": 40, "os": 40, "app_version": 64}
INT_KEYS = ("screen_w", "screen_h", "window_w", "window_h")
INT_RANGE = (1, 20_000)
RATIO_RANGE = (0.1, 10.0)
CHOICES = {"appearance": ("dark", "light", "system"), "navigation": ("side", "top")}
PAGE_CAP = 120

KEYS = (*TEXT_CAPS, *INT_KEYS, "pixel_ratio", *CHOICES, "page")


def _text(value: Any, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or len(value) > cap or not _SAFE.match(value):
        return None
    return value


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            return None
        value = int(value)
    return value if INT_RANGE[0] <= value <= INT_RANGE[1] else None


def _ratio(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return round(float(value), 2) if RATIO_RANGE[0] <= value <= RATIO_RANGE[1] else None


def _page(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.split("?", 1)[0].split("#", 1)[0]
    if not value or len(value) > PAGE_CAP or not _PATH.match(value):
        return None
    return value


def clean(raw: Any) -> dict | None:
    """The allowlisted keys of `raw` whose values pass their rule; None when none do."""
    if not isinstance(raw, dict) or len(raw) > MAX_KEYS:
        return None
    out: dict = {}
    for key, cap in TEXT_CAPS.items():
        v = _text(raw.get(key), cap)
        if v is not None:
            out[key] = v
    for key in INT_KEYS:
        v = _int(raw.get(key))
        if v is not None:
            out[key] = v
    ratio = _ratio(raw.get("pixel_ratio"))
    if ratio is not None:
        out["pixel_ratio"] = ratio
    for key, allowed in CHOICES.items():
        v = raw.get(key)
        if isinstance(v, str) and v in allowed:
            out[key] = v
    page = _page(raw.get("page"))
    if page is not None:
        out["page"] = page
    return out or None
