"""How PATCH /me saves a person's interface preferences: key by key over what is stored (app/main.py `update_me`)."""
from datetime import datetime, timezone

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


def merge_ui_prefs(stored, incoming: dict, now: datetime) -> dict:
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
