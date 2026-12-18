"""Offices on the map from their street addresses (docs/map.md, "Where the points come from").

A Master turns the map on in Master settings (`switch`). From then on this module's pass places the clinic's open
offices from their street addresses, with the U.S. Census Bureau's public geocoder (its batch form), and keeps them
placed as offices are loaded, added and changed:

1. `reconcile` gives every open office of the clinic one `office_points` row and keeps it in step with the office's
   address. An office that already has a point and no row got it from a directory source (`directory`). A changed
   address clears a Census point and asks again; a directory source's or a person's point stays. An address that
   cannot be sent (no street, a PO box, a street line that cannot be read as a street, no state, neither a known
   town nor a ZIP) is not placed, with its reason.
2. `claim` marks up to `batch_size()` waiting rows as this pass's own (`claim`, `claimed_until`), in a short
   transaction of its own, so two server processes never send the same row twice. A claim that outlives its time
   (the server stopped in the middle) is taken again by a later pass.
3. `send` posts one CSV file to the geocoder, outside any transaction and any request a person waits on. Each line
   holds ONLY a row number (1, 2, 3, ... in this file, never an office's id), the street as read by
   app/street_line.py (house number through the street's type or route number: nothing before, nothing after), the
   town only when it is a known town of the state, the state and the ZIP (`address_of`). Built only from parts
   that are recognized, so an office's name, a doctor, a phone, the clinic's name or a note typed into the street or
   town field is never sent.
4. `judge` keeps a point only when it is believable: one match (`Match`, never `Tie`), in the same state, and the
   same ZIP or the same town; a near match (`Non_Exact`) only with the same ZIP. Anything else stays without a point, counted with its reason. Never a made-up point,
   never the town's center.
5. `record` writes the answers, each only if the row is still this pass's claim for the same address. A timeout, a
   refusal, a page that is not rows, or rows missing from the answer leave those offices waiting, to be asked
   again after a growing wait (one minute, doubling, at most six hours), never sooner than the service's own
   Retry-After. The clinic's `map_lookups` row says what went wrong and when the next try is.

The pass runs inside the API process (started with the app in app/main.py), every `INTERVAL_SECONDS`, on a worker
thread. `ADDRESS_LOOKUPS=0` turns every outside lookup off for the whole server (the map still turns on, and offices
keep the points a directory source gave them). Logger `app.map_places`: counts only, never an address.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import audit
from .list_import import US_STATE_CODES
from .models import ChangeRequest, MapLookup, Office, OfficePoint, Organization, Role, Town, User
from .street_line import street_of

logger = logging.getLogger("app.map_places")

# ── Settings ────────────────────────────────────────────────────────────────────────────────────────────────────

ENV_SWITCH = "ADDRESS_LOOKUPS"
#: The geocoder's batch address form (https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html).
DEFAULT_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
#: The address data the geocoder matches against: the current public address ranges.
DEFAULT_BENCHMARK = "Public_AR_Current"
#: The geocoder takes at most 10,000 addresses a file. A smaller file comes back sooner and is gentler.
MAX_BATCH = 10_000
DEFAULT_BATCH = 1_000
#: How long one file may take to come back (seconds). A file of 10,000 can take several minutes.
DEFAULT_TIMEOUT = 300.0
INTERVAL_SECONDS = 15.0
INITIAL_DELAY_SECONDS = 20.0
#: Growing waits after a failure: one minute, doubling, at most six hours; a Retry-After of up to a day is obeyed.
FIRST_WAIT = timedelta(minutes=1)
LONGEST_WAIT = timedelta(hours=6)
LONGEST_RETRY_AFTER = timedelta(days=1)
#: The plain client name the geocoder sees.
USER_AGENT = "open-referral-directory-address-lookup/1.0"

AUDIT_EVENT = "organization.map_switched"

# Why an office has no point, in the words the page shows.
REASONS = {
    "no_street": "No street address",
    "po_box": "A PO box, not a street address",
    "no_state": "No state",
    "no_town": "No town or ZIP",
    "no_match": "The Census Bureau did not find this address",
    "tie": "The address matches more than one place",
    "disagrees": "The Census Bureau's closest match is in another town or state",
    "zip_differs": "The Census Bureau's closest match has a different ZIP code",
    "removed": "Taken off the map by hand",
    "unreadable": "We could not read this as a street address",
}
# A person's point whose office's address changed since it was placed: listed once, apart from the reasons.
CHECK_LABEL = "Address changed: check its place"
# Reasons a person may still place the office for (every one: a person can always put the pin where it belongs).
# Only a Census answer in the same state is ever offered as a suggestion.
# What went wrong with the last file, in the words the page shows.
PROBLEMS = {
    "unreachable": "The U.S. Census Bureau's address service did not answer.",
    "busy": "The U.S. Census Bureau's address service asked us to wait.",
    "refused": "The U.S. Census Bureau's address service refused the request.",
    "bad_answer": "The U.S. Census Bureau's address service sent back something that was not an answer.",
    "partial": "The U.S. Census Bureau's address service answered only part of the last request.",
}


def allowed() -> bool:
    """Outside lookups are allowed unless ADDRESS_LOOKUPS is exactly "0" (read on each call)."""
    return os.environ.get(ENV_SWITCH) != "0"


def service_url() -> str:
    return (os.environ.get("ADDRESS_LOOKUP_URL") or "").strip() or DEFAULT_URL


def benchmark() -> str:
    return (os.environ.get("ADDRESS_LOOKUP_BENCHMARK") or "").strip() or DEFAULT_BENCHMARK


def batch_size() -> int:
    try:
        n = int(os.environ.get("ADDRESS_LOOKUP_BATCH") or DEFAULT_BATCH)
    except ValueError:
        n = DEFAULT_BATCH
    return max(1, min(MAX_BATCH, n))


def timeout_seconds() -> float:
    try:
        return max(5.0, float(os.environ.get("ADDRESS_LOOKUP_TIMEOUT") or DEFAULT_TIMEOUT))
    except ValueError:
        return DEFAULT_TIMEOUT


def lease() -> timedelta:
    """How long a claim holds: longer than a file can take, so a live pass never loses its rows to another."""
    return timedelta(seconds=2 * timeout_seconds() + 60)


def _now(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite gives a stored time back without its zone; every time here is UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ── The address as it is sent ───────────────────────────────────────────────────────────────────────────────────

_UNIT_WORDS = r"(?:suite|ste|unit|apt|apartment|room|rm|floor|fl|flr|bldg|building|dept|department|office|ofc|#)"
# A unit at the end of the street: "100 Main St Suite 200", "100 Main St, Ste. B", "100 Main St #3".
_UNIT_TAIL = re.compile(r"[\s,]+" + _UNIT_WORDS + r"\.?\s*#?\s*[\w-]*\s*$", re.I)
# "100 Main St 2nd Floor", "100 Main St, Floor 3".
_FLOOR_TAIL = re.compile(r"[\s,]+\d+(?:st|nd|rd|th)\s+(?:floor|fl|flr)\.?\s*$", re.I)
# A part of the line that is a unit alone: "Suite 200", "#4", "2nd Floor".
_UNIT_PART = re.compile(r"^(?:" + _UNIT_WORDS + r"\.?\s*#?\s*[\w-]*|\d+(?:st|nd|rd|th)\s+(?:floor|fl|flr)\.?)$",
                        re.I)
_PO_BOX = re.compile(r"\b(?:p\.?\s*o\.?\s*box|post\s+office\s+box|p\.?\s*o\.?\s*b\.?\s*\d|box\s+\d+\s*$)", re.I)
_STATE_TAIL = re.compile(r",\s*([A-Za-z]{2})\s*$")
_SPACES = re.compile(r"\s+")


def street_without_unit(line: str) -> str:
    """The street line with its suite, unit, room or floor taken off. A line of several parts keeps the part that
    starts with a house number ("Suite 4, 100 Main St" -> "100 Main St")."""
    text = _SPACES.sub(" ", (line or "").replace("\n", ", ")).strip(" ,")
    if not text:
        return ""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    parts = [p for p in parts if not _UNIT_PART.match(p)]
    if not parts:
        return ""
    numbered = [p for p in parts if p[:1].isdigit()]
    street = numbered[0] if numbered else parts[0]
    for _ in range(3):
        trimmed = _UNIT_TAIL.sub("", _FLOOR_TAIL.sub("", street)).strip(" ,")
        if trimmed == street or not trimmed:
            break
        street = trimmed
    return street


@dataclass(frozen=True)
class Address:
    """The four parts that are sent, and nothing else. `unsent` says why the street line as typed gave no street
    ("po_box", "unreadable"; '' when it gave one or was blank); it is never sent."""
    street: str
    town: str
    state: str
    zip: str
    unsent: str = field(default="", compare=False)

    def key(self) -> str:
        """A hash of the address as sent: it tells a changed address apart without keeping the address."""
        raw = "|".join(p.casefold() for p in (self.street, self.town, self.state, self.zip))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]

    def problem(self) -> str:
        """Why this address cannot be sent ('' when it can)."""
        if not self.street:
            return self.unsent or "no_street"
        if self.state not in US_STATE_CODES:
            return "no_state"
        if not self.town and not self.zip:
            return "no_town"
        return ""


def _known_town(name: str, state: str) -> bool:
    """Whether `name` is a town (or another name of a town) of `state` in the geography reference."""
    from . import geo_names
    return bool(name) and geo_names.resolve(name, state).status != "none"


def address_of(street: str, location: str, postal_code: str, town_name: Optional[str],
               town_state: Optional[str]) -> Address:
    """An office's address as it would be sent: only what can be read as an address, built from parts that are
    recognized, so a name typed into a field is never sent:

    - the street, read by app/street_line.py: from the house number through the street's type, direction or route
      number, nothing before or after (no names, notes, suites or floors); '' when nothing reads as a street;
    - the town, only when it is a known town of the state (app/geo_names.py): as the office shows it, without a
      ", ST" tail, else the linked town's name; otherwise none, and the ZIP alone places the street. The town as
      shown comes first: a linked Census town's own name can differ from the one the post office uses ("Urban
      Honolulu", "Boise City", "Nashville-Davidson"), and the geocoder knows the latter;
    - the state (the linked town's, or that tail) and the five-digit ZIP.

    The office's stored address is never changed."""
    typed = (location or "").strip()
    tail = _STATE_TAIL.search(typed)
    state = (town_state or "").strip().upper()
    if not state and tail and tail.group(1).upper() in US_STATE_CODES:
        state = tail.group(1).upper()
    town = ""
    for name in ((_STATE_TAIL.sub("", typed).strip() if tail else typed), (town_name or "").strip()):
        name = _SPACES.sub(" ", name)
        if name and state in US_STATE_CODES and _known_town(name, state):
            town = name
            break
    zip5 = (postal_code or "").strip()[:5]
    if not re.fullmatch(r"[0-9]{5}", zip5):
        zip5 = ""
    raw = (street or "").strip()
    sent = street_of(raw)
    unsent = "" if sent or not raw else ("po_box" if _PO_BOX.search(raw) else "unreadable")
    return Address(street=sent, town=town, state=state, zip=zip5, unsent=unsent)


def _office_addresses(db: Session, org_id: str, ids: Optional[list[int]] = None) -> dict[int, tuple[Address, bool]]:
    """{office id: (its address, whether it has a point)} for the organization's open offices."""
    q = (db.query(Office.id, Office.address_line, Office.location, Office.postal_code, Office.lat,
                  Town.name, Town.state)
         .outerjoin(Town, Town.id == Office.town_id)
         .filter(Office.org_id == org_id, Office.is_closed.is_(False)))
    if ids is not None:
        q = q.filter(Office.id.in_(ids or [-1]))
    return {r[0]: (address_of(r[1], r[2], r[3], r[5], r[6]), r[4] is not None) for r in q}


# ── 1. Every open office has a row, in step with its address ────────────────────────────────────────────────────


def _set_point(db: Session, org_id: str, office_id: int, lat: Optional[float], lon: Optional[float]) -> None:
    """The office's point, written without moving its `updated_at`: a point is not a person's edit."""
    db.execute(update(Office).where(Office.id == office_id, Office.org_id == org_id)
               .values(lat=lat, lon=lon, updated_at=Office.updated_at))


def reconcile(db: Session, org_id: str, now: Optional[datetime] = None) -> dict:
    """Give each open office of `org_id` a row and keep it in step with the office (see the module's step 1).
    Commits. Returns counts of what changed."""
    now = _now(now)
    offices = _office_addresses(db, org_id)
    rows = {p.office_id: p for p in db.query(OfficePoint).filter(OfficePoint.org_id == org_id)}
    counts = {"added": 0, "changed": 0, "cleared": 0}
    for office_id, (address, has_point) in offices.items():
        key, problem = address.key(), address.problem()
        row = rows.get(office_id)
        if row is None:
            if has_point:
                row = OfficePoint(office_id=office_id, org_id=org_id, status="placed", source="directory")
            elif problem:
                row = OfficePoint(office_id=office_id, org_id=org_id, status="unplaced", reason=problem)
            else:
                row = OfficePoint(office_id=office_id, org_id=org_id, status="waiting")
            row.address_key, row.attempts, row.updated_at = key, 0, now
            db.add(row)
            counts["added"] += 1
            continue
        if row.address_key != key:
            counts["changed"] += 1
            if row.source in ("directory", "person") and has_point:
                row.address_key, row.updated_at = key, now  # a better point stays where it is
                row.undo_state = None  # a change made at the old address is not undone at the new one
                if row.source == "person":
                    row.check_place = True  # listed once: "Address changed: check its place"
                continue
            if row.source == "census" and has_point:
                _set_point(db, org_id, office_id, None, None)
                counts["cleared"] += 1
            _ask_again(row, key, problem, now)
            continue
        if row.status == "placed" and not has_point:
            # Someone took the point away: ask again (or say why not).
            _ask_again(row, key, problem, now)
            counts["changed"] += 1
        elif row.status != "placed" and has_point:
            # A directory source placed it since (a seed): its point is better than an answer still to come.
            row.status, row.source, row.reason = "placed", "directory", ""
            row.claim = row.claimed_until = None
            row.updated_at = now
            counts["changed"] += 1
    try:
        db.commit()
    except IntegrityError:  # another process added the same rows first; the next pass reads them
        db.rollback()
    return counts


def _ask_again(row: OfficePoint, key: str, problem: str, now: datetime) -> None:
    _clear_suggestion(row)
    row.check_place = False
    row.undo_state = None  # a person's last change was to the old address: nothing to undo now
    row.address_key, row.source = key, ""
    row.status, row.reason = ("unplaced", problem) if problem else ("waiting", "")
    row.attempts, row.next_try_at = 0, None
    row.claim = row.claimed_until = None
    row.updated_at = now


# ── 2. Claim a batch ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Claim:
    token: str
    org_id: str
    # The rows of the file, in order: (office id, address key, address). Line n of the file is rows[n - 1].
    rows: list[tuple[int, str, Address]] = field(default_factory=list)


def claim(db: Session, org_id: str, now: Optional[datetime] = None, limit: Optional[int] = None) -> Claim:
    """Mark up to `limit` waiting rows of `org_id` that are due as this pass's own. The mark is one conditional
    UPDATE, committed before anything is sent: a row another process holds is skipped, so no row goes out twice
    while its claim holds. Rows whose office changed since are let go."""
    now = _now(now)
    limit = limit or batch_size()
    free = or_(OfficePoint.claim.is_(None), OfficePoint.claimed_until < now)
    due = or_(OfficePoint.next_try_at.is_(None), OfficePoint.next_try_at <= now)
    ids = [i for (i,) in db.query(OfficePoint.office_id).filter(
        OfficePoint.org_id == org_id, OfficePoint.status == "waiting", free, due)
        .order_by(OfficePoint.office_id).limit(limit)]
    token = uuid.uuid4().hex
    result = Claim(token=token, org_id=org_id)
    if not ids:
        db.rollback()
        return result
    db.execute(update(OfficePoint).where(OfficePoint.office_id.in_(ids), OfficePoint.org_id == org_id,
                                         OfficePoint.status == "waiting", free)
               .values(claim=token, claimed_until=now + lease()))
    db.commit()
    mine = {p.office_id: p.address_key for p in db.query(OfficePoint).filter(OfficePoint.claim == token)}
    offices = _office_addresses(db, org_id, sorted(mine))
    stale = []
    for office_id in sorted(mine):
        address, has_point = offices.get(office_id, (None, False))
        if address is None or has_point or address.key() != mine[office_id] or address.problem():
            stale.append(office_id)  # closed, placed or changed since: the next reconcile sees to it
            continue
        result.rows.append((office_id, mine[office_id], address))
    if stale:
        db.execute(update(OfficePoint).where(OfficePoint.claim == token, OfficePoint.office_id.in_(stale))
                   .values(claim=None, claimed_until=None))
    db.commit()
    return result


# ── 3. Send ─────────────────────────────────────────────────────────────────────────────────────────────────────


class LookupFailed(Exception):
    """The file did not come back as rows. `kind` is one of `PROBLEMS`; `retry_after` the service's own wait."""

    def __init__(self, kind: str, retry_after: Optional[timedelta] = None):
        super().__init__(kind)
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class Answer:
    """One line of the geocoder's answer."""
    status: str  # "Match", "No_Match" or "Tie"
    matched: str = ""  # "STREET, TOWN, ST, ZIP"
    exact: bool = False  # "Exact", not "Non_Exact"
    lat: Optional[float] = None
    lon: Optional[float] = None


#: (url, form fields, file bytes, headers, timeout) -> (status code, headers, body text).
Transport = Callable[[str, dict, bytes, dict, float], tuple[int, dict, str]]


def _httpx_transport(url: str, data: dict, file_bytes: bytes, headers: dict, timeout: float):
    import httpx

    try:
        resp = httpx.post(url, data=data, files={"addressFile": ("addresses.csv", file_bytes, "text/csv")},
                          headers=headers, timeout=httpx.Timeout(timeout, connect=15.0), follow_redirects=False)
    except httpx.TimeoutException as exc:
        raise LookupFailed("unreachable") from exc
    except httpx.HTTPError as exc:
        raise LookupFailed("unreachable") from exc
    return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, resp.text


def address_file(rows: list[tuple[int, str, Address]]) -> bytes:
    """The CSV file that is sent: row number, street, town, state, ZIP. Nothing else."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for n, (_office_id, _key, a) in enumerate(rows, start=1):
        writer.writerow([n, a.street, a.town, a.state, a.zip])
    return out.getvalue().encode("utf-8")


def retry_after(value: Optional[str], now: Optional[datetime] = None) -> Optional[timedelta]:
    """A Retry-After header (seconds, or an HTTP date) as a wait, at most a day. None when absent or unreadable."""
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        wait = timedelta(seconds=int(raw))
    else:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        wait = _aware(when) - _now(now)
    return max(timedelta(0), min(wait, LONGEST_RETRY_AFTER))


def parse_answer(text: str) -> dict[int, Answer]:
    """{row number: answer} from the geocoder's CSV answer. A page of HTML, or a body with no answer line, raises
    `LookupFailed("bad_answer")`. A line that cannot be read is left out (its row is asked again)."""
    body = (text or "").lstrip("﻿").strip()
    if not body or body.startswith("<"):
        raise LookupFailed("bad_answer")
    answers: dict[int, Answer] = {}
    for row in csv.reader(io.StringIO(body)):
        if len(row) < 3 or not row[0].strip().isdigit():
            continue
        n, status = int(row[0].strip()), row[2].strip()
        if status in ("No_Match", "Tie"):
            answers[n] = Answer(status=status)
        elif status == "Match" and len(row) >= 6:
            try:
                lon_s, lat_s = row[5].split(",")
                lat, lon = float(lat_s), float(lon_s)
            except ValueError:
                continue
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            answers[n] = Answer(status="Match", matched=row[4].strip(), exact=row[3].strip() == "Exact",
                                lat=lat, lon=lon)
    if not answers:
        raise LookupFailed("bad_answer")
    return answers


def send(rows: list[tuple[int, str, Address]], transport: Optional[Transport] = None,
         now: Optional[datetime] = None) -> dict[int, Answer]:
    """Post one file and read the answer. Outside any transaction. Raises `LookupFailed`."""
    transport = transport or _httpx_transport
    status, headers, text = transport(service_url(), {"benchmark": benchmark()}, address_file(rows),
                                      {"User-Agent": USER_AGENT}, timeout_seconds())
    if status in (429, 503):
        raise LookupFailed("busy", retry_after(headers.get("retry-after"), now))
    if status >= 500:
        raise LookupFailed("unreachable", retry_after(headers.get("retry-after"), now))
    if status != 200:
        raise LookupFailed("refused", retry_after(headers.get("retry-after"), now))
    if "html" in (headers.get("content-type") or "").lower():
        raise LookupFailed("bad_answer")
    return parse_answer(text)


# ── 4. Judge ────────────────────────────────────────────────────────────────────────────────────────────────────


def _fold_town(name: str) -> str:
    text = re.sub(r"[^a-z0-9 ]", " ", (name or "").casefold())
    text = re.sub(r"\bsaint\b", "st", text)
    text = re.sub(r"\bfort\b", "ft", text)
    text = re.sub(r"\bmount\b", "mt", text)
    return " ".join(text.split())


def judge(address: Address, answer: Answer) -> tuple[str, str]:
    """("placed", "") for a believable match, else ("unplaced", reason). Believable: one match, in the same state,
    and the same ZIP or the same town; a near match only with the same ZIP."""
    if answer.status == "Tie":
        return "unplaced", "tie"
    if answer.status != "Match" or answer.lat is None:
        return "unplaced", "no_match"
    parts = [p.strip() for p in answer.matched.split(",")]
    if len(parts) < 4:
        return "unplaced", "disagrees"
    town, state, zip5 = parts[-3], parts[-2].upper(), parts[-1][:5]
    if state != address.state:
        return "unplaced", "disagrees"
    same_zip = bool(address.zip) and zip5 == address.zip
    # Turned away in the same state: the ZIP differs when the office has one, else the town does.
    turned_away = ("unplaced", "zip_differs") if address.zip else ("unplaced", "disagrees")
    if not answer.exact:
        # A near match ("Non_Exact") may be another street of the same name elsewhere in the town (a test against
        # the real service put "24 Beacon St, Boston 02133" on a Beacon St 12 km away, in 02136): it is believed
        # only with the same ZIP.
        return ("placed", "") if same_zip else turned_away
    if same_zip or (address.town and _fold_town(town) == _fold_town(address.town)):
        return "placed", ""
    return turned_away


_KEEP_UPPER = re.compile(r"^(?:[NSEW]|NE|NW|SE|SW)$")


def _plain_case(words: str) -> str:
    """'630 W 5TH ST' -> '630 W 5th St': the service's capitals in the case an address is written in."""
    out = []
    for word in words.split():
        if _KEEP_UPPER.match(word):
            out.append(word)
        elif word[:1].isdigit():
            out.append(word.lower())
        else:
            out.append(word[:1].upper() + word[1:].lower())
    return " ".join(out)


def suggestion(address: Address, answer: Answer) -> Optional[tuple[str, float, float]]:
    """The Census Bureau's closest match as (address text, lat, lon) when it was turned away but lies in the
    office's own state: kept for a person to take, never a pin. None otherwise."""
    if answer.status != "Match" or answer.lat is None or answer.lon is None:
        return None
    parts = [p.strip() for p in answer.matched.split(",")]
    if len(parts) < 4 or parts[-2].upper() != address.state:
        return None
    if judge(address, answer)[0] == "placed":
        return None
    street, town, state, zip5 = ", ".join(parts[:-3]), parts[-3], parts[-2].upper(), parts[-1][:5]
    return f"{_plain_case(street)}, {_plain_case(town)}, {state} {zip5}".strip(), answer.lat, answer.lon


def _clear_suggestion(row: OfficePoint) -> None:
    row.suggest_address, row.suggest_lat, row.suggest_lon = "", None, None


# ── 5. Record ───────────────────────────────────────────────────────────────────────────────────────────────────


def _wait(attempts: int, asked: Optional[timedelta]) -> timedelta:
    grown = min(LONGEST_WAIT, FIRST_WAIT * (2 ** max(0, attempts - 1)))
    return max(grown, asked or timedelta(0))


def _lookup_row(db: Session, org_id: str) -> MapLookup:
    row = db.get(MapLookup, org_id)
    if row is None:
        row = MapLookup(org_id=org_id, lookups_on=False, problem="")
        db.add(row)
    return row


def _put_off(db: Session, c: Claim, office_ids: list[int], asked: Optional[timedelta], now: datetime) -> datetime:
    """Let the claim on `office_ids` go, each to be asked again after its growing wait. Returns the soonest try."""
    soonest = None
    for p in db.query(OfficePoint).filter(OfficePoint.claim == c.token, OfficePoint.office_id.in_(office_ids)):
        p.attempts = (p.attempts or 0) + 1
        p.next_try_at = now + _wait(p.attempts, asked)
        p.claim = p.claimed_until = None
        soonest = p.next_try_at if soonest is None else min(soonest, p.next_try_at)
    return soonest or now + _wait(1, asked)


def record(db: Session, c: Claim, answers: dict[int, Answer], now: Optional[datetime] = None) -> dict:
    """Write one file's answers, each only while the row is still this claim's, for the same address. Rows the
    answer left out wait to be asked again. Commits. Returns counts."""
    now = _now(now)
    counts = {"placed": 0, "unplaced": 0, "unanswered": 0}
    missing = []
    for n, (office_id, key, address) in enumerate(c.rows, start=1):
        answer = answers.get(n)
        if answer is None:
            missing.append(office_id)
            continue
        status, reason = judge(address, answer)
        near = suggestion(address, answer)
        values = {"status": status, "reason": reason, "source": "census" if status == "placed" else "",
                  "claim": None, "claimed_until": None, "attempts": 0, "next_try_at": None, "updated_at": now,
                  "suggest_address": near[0] if near else "", "suggest_lat": near[1] if near else None,
                  "suggest_lon": near[2] if near else None}
        done = db.execute(update(OfficePoint).where(
            OfficePoint.office_id == office_id, OfficePoint.org_id == c.org_id, OfficePoint.claim == c.token,
            OfficePoint.address_key == key).values(**values))
        if done.rowcount != 1:  # type: ignore[attr-defined]  # an UPDATE's CursorResult
            continue  # changed while it was out: the next reconcile asks again
        if status == "placed":
            _set_point(db, c.org_id, office_id, answer.lat, answer.lon)
        counts[status] += 1
    lookup = _lookup_row(db, c.org_id)
    lookup.last_sent_at = now
    if missing:
        counts["unanswered"] = len(missing)
        lookup.problem, lookup.retry_at = "partial", _put_off(db, c, missing, None, now)
    else:
        lookup.problem, lookup.retry_at = "", None
    db.commit()
    return counts


def record_failure(db: Session, c: Claim, failure: LookupFailed, now: Optional[datetime] = None) -> datetime:
    """The whole file failed: every row of it waits, and the clinic's row says why. Commits. Returns the next try."""
    now = _now(now)
    retry = _put_off(db, c, [r[0] for r in c.rows], failure.retry_after, now)
    lookup = _lookup_row(db, c.org_id)
    lookup.problem, lookup.retry_at, lookup.last_sent_at = failure.kind, retry, now
    db.commit()
    return retry


# ── The pass ────────────────────────────────────────────────────────────────────────────────────────────────────


def _on_orgs(db: Session) -> list[tuple[str, Optional[datetime]]]:
    """(organization id, its next try) for each organization whose map and lookups are both on."""
    rows = (db.query(MapLookup.org_id, MapLookup.retry_at)
            .join(Organization, Organization.id == MapLookup.org_id)
            .filter(MapLookup.lookups_on.is_(True), Organization.map_view.is_(True),
                    Organization.kind != "core")
            .order_by(MapLookup.org_id).all())
    db.rollback()
    return [(org_id, _aware(retry)) for org_id, retry in rows]


def place_org(db: Session, org_id: str, *, transport: Optional[Transport] = None,
              now: Optional[datetime] = None) -> dict:
    """Reconcile one organization and send at most one file for it. Returns counts (and the problem, if any)."""
    now = _now(now)
    counts = {"sent": 0, "placed": 0, "unplaced": 0, "unanswered": 0, "problem": ""}
    reconcile(db, org_id, now)
    c = claim(db, org_id, now)
    if not c.rows:
        return counts
    counts["sent"] = len(c.rows)
    try:
        answers = send(c.rows, transport, now)  # no transaction is open here
    except LookupFailed as failure:
        record_failure(db, c, failure, now)
        counts["problem"] = failure.kind
        counts["unanswered"] = len(c.rows)
        return counts
    counts.update(record(db, c, answers, now))
    return counts


def run_pass(db: Session, *, transport: Optional[Transport] = None, now: Optional[datetime] = None) -> dict:
    """One pass over every organization with the map and lookups on. Nothing is sent while `allowed()` is false or
    before an organization's own next try. An organization that fails is logged by type and skipped."""
    totals = {"orgs": 0, "sent": 0, "placed": 0, "unplaced": 0, "unanswered": 0, "failed": 0}
    if not allowed():
        return totals
    now = _now(now)
    for org_id, retry_at in _on_orgs(db):
        totals["orgs"] += 1
        try:
            if retry_at is not None and retry_at > now:
                reconcile(db, org_id, now)
                continue
            counts = place_org(db, org_id, transport=transport, now=now)
        except Exception as exc:  # never str(exc): it could carry a value
            db.rollback()
            totals["failed"] += 1
            logger.error("address lookups: a clinic's pass failed (%s)", type(exc).__name__)
            continue
        for k in ("sent", "placed", "unplaced", "unanswered"):
            totals[k] += counts[k]
        if counts["problem"] in ("busy", "unreachable"):
            break  # the service is down or asked to wait: the other clinics wait too
    return totals


def run_once() -> dict:
    from .db import SessionLocal

    db = SessionLocal()
    try:
        return run_pass(db)
    finally:
        db.close()


async def run_forever(interval_seconds: float = INTERVAL_SECONDS, *,
                      initial_delay_seconds: float = INITIAL_DELAY_SECONDS) -> None:
    """The loop the app starts: a pass on a worker thread, then a short sleep. Errors are logged by type."""
    await asyncio.sleep(max(0.0, initial_delay_seconds))
    while True:
        try:
            totals = await asyncio.to_thread(run_once)
            if totals["sent"] or totals["failed"]:
                logger.info("address lookups: clinics=%d sent=%d placed=%d not_placed=%d unanswered=%d failed=%d",
                            totals["orgs"], totals["sent"], totals["placed"], totals["unplaced"],
                            totals["unanswered"], totals["failed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("address lookups: a pass failed (%s)", type(exc).__name__)
        await asyncio.sleep(max(1.0, float(interval_seconds)))


# ── What the page reads, and the switch ─────────────────────────────────────────────────────────────────────────

MAX_LISTED = 200


def state(db: Session, org: Organization, user: Optional[User] = None) -> dict:
    """The Master settings map section: the switch, the counts, the offices that could not be placed (each with
    the Census Bureau's closest match as words, when it kept one) and the person-placed offices whose address
    changed since. Never a point's numbers: those are read one office at a time (`office_place`)."""
    lookup = db.get(MapLookup, org.id)
    lookups_on = bool(lookup and lookup.lookups_on)
    open_offices = db.query(Office.id).filter(Office.org_id == org.id, Office.is_closed.is_(False))
    total = open_offices.count()
    placed = db.query(Office.id).filter(Office.org_id == org.id, Office.is_closed.is_(False),
                                        Office.lat.isnot(None)).count()
    sources = {"census": 0, "directory": 0, "person": 0}
    for source, n in (db.query(OfficePoint.source, func.count(Office.id))
                      .join(Office, Office.id == OfficePoint.office_id)
                      .filter(OfficePoint.org_id == org.id, Office.is_closed.is_(False),
                              OfficePoint.status == "placed", Office.lat.isnot(None))
                      .group_by(OfficePoint.source)):
        if source in sources:
            sources[source] = int(n)
    unplaced_rows = (db.query(Office.id, Office.provider_name, Office.location, OfficePoint.reason,
                              OfficePoint.suggest_address)
                     .join(OfficePoint, OfficePoint.office_id == Office.id)
                     .filter(Office.org_id == org.id, Office.is_closed.is_(False), Office.lat.is_(None),
                             OfficePoint.status == "unplaced")
                     .order_by(OfficePoint.reason, Office.provider_name, Office.id).all())
    reasons: dict[str, dict] = {}
    for office_id, name, town, reason, near in unplaced_rows:
        group = reasons.setdefault(reason, {"reason": reason, "label": REASONS.get(reason, reason), "count": 0,
                                            "offices": []})
        group["count"] += 1
        if len(group["offices"]) < MAX_LISTED:
            group["offices"].append({"id": office_id, "name": name, "town": town or "",
                                     "suggestion": near or None})
    cannot = len(unplaced_rows)
    check_rows = (db.query(Office.id, Office.provider_name, Office.location)
                  .join(OfficePoint, OfficePoint.office_id == Office.id)
                  .filter(Office.org_id == org.id, Office.is_closed.is_(False), Office.lat.isnot(None),
                          OfficePoint.status == "placed", OfficePoint.check_place.is_(True))
                  .order_by(Office.provider_name, Office.id).all())
    problem = None
    if lookups_on and lookup is not None and lookup.problem:
        retry = _aware(lookup.retry_at)
        problem = {"kind": lookup.problem, "sentence": PROBLEMS.get(lookup.problem, ""),
                   "retry_at": retry.isoformat() if retry else None}
    return {
        "map_on": bool(org.map_view),
        "lookups_on": lookups_on,
        "lookups_allowed": allowed(),
        "offices": total,
        "placed": placed,
        "sources": sources,
        "waiting": max(0, total - placed - cannot) if lookups_on and allowed() else 0,
        "cannot_place": cannot,
        "reasons": sorted(reasons.values(), key=lambda g: (-g["count"], g["reason"])),
        "check": {"label": CHECK_LABEL, "count": len(check_rows),
                  "offices": [{"id": i, "name": n, "town": t or "", "suggestion": None}
                              for i, n, t in check_rows[:MAX_LISTED]]},
        "can_place": user is not None and may_place(db, user),
        "problem": problem,
    }


def switch(db: Session, user: User, on: bool, now: Optional[datetime] = None) -> None:
    """A Master turns the map, and the address lookups with it, on or off for their own clinic. One audit row in
    the clinic's Logs when anything changed. Commits."""
    now = _now(now)
    org = db.get(Organization, user.org_id)
    lookup = _lookup_row(db, org.id)
    was_map, was_lookups = bool(org.map_view), bool(lookup.lookups_on)
    if was_map == on and was_lookups == on:
        db.rollback()
        return
    org.map_view = on
    lookup.lookups_on = on
    lookup.switched_at, lookup.switched_by_id = now, user.id
    if on:
        lookup.problem, lookup.retry_at = "", None
    audit.record(db, user, AUDIT_EVENT, map_view=on, was=was_map, lookups=on, source="app")
    db.commit()


# ── A person places an office ───────────────────────────────────────────────────────────────────────────────────
#
# The people who may change an office's address directly (PATCH /offices/{id}: a steward and above) may place it
# by hand, take the Census Bureau's closest match, take it off the map, undo their last change, or keep a place
# whose address changed. Each change is an applied `direct_edit` in the office's history and an `office.edited`
# row in the Logs (field `place`), like any other direct edit. The point is the person's (`source` "person"): no
# later run moves it; when the address changes, the office is listed once as "Address changed: check its place".

PLACE_WORDS = {
    "person": "Placed on the map by hand",
    "suggestion": "Placed at the Census Bureau's closest match",
    "removed": "Taken off the map",
    "undone": "Put back as it was",
    "kept": "Kept its place after an address change",
}


class PlaceRefused(Exception):
    """A place change that cannot be made, in one plain sentence (the route answers 409)."""


def may_place(db: Session, user: User) -> bool:
    """The acting role of PATCH /offices/{id}, through the one chokepoint (teams' ceilings included)."""
    from . import teams_access
    return teams_access.role_at_least(db, user, Role.steward)


def _row_for(db: Session, office: Office) -> OfficePoint:
    row = db.get(OfficePoint, office.id)
    if row is not None and row.org_id == office.org_id:
        return row
    address = _office_addresses(db, office.org_id, [office.id]).get(office.id)
    key, problem = (address[0].key(), address[0].problem()) if address else ("", "")
    if office.lat is not None:
        row = OfficePoint(office_id=office.id, org_id=office.org_id, status="placed", source="directory")
    elif problem:
        row = OfficePoint(office_id=office.id, org_id=office.org_id, status="unplaced", reason=problem)
    else:
        row = OfficePoint(office_id=office.id, org_id=office.org_id, status="waiting")
    row.address_key, row.attempts, row.suggest_address, row.check_place = key, 0, "", False
    db.add(row)
    db.flush()
    return row


def _current_key(db: Session, office: Office) -> str:
    """The key of the office's address as it stands now ('' for a closed office)."""
    current = _office_addresses(db, office.org_id, [office.id]).get(office.id)
    return current[0].key() if current else ""


def _snapshot(db: Session, row: OfficePoint, office: Office) -> dict:
    """The row as it is before a person's change, with the address it belongs to: an undo applies only while the
    office's address is still that one."""
    return {"status": row.status, "source": row.source, "reason": row.reason, "lat": office.lat, "lon": office.lon,
            "suggest_address": row.suggest_address or "", "suggest_lat": row.suggest_lat,
            "suggest_lon": row.suggest_lon, "check_place": bool(row.check_place),
            "address_key": _current_key(db, office)}


def _undo_applies(db: Session, row: Optional[OfficePoint], office: Office) -> bool:
    """Whether the row holds a change to undo that was made at the office's address as it stands now."""
    was = row.undo_state if row is not None else None
    return bool(was) and was.get("address_key") == _current_key(db, office)


def _log(db: Session, user: User, office: Office, words: str) -> None:
    db.add(ChangeRequest(org_id=office.org_id, submitted_by=user.id, change_type="direct_edit", office_id=office.id,
                         payload={"place": words}, changes_summary="Edited directly", status="Applied",
                         processed_by=user.id, processed_at=_now()))
    audit.record(db, user, "office.edited", office_id=office.id, fields=["place"])


def _done(db: Session, row: OfficePoint, now: datetime) -> None:
    row.claim = row.claimed_until = None
    row.attempts, row.next_try_at, row.updated_at = 0, None, now
    db.commit()


def _valid(lat: float, lon: float) -> bool:
    import math
    return all(math.isfinite(v) for v in (lat, lon)) and -90 <= lat <= 90 and -180 <= lon <= 180


def place_by_person(db: Session, user: User, office: Office, *, lat: Optional[float] = None,
                    lon: Optional[float] = None, use_suggestion: bool = False,
                    now: Optional[datetime] = None) -> None:
    """Put the office's pin where a person says, or at the Census Bureau's closest match. Commits."""
    now = _now(now)
    row = _row_for(db, office)
    if use_suggestion:
        if row.suggest_lat is None:
            raise PlaceRefused("There is no closest match to use for this office any more.")
        lat, lon, words = row.suggest_lat, row.suggest_lon, PLACE_WORDS["suggestion"]
    else:
        if lat is None or lon is None or not _valid(lat, lon):
            raise PlaceRefused("That place is not on the map.")
        words = PLACE_WORDS["person"]
    row.undo_state = _snapshot(db, row, office)
    _set_point(db, office.org_id, office.id, lat, lon)
    row.status, row.source, row.reason, row.check_place = "placed", "person", "", False
    _clear_suggestion(row)
    current = _office_addresses(db, office.org_id, [office.id]).get(office.id)
    if current:
        row.address_key = current[0].key()
    _log(db, user, office, words)
    _done(db, row, now)


def remove_by_person(db: Session, user: User, office: Office, now: Optional[datetime] = None) -> None:
    """Take the office off the map. No later run puts it back unless its address changes. Commits."""
    now = _now(now)
    row = _row_for(db, office)
    if office.lat is None and row.status != "placed":
        raise PlaceRefused("This office is not on the map.")
    row.undo_state = _snapshot(db, row, office)
    _set_point(db, office.org_id, office.id, None, None)
    row.status, row.source, row.reason, row.check_place = "unplaced", "", "removed", False
    _clear_suggestion(row)
    _log(db, user, office, PLACE_WORDS["removed"])
    _done(db, row, now)


def undo_by_person(db: Session, user: User, office: Office, now: Optional[datetime] = None) -> None:
    """Put the office's place back as it was before the last change a person made. Once. Commits."""
    now = _now(now)
    row = _row_for(db, office)
    was = row.undo_state
    if not was:
        raise PlaceRefused("There is no change to this office's place to undo.")
    if not _undo_applies(db, row, office):
        # The address changed after the change: putting back a place found for the old address would show it as
        # certain at the wrong place. Nothing to undo.
        row.undo_state = None
        db.commit()
        raise PlaceRefused("This office's address changed since, so there is nothing to undo.")
    _set_point(db, office.org_id, office.id, was.get("lat"), was.get("lon"))
    row.status, row.source, row.reason = was.get("status", "waiting"), was.get("source", ""), was.get("reason", "")
    row.suggest_address = was.get("suggest_address") or ""
    row.suggest_lat, row.suggest_lon = was.get("suggest_lat"), was.get("suggest_lon")
    row.check_place = bool(was.get("check_place"))
    row.undo_state = None
    _log(db, user, office, PLACE_WORDS["undone"])
    _done(db, row, now)


def keep_by_person(db: Session, user: User, office: Office, now: Optional[datetime] = None) -> None:
    """A person looked at a place whose address changed and keeps it. Commits."""
    now = _now(now)
    row = _row_for(db, office)
    if not row.check_place:
        raise PlaceRefused("This office's place has nothing to check.")
    row.undo_state = _snapshot(db, row, office)
    row.check_place = False
    _log(db, user, office, PLACE_WORDS["kept"])
    _done(db, row, now)


def office_place(db: Session, user: User, office: Office) -> dict:
    """One office's place for its page and the map to place it on: where it is (if anywhere) and whose, why not,
    the Census Bureau's closest match, where a map should open (`start`: the pin, else the match, else the town's
    center, each with `near` "street" or "town"; None for the whole country), and what the caller may do."""
    from .routers.offices import _town_centers_of

    row = db.get(OfficePoint, office.id)
    if row is not None and row.org_id != office.org_id:
        row = None
    point = {"lat": office.lat, "lon": office.lon} if office.lat is not None else None
    if row is None:
        status, source, reason = ("placed", "directory", "") if point else ("waiting", "", "")
        address = _office_addresses(db, office.org_id, [office.id]).get(office.id)
        problem = address[0].problem() if address else ""
        if not point and problem:
            status, reason = "unplaced", problem
    else:
        status, source, reason = row.status, row.source, row.reason
    near = None
    if row is not None and row.suggest_lat is not None and not point:
        near = {"address": row.suggest_address, "lat": row.suggest_lat, "lon": row.suggest_lon}
    center = _town_centers_of(db, office.org_id, [office.town_id]).get(office.town_id) if office.town_id else None
    if point:
        start = {**point, "near": "street"}
    elif near:
        start = {"lat": near["lat"], "lon": near["lon"], "near": "street"}
    elif center:
        start = {**center, "near": "town"}
    else:
        start = None
    can = may_place(db, user)
    return {
        "office_id": office.id,
        "status": "placed" if point else status if status != "placed" else "waiting",
        "source": source if point else "",
        "reason": "" if point else reason,
        "reason_label": "" if point else REASONS.get(reason, ""),
        "check_place": bool(row and row.check_place and point),
        "check_label": CHECK_LABEL,
        "point": point,
        "suggestion": near,
        "start": start,
        "can_place": can,
        "can_undo": bool(can and _undo_applies(db, row, office)),
    }
