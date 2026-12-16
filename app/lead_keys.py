"""The three lead keys a change request may carry, and their validators.

`group_name`, `group_website` and `same_group_office_id` say where the engine should look. They are never
office fields: not in `STATIC_FIELDS`, not in `_affected`, not in `job.fields`, and approve
never writes one to an office. They are added to `RESERVED_PAYLOAD_KEYS` only, so no scan reads one as an insurance
plan. Every refusal is a 422 that names the key and never echoes the value.

One rule for one value: every website a clinic sends on a request that may file a check
(`update`/`add_office` `website`, `locations[i].website`, `group_website`) is normalized the same way here
(`clean_website`): with no scheme typed, `https://` is put in front, then `clean_url` runs. A value that still fails is
a 422 naming the field, and the stored payload holds the normalized value, so approve never saves scheme-less text.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import link_scheme, markup_guard, phi_guard, reserved_read
from .models import Office

LEAD_KEYS = frozenset({"group_name", "group_website", "same_group_office_id"})

GROUP_NAME_MIN = 2
GROUP_NAME_MAX = 120
URL_MAX = 300

# The kinds of request that may carry a lead key: the ones that file a check job.
LEAD_KINDS = frozenset({"update", "add_office", "add_offices"})
# The kinds that have a payload of their own shape and never carry one.
_REFUSED_KINDS = frozenset({"bulk_update", "close_office", "reopen_office"})

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_BAD_CHARS = re.compile(r"[\x00-\x20\x7f<>\"'`\\]")


def _refuse(message: str) -> HTTPException:
    return HTTPException(422, message)


def _clean_text(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise _refuse(f"{key} must be text")
    text = value.strip()
    if not (GROUP_NAME_MIN <= len(text) <= GROUP_NAME_MAX):
        raise _refuse(f"{key} must be {GROUP_NAME_MIN} to {GROUP_NAME_MAX} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise _refuse(f"{key} must be plain text")
    return text


def clean_url(key: str, value: object) -> str:
    """An http(s) web address with a host, no credentials, at most 300 characters. Returns it trimmed."""
    if not isinstance(value, str):
        raise _refuse(f"{key} must be a web address")
    url = value.strip()
    link_scheme.check(key, value)   # the one link rule first (app/link_scheme.py); the same 422 words as below
    bad = _refuse(f"{key} {link_scheme.MESSAGE}")
    if not url or len(url) > URL_MAX or _BAD_CHARS.search(url):
        raise bad
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise bad from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise bad
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise bad
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise bad from None
    labels = ascii_host.rstrip(".").split(".")
    if len(labels) < 2 or len(ascii_host) > 253 or not all(_HOST_LABEL.match(label) for label in labels):
        raise bad
    return url


# A scheme typed in front of the address: `name:` not followed by a digit (`example.org:8080` is a host and a port).
_TYPED_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:(?!\d)", re.IGNORECASE)


def with_scheme(value: str) -> str:
    """The address with `https://` in front when no scheme was typed (`harbor.example/x` reads
    `https://harbor.example/x`); anything that names a scheme (`http://`, `javascript:`, `ftp://`) is left as typed, so
    `clean_url` judges it."""
    url = value.strip()
    if not url or "://" in url or _TYPED_SCHEME.match(url):
        return url
    return "https://" + url


def clean_website(key: str, value: object) -> str:
    """One rule for every website a clinic sends: `https://` when no scheme was typed, then `clean_url`."""
    if not isinstance(value, str):
        return clean_url(key, value)
    return clean_url(key, with_scheme(value))


def validate_lead_keys(payload: dict, change_type: str) -> None:
    """Shape checks before any database work; writes the trimmed text back so the stored payload is clean.

    A key on a kind that never carries one is a 422. The guards run on the cleaned value too (`phi_guard` and the
    markup guard), so nothing patient-shaped or tag-shaped rides in one of these keys."""
    present = [key for key in payload if key in LEAD_KEYS]
    if present and change_type in _REFUSED_KINDS:
        raise _refuse(f"{present[0]} is not accepted on this kind of request")
    if "group_name" in payload:
        payload["group_name"] = _clean_text("group_name", payload["group_name"])
    if "group_website" in payload:
        payload["group_website"] = clean_website("group_website", payload["group_website"])
    # The office's own website on a request that files a check. Blank stays blank (an update clears the site, an
    # add has none); anything else is normalized or refused, so approve never saves scheme-less text.
    if change_type in LEAD_KINDS and isinstance(payload.get("website"), str) and payload["website"].strip():
        payload["website"] = clean_website("website", payload["website"])
    elif isinstance(payload.get("website"), str):
        # A kind that files no check (a bulk update): its website is stored as sent, so it gets the one link rule
        # (a non-web scheme is a 422 naming the field, on every kind).
        link_scheme.check("website", payload["website"])
    if "same_group_office_id" in payload:
        pick = payload["same_group_office_id"]
        if isinstance(pick, bool) or not isinstance(pick, int) or pick < 1:
            raise _refuse("same_group_office_id must be an office id")
    for key in ("group_name", "group_website"):
        if key in payload:
            phi_guard.check_text(f"payload.{key}", payload[key], rules=phi_guard.PAYLOAD_RULES[key])
            markup_guard.check_payload_entry(key, payload[key])
    if change_type == "add_offices":
        sites = payload.get("locations")
        for i, entry in enumerate(sites if isinstance(sites, list) else []):
            if isinstance(entry, dict) and "website" in entry:
                entry["website"] = clean_website(f"locations.{i}.website", entry["website"])


def validate_changed_lead_keys(payload: dict, before: dict, change_type: str) -> dict:
    """At approve, a correction is held to the submit rules for the
    website and lead keys it CHANGED (and each site website it changed), never for a value it left as filed. A
    request filed under an older, looser website rule is then still approvable with a phone
    correction; what was filed is judged by the rules it was filed under. Writes the cleaned values back into
    `payload` and returns the changed keys it checked (the caller re-checks a changed `same_group_office_id`)."""
    before = before if isinstance(before, dict) else {}
    sub = {k: payload[k] for k in ("website", *sorted(LEAD_KEYS)) if k in payload and payload[k] != before.get(k)}
    changed_sites: list[int] = []
    sites = payload.get("locations") if change_type == "add_offices" else None
    if isinstance(sites, list):
        old_sites = before.get("locations") if isinstance(before.get("locations"), list) else []
        shaped = []
        for i, entry in enumerate(sites):
            old = old_sites[i] if i < len(old_sites) and isinstance(old_sites[i], dict) else {}
            if isinstance(entry, dict) and "website" in entry and entry["website"] != old.get("website"):
                shaped.append({"website": entry["website"]})
                changed_sites.append(i)
            else:
                shaped.append({})
        if changed_sites:
            sub["locations"] = shaped
    validate_lead_keys(sub, change_type)
    for key, value in sub.items():
        if key != "locations":
            payload[key] = value
    for i in changed_sites:
        payload["locations"][i]["website"] = sub["locations"][i]["website"]
    return {k: v for k, v in sub.items() if k != "locations"}


def check_same_group_office(db: Session, org_id: str, payload: dict, own_office_id: int | None = None) -> None:
    """The picked office is one of the clinic's own, and not the office being changed, else 422."""
    if "same_group_office_id" not in payload:
        return
    pick = payload["same_group_office_id"]
    found = (
        db.query(Office.id)
        .filter(Office.id == pick, Office.org_id == org_id, reserved_read.shown(org_id))
        .first()
    )
    if found is None or (own_office_id is not None and pick == own_office_id):
        raise _refuse("same_group_office_id must be another office of this clinic")
