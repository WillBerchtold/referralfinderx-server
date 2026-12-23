"""A clinic's own list against its own directory: the rules match, and the offices the list adds.

Nothing here reads or writes another organization, and nothing here has a shared-directory connection.

`match(db, org, leads)` gives each lead (`app/list_import.ListLead`) an outcome from a rules match against the
organization's own open offices: **current** (same name and town, and the phone agrees or is missing),
**updated** (same name and town, a different phone: the difference is only counted), **identified** (found under
another name or street: the phone matches one office), **excluded** (not found). Conflicts: a lead matching two
offices, two leads landing on one office, or a phone that disagrees. It reads the directory and writes nothing;
the values of a lead that lands on an office are never written to it. The excluded leads come back on
`MatchReport.excluded_leads` (never in `counts()`).

`add_list_offices(db, org, leads, states, at=...)` makes the excluded leads inside `states` the clinic's OWN
offices, in its own organization only, not checked yet, in the caller's transaction: name, specialty (normalized
to the vocabulary; an unknown one kept as typed and listed), subspecialty as typed, town, phone, fax, street, ZIP
and website (a ZIP or website that is not one is left blank and counted), children and Spanish only when the list
says "Yes"; new patients left blank (a clinic's value alone never shows or hides an office); no notes and no
insurer (a Y/N column has no line). Each gets one history row of the system type `clinic_list`
(app/routers/history.py: neither a person nor the system). Leads outside `states` are counted and
left out, as are in-state rows with no name and repeats of one name and town (each counted, and named in the
sentence when there are any).

A row with no state of its own (no state column, or a blank or unknown cell) is never given the only state of
`states`. A town cell ending ", ST" (two letters, a US state) gives the row that state; otherwise the town must
be a town of `states` in the organization's own town list. A row whose town is blank, unknown, or not a town of
one of those states is left out and counted ("{k} with a town not in their states left out").

A caller takes the clinic's list lock (`snapshots.lock_clinic_list`) before it adds offices, as every office save
does.

The directory source (app/sources/, `DIRECTORY_SOURCE`) has two cut points here, both no-ops with the default
`NullSource`: before an office is added, its row is looked up in the source (`find_office`); a match gives the new
office the source's id (`offices.source_ref`) and, when the office has none, the source's map point, and never
changes a value the clinic typed. After the offices are added, the source is asked to check them
(`request_check`), which returns at once.

`add_offices` is the add itself, shared with the seed command (app/sources/seed.py), which adds a source's offices
under its own history type.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import link_scheme, normalize_office, specialty_links, vocabulary, vocabulary_shorthand
from .list_import import US_STATE_CODES
from .models import ChangeRequest, Office, Organization, Status, Town
from .schemas import MAX_WEBSITE

OUTCOMES = ("current", "updated", "identified", "excluded")
# The payload key of the specialty as typed, when it is not the stored name (app/routers/history.py hides it from
# the clinic's timeline, with `state` and `postal_code`).
TYPED_SPECIALTY_KEY = "typed_specialty"
# The payload key naming the load that added an office (its snapshot's id; app/routers/history.py hides it): undoing
# one load removes only the offices it added (app/snapshots.py).
LOAD_KEY = "load"

_WORD = re.compile(r"[a-z0-9]+")


def _name_key(text: str) -> str:
    return " ".join(_WORD.findall((text or "").lower()))


def _phone_key(text: str) -> str:
    digits = re.sub(r"\D", "", text or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def _town_key(text: str) -> str:
    # "Westerly, RI" and "Westerly" are one town; the state is not compared.
    return _name_key((text or "").split(",")[0])


@dataclass
class MatchReport:
    """Counts only."""
    leads: int = 0
    current: int = 0
    updated: int = 0
    identified: int = 0
    excluded: int = 0
    conflicts: int = 0
    # The leads no office of the organization matched, in lead order, for `add_list_offices`. Never part of
    # `counts()`.
    excluded_leads: list = field(default_factory=list)
    # Each lead with its outcome, in lead order (for a caller that lists them). Never part of `counts()`.
    outcomes: list = field(default_factory=list)

    def counts(self) -> dict:
        return {"leads": self.leads, "current": self.current, "updated": self.updated,
                "identified": self.identified, "excluded": self.excluded, "conflicts": self.conflicts}


def _numbered_towns(db: Session, org_id: str) -> set[int]:
    """The organization's towns rows that carry a Census number."""
    return {i for (i,) in db.query(Town.id).filter(Town.org_id == org_id, Town.geoid.isnot(None))}


def _same_town(a: tuple, b: tuple) -> bool:
    """Whether two offices' towns, each (its towns row when that carries a Census number, its spelling), are one: the
    same number when both have one ("St. Paul" and "Saint Paul"; not the two Lincolns of Maine), else the same
    spelling."""
    return a[0] == b[0] if a[0] and b[0] else a[1] == b[1]


def _town_of(lead, numbered: set[int]) -> tuple:
    row = getattr(lead, "town_id", None)
    return row if row in numbered else None, _town_key(lead.location)


def _directory(db: Session, org_id: str, numbered: set[int]):
    """The organization's open offices with their towns, by name, and by phone.
    Four columns and the town name: nothing is returned to a caller."""
    rows = (db.query(Office.id, Office.provider_name, Office.phone, Office.location, Office.town_id, Town.name)
            .outerjoin(Town, Town.id == Office.town_id)
            .filter(Office.org_id == org_id, Office.is_closed.is_(False)).all())
    by_name: dict[str, list[tuple[int, tuple]]] = {}
    by_phone: dict[str, list[int]] = {}
    phone_of: dict[int, str] = {}
    for office_id, name, phone, location, town_id, town in rows:
        place = (town_id if town_id in numbered else None, _town_key(town or location))
        by_name.setdefault(_name_key(name), []).append((office_id, place))
        p = _phone_key(phone)
        phone_of[office_id] = p
        if p:
            by_phone.setdefault(p, []).append(office_id)
    return by_name, by_phone, phone_of


def match(db: Session, org: Organization, leads: list) -> MatchReport:
    """The counts for one organization's leads. Reads the organization's directory; writes nothing. The excluded
    leads come back on `excluded_leads`."""
    report = MatchReport(leads=len(leads))
    numbered = _numbered_towns(db, org.id)
    by_name, by_phone, phone_of = _directory(db, org.id, numbered)
    landed: dict[int, int] = {}
    for lead in leads:
        lead_phone = _phone_key(lead.phone)
        place = _town_of(lead, numbered)
        named = [i for i, at in by_name.get(_name_key(lead.provider_name), []) if _same_town(at, place)]
        phoned = by_phone.get(lead_phone, []) if lead_phone else []
        office_id: Optional[int] = None
        if len(named) == 1:
            office_id = named[0]
            known = phone_of.get(office_id, "")
            if lead_phone and known and lead_phone != known:
                outcome = "updated"
                report.conflicts += 1  # disagreeing on a phone
            else:
                outcome = "current"
        elif len(named) > 1:
            outcome = "identified"
            report.conflicts += 1  # one lead matching two records
        elif len(phoned) == 1:
            office_id = phoned[0]
            outcome = "identified"
        elif len(phoned) > 1:
            outcome = "identified"
            report.conflicts += 1
        else:
            outcome = "excluded"
        setattr(report, outcome, getattr(report, outcome) + 1)
        if outcome == "excluded":
            report.excluded_leads.append(lead)
        report.outcomes.append((lead, outcome))
        if office_id is not None:
            landed[office_id] = landed.get(office_id, 0) + 1
    # Two rows of their list for one practice at one place.
    report.conflicts += sum(n - 1 for n in landed.values() if n > 1)
    return report


# ---------------------------------------------------------------------------
# The offices their list adds to their own directory.
# ---------------------------------------------------------------------------

CLINIC_LIST = "clinic_list"
CLINIC_LIST_SUMMARY = "Added from your list"
CLINIC_LIST_STATUS = "Applied"


@dataclass
class ListAdded:
    """What `add_list_offices` did: the offices added (in lead order), the
    leads left out because they lie outside the states, and the
    specialties kept as typed because the vocabulary does not know them."""
    added: list = field(default_factory=list)
    outside: int = 0
    # Rows with no state of their own whose town is blank, unknown or not a town of their states.
    town_not_found: int = 0
    nameless: int = 0
    repeated: int = 0
    unknown_specialties: list = field(default_factory=list)
    # The unknown names the shorthand rule can read, as proposals ({name, parts, why}).
    split_proposals: list = field(default_factory=list)
    # Added offices whose ZIP or website cell was typed but is not kept (not a ZIP, not an http(s) URL). The office
    # is still added; the cell is blank. Counted, never shown in the sentence.
    zip_left_out: int = 0
    website_left_out: int = 0
    # The added offices the directory source matched (they carry its id), and how many it accepted to check.
    matched: int = 0
    checks_accepted: int = 0
    # Each added office's state, in the order of `added` (for the source's check request).
    added_states: list = field(default_factory=list, repr=False)
    # The lead each added office came from, in the order of `added`.
    added_leads: list = field(default_factory=list, repr=False)
    # Specialties written another way and kept under the name the vocabulary gives them ({typed, kept}), once each.
    tidied: list = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.added)

    def by_specialty(self) -> dict:
        out: dict[str, int] = {}
        for office in self.added:
            out[office.specialty or ""] = out.get(office.specialty or "", 0) + 1
        return out

    @property
    def leads(self) -> int:
        """Every excluded lead handed in: added + outside + town not found + nameless + repeated."""
        return self.count + self.outside + self.town_not_found + self.nameless + self.repeated

    def sentence(self) -> str:
        """The added count and the leads left out, then, only
        when there are any, the in-state rows that made no office of their
        own, so the parts always add up to the excluded leads."""
        out = (f"{self.count} added from their list, not checked yet; {self.outside} outside their states "
               "left out")
        if self.town_not_found:
            out += f"; {self.town_not_found} with a town not in their states left out"
        if self.nameless:
            out += f"; {self.nameless} {'row' if self.nameless == 1 else 'rows'} with no name left out"
        if self.repeated:
            out += (f"; {self.repeated} repeated {'row' if self.repeated == 1 else 'rows'} (same name and "
                    "town) counted once")
        return out


def _towns_by_name(db: Session, org_id: str) -> dict[str, list[tuple[int, str]]]:
    """{town key: [(town id, state)]} for the organization's own towns. A
    town shown as "Jamaica Plain (Boston)" is also
    found by the name before its brackets."""
    out: dict[str, list[tuple[int, str]]] = {}
    for town_id, name, state in db.query(Town.id, Town.name, Town.state).filter(Town.org_id == org_id).all():
        entry = (town_id, (state or "").upper())
        out.setdefault(_town_key(name), []).append(entry)
        bare = _town_key((name or "").split("(")[0])
        if bare and bare != _town_key(name):
            out.setdefault(bare, []).append(entry)
    return out


_STATE_TAIL = re.compile(r",\s*([A-Za-z]{2})\s*\.?\s*$")


def _tail_state(town: str) -> str:
    """'Attleboro, MA' -> 'MA': a town cell ending ", ST" with ST a US state's
    two letters; '' otherwise."""
    found = _STATE_TAIL.search(town or "")
    code = found.group(1).upper() if found else ""
    return code if code in US_STATE_CODES else ""


def _own_state(lead) -> str:
    """The state the row itself gives: its state cell, else a ", ST" tail on
    its town; '' when it gives none."""
    return (getattr(lead, "state", "") or "").upper() or _tail_state(lead.location)


def _lead_state(lead, states: set[str], towns: dict) -> tuple[str, bool]:
    """(the lead's state, whether its town was placed). A state cell gives
    the state, and the town must then be one of that state's towns (the
    organization's Town rows). Without one, a ", ST" tail
    on the town gives the state, and the town must then be one of that
    state's towns; with neither, the town must be a town of exactly one of
    the states. Never the only state by default:
    ('', False) when the town cannot be placed."""
    cell = (getattr(lead, "state", "") or "").upper()
    hits = {st for _tid, st in towns.get(_town_key(lead.location), [])}
    if cell:
        # The town must be one of that state's towns: never an office with no town.
        return cell, cell in hits
    tail = _tail_state(lead.location)
    if tail:
        return tail, tail in hits
    found = hits & states
    if len(found) == 1:
        return found.pop(), True
    return "", False


def _fold_case(text: str) -> str:
    return " ".join((text or "").casefold().split())


def _town_id(lead, state: str, towns: dict) -> Optional[int]:
    hits = [tid for tid, st in towns.get(_town_key(lead.location), []) if st == state]
    return hits[0] if len(hits) == 1 else None


def _town_text(lead) -> str:
    """The town as stored on an added office: the cell, without a ", ST" tail the row's state was read from."""
    town = (lead.location or "").strip()
    if not (getattr(lead, "state", "") or "") and _tail_state(town):
        town = _STATE_TAIL.sub("", town).strip()
    return town


_ZIP = re.compile(r"^[0-9]{5}(-[0-9]{4})?$")  # the Postgres check ck_offices_postal_code
# A bare host as a clinic types it in a spreadsheet: "clinic.example", "www.clinic.example/visit".
_BARE_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
                        r"(?::[0-9]{1,5})?(?:[/?#]\S*)?$")


def _kept_zip(typed: str) -> str:
    """The ZIP the office keeps: the cell, trimmed, when it is a 5-digit ZIP or ZIP+4; else ''."""
    value = (typed or "").strip()
    return value if _ZIP.match(value) else ""


def _kept_website(typed: str) -> str:
    """The website the office keeps: an http or https URL with a host, no user or password,
    no white space, at most MAX_WEBSITE characters. A bare host gets https://. Anything else is ''."""
    value = (typed or "").strip()
    if not value or len(value) > MAX_WEBSITE or link_scheme.refused(value):
        return ""
    if "://" not in value:
        if not _BARE_HOST.match(value):
            return ""
        value = "https://" + value
    if len(value) > MAX_WEBSITE or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018 -- a port that is not a number raises ValueError
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not host:
        return ""
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return ""
    return value


def _canonical_specialty(typed: str) -> str:
    """The vocabulary's name for a typed specialty ("Cardiovascular
    Medicine" -> "Cardiology", "PT" -> "Physical Therapy"), the first one a
    joint stands for that is not reserved; a reserved or unknown name stays
    as typed."""
    for key, canonical in vocabulary.lookup("specialty", typed):
        entry = vocabulary.entry(key)
        if entry is None or not entry.reserved:
            return canonical
    return typed


def _yes(value) -> bool:
    return (value or "").strip().casefold() in ("yes", "y", "true", "1")


def add_list_offices(db: Session, org: Organization, leads: Iterable, states: Iterable[str], *,
                     at: datetime, source=None) -> ListAdded:
    """Each excluded lead inside `states` becomes an `Office` of `org`
    (the clinic's own organization) with one `clinic_list` history row; the
    others are counted. Writes through the caller's session and transaction
    (flushes, never commits). `at` stamps the history rows.

    `source` is the directory source (default: the one the settings name, `NullSource` when none): each row is
    looked up in it before its office is added, and it is asked to check the added offices afterwards."""
    from .sources import CheckRequest, configured_source

    source = configured_source() if source is None else source
    result = add_offices(db, org, leads, states, at=at, find=source.find_office)
    if result.added:
        result.checks_accepted = source.request_check(org.slug, [
            CheckRequest(office_id=office.id, name=office.provider_name, town=office.location or "", state=state,
                         ref=office.source_ref or "")
            for office, state in zip(result.added, result.added_states)])
    return result


def _seed_payload(office: Office) -> dict:
    """A seeded office's history row: the office fields it was added with, each a field the timeline shows."""
    out = {"provider_name": office.provider_name, "specialty": office.specialty, "subspecialty": office.subspecialty,
           "location": office.location, "phone": office.phone, "fax": office.fax,
           "new_patients": office.new_patients.value, "pedi": office.pedi.value, "spanish": office.spanish.value}
    for key in ("address_line", "website", "booking_delay"):
        if getattr(office, key):
            out[key] = getattr(office, key)
    return out


def add_offices(db: Session, org: Organization, leads: Iterable, states: Iterable[str], *, at: datetime,
                find: Optional[Callable] = None, change_type: str = CLINIC_LIST,
                summary: str = CLINIC_LIST_SUMMARY, load_id: Optional[str] = None,
                repeats_checked: bool = False) -> ListAdded:
    """The add `add_list_offices` makes, with one history row of `change_type` per office.

    A lead may carry, beyond a `ListLead`'s cells: `ref` (the source's id, stored as `source_ref`), `lat` and
    `lon` (the map point, both or neither), `statuses` ({"new_patients" | "pedi" | "spanish": Status}, used
    as given), `booking_delay`, and a town the caller already placed: `town_id` (the organization's towns row; the
    lead's `state` is then its state), `place_id` (the town's other name the office is known by) and
    `location_text` (the location shown on the office). `find(candidate)` (a source's `find_office`) is asked about each lead that
    carries no `ref`; a match whose id no office of `org` holds yet gives the office that id and, when the lead
    has no point, the match's point. Only a `clinic_list` row carries the list's own keys (state, ZIP, the
    specialty as typed, and `load_id`, the load that added it); any other type holds the office's shown fields only.
    `repeats_checked`: the caller has already decided which rows are one office (app/list_load.py: same name, town
    and specialty), so two rows of one name and town are both added."""
    from .sources import Candidate
    from .sources.file_source import REF_RE

    wanted = {(s or "").upper() for s in states if s}
    towns = _towns_by_name(db, org.id)
    links = specialty_links.save_paths_write_links(db, org.id)
    result = ListAdded()
    unknown: list[str] = []
    numbered = _numbered_towns(db, org.id)
    seen: dict[tuple[str, str], list[tuple]] = {}  # the towns of each name and state
    used_refs: Optional[set] = None  # the source ids `org`'s offices hold, read on first need
    # With no links to write, nothing in the loop needs a row it adds: the offices are written together in one flush
    # (one batched insert), and their history rows after it. With links, one office at a time.
    batch = not links
    pending: list = []

    def record(office: Office, lead, typed: str) -> None:
        db.add(ChangeRequest(
            id=str(uuid.uuid4()), org_id=org.id, submitted_by=None, change_type=change_type,
            office_id=office.id, office_ids=None,
            payload=_seed_payload(office) if change_type != CLINIC_LIST else {"provider_name": office.provider_name, "specialty": office.specialty,
                     "subspecialty": office.subspecialty, "location": office.location, "phone": office.phone,
                     "fax": office.fax, "pedi": office.pedi.value, "spanish": office.spanish.value,
                     # The street, website, wait and ages only when typed, so a list office without them reads in
                     # the clinic's timeline exactly as one with none.
                     **({"address_line": office.address_line} if office.address_line else {}),
                     "postal_code": office.postal_code,
                     **({"website": office.website} if office.website else {}),
                     **({"booking_delay": office.booking_delay} if office.booking_delay else {}),
                     # The ages the caller stores with the office (app/list_load.py), in the shape an edit records.
                     **({"age_ranges": [{"min_age_months": low, "under_age_months": under, "tag_id": None}
                                        for low, under in lead.age_ranges]}
                        if getattr(lead, "age_ranges", None) else {}),
                     "state": _own_state(lead),
                     # The specialty as TYPED ("Pulm / Sleep") when it is not the stored name; "specialty" stays
                     # the stored name, so the clinic's timeline text is the stored one.
                     **({TYPED_SPECIALTY_KEY: typed} if typed and typed != office.specialty else {}),
                     **({LOAD_KEY: load_id} if load_id else {})},
            changes_summary=summary, rejection_reason="", status=CLINIC_LIST_STATUS,
            processed_by=None, processed_at=at, created_at=at,
        ))

    for lead in leads:
        fixed_town = getattr(lead, "town_id", None)
        if fixed_town is not None or getattr(lead, "no_town", False):
            state, placed = (getattr(lead, "state", "") or "").upper(), True
        else:
            state, placed = _lead_state(lead, wanted, towns)
        if state and state not in wanted:
            result.outside += 1
            continue
        if not placed:
            result.town_not_found += 1  # a town not of the row's state, or not of their states
            continue
        name = _name_key(lead.provider_name)
        if not name:
            result.nameless += 1  # a row with no name is not an office
            continue
        if not repeats_checked:
            place, others = _town_of(lead, numbered), seen.setdefault((name, state), [])
            if any(_same_town(at, place) for at in others):
                result.repeated += 1  # two rows for one practice at one place make one office
                continue
            others.append(place)
        typed = (getattr(lead, "specialty", "") or "").strip()
        subspecialty = (getattr(lead, "subspecialty", "") or "").strip()
        normalized = None
        if links:
            # The save paths' own rule: the canonical name, its catalog row and links; the tags as the office
            # editor's save reads them (each known tag linked, a clinic's own tag kept as typed).
            normalized = normalize_office.normalize_office_fields(
                db, org.id, {"specialty": typed, **({"subspecialty": subspecialty} if subspecialty else {})})
            specialty = normalized.fields.get("specialty", "")
            subspecialty = normalized.fields.get("subspecialty", subspecialty)
            specialty_id = None
        else:
            # A clinic whose saves write no links (save_paths_write_links): the canonical name and its existing
            # catalog row, no link written and no catalog row made, as its own saves do.
            specialty = _canonical_specialty(typed)
            with db.no_autoflush:  # a read of the catalog; the offices waiting for the batch stay unwritten
                row = specialty_links.resolve_specialty(db, org.id, specialty)
            specialty_id = row.id if row is not None else None
        if typed and not vocabulary.lookup("specialty", typed) and typed not in unknown:
            unknown.append(typed)  # kept as typed; the caller lists it
        if typed and specialty and _fold_case(typed) != _fold_case(specialty) and not any(
                t["typed"] == typed for t in result.tidied):
            result.tidied.append({"typed": typed, "kept": specialty})
        typed_zip = (getattr(lead, "postal_code", "") or "").strip()
        typed_site = (getattr(lead, "website", "") or "").strip()
        postal_code = _kept_zip(typed_zip)
        website = _kept_website(typed_site)
        if typed_zip and not postal_code:
            result.zip_left_out += 1
        if typed_site and not website:
            result.website_left_out += 1
        ref = getattr(lead, "ref", None) or None
        lat, lon = getattr(lead, "lat", None), getattr(lead, "lon", None)
        if lat is None or lon is None:
            lat = lon = None
        if ref is None and find is not None:
            found = find(Candidate(name=(lead.provider_name or "").strip(), town=_town_text(lead), state=state,
                                   phone=(lead.phone or "").strip(), street=(getattr(lead, "street", "") or ""),
                                   postal_code=typed_zip, website=typed_site))
            if found is not None and isinstance(found.ref, str) and REF_RE.match(found.ref):
                if used_refs is None:
                    with db.no_autoflush:
                        used_refs = {r for (r,) in db.query(Office.source_ref).filter(
                            Office.org_id == org.id, Office.source_ref.isnot(None))}
                    # The offices this add has not written yet hold source ids too.
                    used_refs |= {o.source_ref for o, _, _ in pending if o.source_ref}
                if found.ref not in used_refs:
                    ref = found.ref
                    result.matched += 1
                    if lat is None and found.office.lat is not None and found.office.lon is not None:
                        lat, lon = found.office.lat, found.office.lon
        if ref is not None and used_refs is not None:
            used_refs.add(ref)
        statuses = getattr(lead, "statuses", None) or {}
        office = Office(
            org_id=org.id,
            provider_name=(lead.provider_name or "").strip(),
            specialty=specialty,
            specialty_id=specialty_id,
            subspecialty=subspecialty,
            location="" if getattr(lead, "no_town", False) else (
                getattr(lead, "location_text", None) or _town_text(lead)),
            town_id=fixed_town if fixed_town is not None else _town_id(lead, state, towns),
            place_alias_id=getattr(lead, "place_id", None),
            phone=(lead.phone or "").strip(),
            fax=(getattr(lead, "fax", "") or "").strip(),
            address_line=(getattr(lead, "street", "") or "").strip(),
            postal_code=postal_code,
            website=website,
            new_patients=statuses.get("new_patients", Status.unknown),
            pedi=statuses.get("pedi") or (Status.accepted if _yes(getattr(lead, "children", "")) else Status.unknown),
            spanish=statuses.get("spanish") or (
                Status.accepted if _yes(getattr(lead, "spanish", "")) else Status.unknown),
            booking_delay=(getattr(lead, "booking_delay", "") or "").strip(),
            notes="",
            is_closed=False,
            verified_at=None,
            verified_by_id=None,
            core_source_id=None,
            source_ref=ref,
        )
        if lat is not None:
            office.lat, office.lon = lat, lon
        db.add(office)
        if batch:
            pending.append((office, lead, typed))
        else:
            db.flush()
            if normalized is not None:
                normalize_office.apply_office_vocabulary(db, org.id, office, normalized)
            record(office, lead, typed)
        result.added.append(office)
        result.added_states.append(state)
        result.added_leads.append(lead)
    if pending:
        db.flush()
        for office, lead, typed in pending:
            record(office, lead, typed)
    db.flush()
    result.unknown_specialties = unknown
    result.split_proposals = split_proposals(unknown)
    return result


def split_proposals(names: Iterable[str]) -> list[dict]:
    """What the shorthand rule makes of each name the vocabulary does not know, read-only
    against the live vocabulary, in the order given: {name, parts (canonical names in typed order), why ("" for a
    name the rule can join, else its code)}. A plain unknown name (no slash, no join) and a name whose parts are one
    entry are not listed. Nothing is filed."""
    vocab = vocabulary.load()
    out = []
    for name in names:
        result = vocabulary_shorthand.split(name, vocab)
        if result.proposal:
            out.append({"name": name, "parts": list(result.parts), "why": result.why})
    return out


def list_offices(db: Session, org_id: str):
    """The query of the offices a clinic's list added: the
    organization's offices with a `clinic_list` history row."""
    added_ids = (db.query(ChangeRequest.office_id)
                 .filter(ChangeRequest.org_id == org_id, ChangeRequest.change_type == CLINIC_LIST,
                         ChangeRequest.office_id.isnot(None)))
    return db.query(Office).filter(Office.org_id == org_id, Office.id.in_(added_ids))


def list_offices_by_specialty(db: Session, org_id: str) -> dict:
    query = list_offices(db, org_id).with_entities(Office.specialty, func.count(Office.id)).group_by(
        Office.specialty)
    return {(name or ""): int(n) for name, n in query.all()}
