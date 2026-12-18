"""`FileSource`: a directory source read from a folder of JSON files.

The folder (docs/directory-source.md has every field):

* `offices.json` (required): a JSON object whose `offices` key is a list of office records. Its optional
  `insurers` key lists `{name, line}`: the line ("Commercial", "Medicaid", ...) a record's insurance answer for
  that insurer is about. Other top-level keys (`_about`, `seed`, `towns`, ...) are ignored, so a generated sample
  file drops in as it is.
* `findings.json` (optional): an object whose `findings` key is a list of `{ref, changes, note}`.
* `closures.json` (optional): an object whose `closures` key is a list of `{ref, reason, closed_on}`.

Any other file in the folder is ignored. Each file is refused above `MAX_FILE_BYTES`. The whole folder is checked
the first time it is read, and one bad record refuses it all (`FileSourceError`, naming the file, the record's
position and the field, never a value). Fields a record holds that are not listed are ignored and never enter a
directory. Every text value that can enter one passes the same screens a clinic's own list does: the
patient-information guard (`phi_guard`), the page-code guard (`markup_guard`) and the list import's
patient-information screen.

Nothing here touches the network or the database.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Iterable, Sequence
from datetime import date
from pathlib import Path
from typing import Optional

from .. import markup_guard, phi_guard
from ..list_import import US_STATE_CODES, PatientInformationRefused, screen_for_patient_information
from .base import (
    FINDING_FIELDS,
    STATUS_VALUES,
    Candidate,
    CheckRequest,
    ClosedState,
    Closure,
    Finding,
    Match,
    SourceOffice,
)

OFFICES_FILE = "offices.json"
FINDINGS_FILE = "findings.json"
CLOSURES_FILE = "closures.json"
#: The most a file may weigh. The generated sample directory is about half a megabyte.
MAX_FILE_BYTES = 8 * 1024 * 1024
#: The most records a file may hold.
MAX_RECORDS = 20_000

REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_ZIP_RE = re.compile(r"^[0-9]{5}(-[0-9]{4})?$")
_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

# Field caps, in characters.
MAX_NAME = 200
MAX_PHONE = 40
MAX_BOOKING_DELAY = 100
MAX_REASON = 200
MAX_NOTE = 200
#: An office's notes line, as long as the office form takes (`schemas.MAX_OFFICE_NOTES`).
MAX_OFFICE_NOTES = 4_000
MAX_LANGUAGE = 100
MAX_LANGUAGES = 20
#: The most insurers a record may answer for, and the most the `insurers` list may name.
MAX_INSURERS = 100

# The office record's text fields, by the rule each follows: a "name" (no < or >, no control character) or
# "text" (no tag-shaped text), and its cap.
_NAME_FIELDS = {"name": MAX_NAME, "specialty": MAX_NAME, "subspecialty": MAX_NAME, "town": MAX_NAME,
                "county": MAX_NAME, "street": MAX_NAME}
_STATUS_FIELDS = ("new_patients", "pedi", "spanish")


class FileSourceError(ValueError):
    """A folder the source will not read. `str(exc)` is one plain sentence with no value from the files in it."""


def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").casefold()))


def _phone_key(text: str) -> str:
    digits = re.sub(r"\D", "", text or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def read_json(path: Path, what: str):
    """The parsed file, refused when it is not a plain file, weighs more than `MAX_FILE_BYTES` or is not JSON."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise FileSourceError(f"{what} is missing.") from None
    if not stat.S_ISREG(info.st_mode):
        raise FileSourceError(f"{what} is not a plain file.")
    if info.st_size > MAX_FILE_BYTES:
        raise FileSourceError(f"{what} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    with open(path, "rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise FileSourceError(f"{what} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FileSourceError(f"{what} is not valid JSON in UTF-8.") from None


def _records(data, key: str, what: str) -> list:
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise FileSourceError(f"{what} must be a JSON object with a {key!r} list.")
    if len(data[key]) > MAX_RECORDS:
        raise FileSourceError(f"{what} holds more than {MAX_RECORDS:,} records.")
    return data[key]


class _Problem(Exception):
    """One field of one record is refused; the caller adds the file and the record's position."""


def _text(record: dict, key: str, cap: int, *, rule: str = "name", required: bool = False) -> str:
    value = record.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise _Problem(key, "is not text")
    value = value.strip()
    if required and not value:
        raise _Problem(key, "is required")
    if len(value) > cap:
        raise _Problem(key, f"is longer than {cap} characters")
    refused = markup_guard.name_refused(value) if rule == "name" else markup_guard.text_refused(value)
    if refused:
        raise _Problem(key, "holds text that looks like web page code" if rule == "text"
                       else "holds < or > or a control character")
    try:
        phi_guard.check_text(key, value)
    except phi_guard.PhiRefused:
        raise _Problem(key, "looks like it holds patient information") from None
    except (phi_guard.InvalidText, phi_guard.TextTooLong):
        raise _Problem(key, "holds text that cannot be stored") from None
    return value


def _phone(record: dict, key: str) -> str:
    value = _text(record, key, MAX_PHONE)
    if value and not _phone_key(value):
        raise _Problem(key, "is not a 10-digit phone number")
    return value


def _website(record: dict, key: str) -> str:
    from ..list_import_add import _kept_website  # the list import's own rule for a website

    value = _text(record, key, 500)
    if value and _kept_website(value) != value:
        raise _Problem(key, "is not a plain http or https web address")
    return value


def _languages(record: dict) -> tuple:
    value = record.get("languages")
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_LANGUAGES:
        raise _Problem("languages", f"must be a list of at most {MAX_LANGUAGES} names")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise _Problem("languages", "holds something that is not text")
        name = _text({"languages": item}, "languages", MAX_LANGUAGE)
        if name and name not in out:
            out.append(name)
    return tuple(out)


def _insurer_lines(data: dict) -> dict:
    """{insurer: line} from the offices file's `insurers` list (empty when it has none)."""
    value = data.get("insurers")
    if value is None:
        return {}
    if not isinstance(value, list) or len(value) > MAX_INSURERS:
        raise FileSourceError(f"{OFFICES_FILE}: insurers must be a list of at most {MAX_INSURERS} records.")
    out: dict = {}
    for i, item in enumerate(value, start=1):
        try:
            if not isinstance(item, dict):
                raise _Problem("record", "is not a JSON object")
            name = _text(item, "name", MAX_NAME, required=True)
            line = _text(item, "line", MAX_NAME)
            if name in out:
                raise _Problem("name", "is used by an earlier record")
            _screen_record({"name": name, "line": line})
        except _Problem as exc:
            field, problem = exc.args
            raise FileSourceError(f"{OFFICES_FILE}, insurers record {i}: {field} {problem}.") from None
        out[name] = line
    return out


def _insurance(record: dict, lines: dict) -> tuple:
    """((insurer, line, status), ...) from the record's `insurance` object of {insurer: status}."""
    value = record.get("insurance")
    if value is None:
        return ()
    if not isinstance(value, dict) or len(value) > MAX_INSURERS:
        raise _Problem("insurance", f"must be an object of at most {MAX_INSURERS} insurer answers")
    out, seen = [], set()
    for name, status in value.items():
        insurer = _text({"insurance": name}, "insurance", MAX_NAME, required=True)
        if insurer in seen:
            raise _Problem("insurance", "names one insurer twice")
        seen.add(insurer)
        if status in (None, ""):
            status = "unknown"
        if status not in STATUS_VALUES:
            raise _Problem("insurance", f"answers must be one of {', '.join(STATUS_VALUES)}")
        out.append((insurer, lines.get(insurer, ""), status))
    return tuple(out)


def _day(record: dict, key: str) -> Optional[date]:
    raw = record.get(key)
    if raw in (None, ""):
        return None
    if not isinstance(raw, str) or not _DAY_RE.match(raw):
        raise _Problem(key, "must be a day written YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise _Problem(key, "must be a day written YYYY-MM-DD") from None


def _closed(record: dict) -> Optional[ClosedState]:
    """The record's `closed` object ({reason, closed_on, notes, successor_ref}), or None when it has none."""
    value = record.get("closed")
    if value is None:
        return None
    try:
        if not isinstance(value, dict):
            raise _Problem("", "is not a JSON object")
        reason = _text(value, "reason", MAX_REASON, rule="text", required=True)
        notes = _text(value, "notes", MAX_OFFICE_NOTES, rule="text")
        successor = value.get("successor_ref")
        if successor in (None, ""):
            successor = ""
        elif not isinstance(successor, str) or not REF_RE.match(successor):
            raise _Problem("successor_ref", "is not a ref")
        closed_on = _day(value, "closed_on")
    except _Problem as exc:
        field, problem = exc.args
        raise _Problem(f"closed.{field}" if field else "closed", problem) from None
    return ClosedState(reason=reason, closed_on=closed_on, notes=notes, successor_ref=successor)


def _status(record: dict, key: str) -> str:
    value = record.get(key)
    if value is None or value == "":
        return "unknown"
    if value not in STATUS_VALUES:
        raise _Problem(key, f"must be one of {', '.join(STATUS_VALUES)}")
    return value


def _point(record: dict) -> tuple[Optional[float], Optional[float]]:
    lat, lon = record.get("lat"), record.get("lon")
    if lat is None and lon is None:
        return None, None
    for key, value, bound in (("lat", lat, 90), ("lon", lon, 180)):
        if value is None:
            raise _Problem(key, "is missing while the other coordinate is given")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise _Problem(key, "is not a number")
        if not -bound <= value <= bound:
            raise _Problem(key, f"is outside -{bound} to {bound}")
    return float(lat), float(lon)


def _ref(record: dict) -> str:
    value = record.get("ref")
    if not isinstance(value, str) or not REF_RE.match(value):
        raise _Problem("ref", "must be 1 to 100 letters, digits and . _ : - (starting with a letter or digit)")
    return value


def _screen_record(fields: dict) -> None:
    try:
        screen_for_patient_information([fields])
    except PatientInformationRefused:
        raise _Problem("record", "looks like it holds patient information") from None


def parse_office(record, lines: Optional[dict] = None) -> SourceOffice:
    """One office record. `lines` is the offices file's {insurer: line} (`_insurer_lines`)."""
    if not isinstance(record, dict):
        raise _Problem("record", "is not a JSON object")
    ref = _ref(record)
    fields = {key: _text(record, key, cap, required=key in ("name", "town")) for key, cap in _NAME_FIELDS.items()}
    state = record.get("state")
    if not isinstance(state, str) or state.strip().upper() not in US_STATE_CODES:
        raise _Problem("state", "must be a two-letter US state code")
    postal_code = _text(record, "zip", 10)
    if postal_code and not _ZIP_RE.match(postal_code):
        raise _Problem("zip", "must be a 5-digit ZIP or ZIP+4")
    fields.update(phone=_phone(record, "phone"), fax=_phone(record, "fax"), website=_website(record, "website"),
                  booking_delay=_text(record, "booking_delay", MAX_BOOKING_DELAY, rule="text"),
                  notes=_text(record, "notes", MAX_OFFICE_NOTES, rule="text"))
    languages = _languages(record)
    insurance = _insurance(record, lines or {})
    closed = _closed(record)
    _screen_record({"ref": ref, **fields, "zip": postal_code,
                    **{f"languages.{i}": name for i, name in enumerate(languages)},
                    **{f"insurance.{i}": answer[0] for i, answer in enumerate(insurance)},
                    **({"closed.reason": closed.reason, "closed.notes": closed.notes} if closed else {})})
    lat, lon = _point(record)
    return SourceOffice(
        ref=ref, name=fields["name"], town=fields["town"], state=state.strip().upper(),
        specialty=fields["specialty"], subspecialty=fields["subspecialty"], county=fields["county"],
        street=fields["street"], postal_code=postal_code, phone=fields["phone"], fax=fields["fax"],
        website=fields["website"], booking_delay=fields["booking_delay"],
        new_patients=_status(record, "new_patients"), pedi=_status(record, "pedi"),
        spanish=_status(record, "spanish"), lat=lat, lon=lon, notes=fields["notes"], languages=languages,
        insurance=insurance, closed=closed)


# How each finding field is checked, by the office record's own rules.
def _finding_value(field: str, changes: dict):
    if field in _STATUS_FIELDS:
        if changes[field] not in STATUS_VALUES:
            raise _Problem(f"changes.{field}", f"must be one of {', '.join(STATUS_VALUES)}")
        return changes[field]
    if field in ("phone", "fax"):
        value = _phone(changes, field)
    elif field == "website":
        value = _website(changes, field)
    elif field == "booking_delay":
        value = _text(changes, field, MAX_BOOKING_DELAY, rule="text")
    else:
        value = _text(changes, field, MAX_NAME, required=field == "name")
    return value


def parse_finding(record) -> Finding:
    if not isinstance(record, dict):
        raise _Problem("record", "is not a JSON object")
    ref = _ref(record)
    changes = record.get("changes")
    if not isinstance(changes, dict) or not changes:
        raise _Problem("changes", "must be an object with at least one field")
    out = {}
    for field in changes:
        if field not in FINDING_FIELDS:
            raise _Problem("changes", f"names a field a finding cannot change (allowed: {', '.join(FINDING_FIELDS)})")
        try:
            out[field] = _finding_value(field, changes)
        except _Problem as exc:
            raise _Problem(f"changes.{field}" if "." not in exc.args[0] else exc.args[0], exc.args[1]) from None
    note = _text(record, "note", MAX_NOTE, rule="text")
    _screen_record({"ref": ref, **out, "note": note})
    return Finding(ref=ref, changes=out, note=note)


def parse_closure(record) -> Closure:
    if not isinstance(record, dict):
        raise _Problem("record", "is not a JSON object")
    ref = _ref(record)
    reason = _text(record, "reason", MAX_REASON, rule="text", required=True)
    closed_on = _day(record, "closed_on")
    _screen_record({"ref": ref, "reason": reason})
    return Closure(ref=ref, reason=reason, closed_on=closed_on)


def _parse_all(records: list, parse, what: str) -> list:
    out = []
    seen: set[str] = set()
    for i, record in enumerate(records, start=1):
        try:
            item = parse(record)
        except _Problem as exc:
            field, problem = exc.args
            raise FileSourceError(f"{what}, record {i}: {field} {problem}.") from None
        if what == OFFICES_FILE:
            if item.ref in seen:
                raise FileSourceError(f"{what}, record {i}: ref is used by an earlier record.")
            seen.add(item.ref)
        out.append(item)
    return out


class FileSource:
    """A directory source read from a folder (the module docstring). Read and checked on first use, then kept
    in memory; a changed folder is read again by a new `FileSource`."""

    name = "file"

    def __init__(self, path):
        self.path = Path(path)
        self._offices: Optional[list[SourceOffice]] = None
        self._findings: list[Finding] = []
        self._closures: list[Closure] = []

    def load(self) -> FileSource:
        """Read and check the whole folder now (`FileSourceError` on any problem)."""
        if self._offices is not None:
            return self
        if not self.path.is_dir():
            raise FileSourceError("The directory source folder does not exist or is not a folder.")
        data = read_json(self.path / OFFICES_FILE, OFFICES_FILE)
        records = _records(data, "offices", OFFICES_FILE)
        lines = _insurer_lines(data)
        offices = _parse_all(records, lambda record: parse_office(record, lines), OFFICES_FILE)
        findings: list[Finding] = []
        closures: list[Closure] = []
        if (self.path / FINDINGS_FILE).exists():
            findings = _parse_all(_records(read_json(self.path / FINDINGS_FILE, FINDINGS_FILE), "findings",
                                           FINDINGS_FILE), parse_finding, FINDINGS_FILE)
        if (self.path / CLOSURES_FILE).exists():
            closures = _parse_all(_records(read_json(self.path / CLOSURES_FILE, CLOSURES_FILE), "closures",
                                           CLOSURES_FILE), parse_closure, CLOSURES_FILE)
        self._offices, self._findings, self._closures = offices, findings, closures
        return self

    # --- DirectorySource ----------------------------------------------------------------------------------

    def fetch_offices(self, *, states: Optional[Iterable[str]] = None, since=None) -> list[SourceOffice]:
        """Every office in the file, or those in `states`. A file has no dates, so `since` is not used."""
        self.load()
        wanted = {s.strip().upper() for s in states} if states is not None else None
        return [o for o in self._offices if wanted is None or o.state in wanted]

    def find_office(self, candidate: Candidate) -> Optional[Match]:
        """The one record with the candidate's name and town (and state, when the candidate gives one); failing
        that, the one record in that town with the candidate's phone. None when there is none or more than one."""
        self.load()
        name, town, state = _key(candidate.name), _key((candidate.town or "").split(",")[0]), \
            (candidate.state or "").strip().upper()
        if not name:
            return None
        in_town = [o for o in self._offices if _key(o.town) == town and (not state or o.state == state)]
        named = [o for o in in_town if _key(o.name) == name]
        if len(named) == 1:
            return Match(ref=named[0].ref, office=named[0])
        if named:
            return None
        phone = _phone_key(candidate.phone)
        if phone:
            phoned = [o for o in in_town if _phone_key(o.phone) == phone]
            if len(phoned) == 1:
                return Match(ref=phoned[0].ref, office=phoned[0])
        return None

    def request_check(self, org: str, offices: Sequence[CheckRequest]) -> int:
        """A file cannot check anything: the requests are accepted and dropped."""
        return len(offices)

    def findings(self, org: str, refs: Sequence[str], *, since=None) -> list[Finding]:
        self.load()
        wanted = set(refs)
        return [f for f in self._findings if f.ref in wanted]

    def closures(self, org: str, refs: Sequence[str], *, since=None) -> list[Closure]:
        self.load()
        wanted = set(refs)
        return [c for c in self._closures if c.ref in wanted]
