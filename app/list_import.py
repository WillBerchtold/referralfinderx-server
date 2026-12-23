"""A clinic's own office list, read into the app's format: the rules a list must pass before any row of it is used.

A list arrives as allow-listed columns and rows of cells (a CSV read by the caller, with only the columns below
sent). This module checks it and writes nothing:

* **The column allow-list.** Exactly these names: `name`, `specialty`, `subspecialty`, `tags`, `town`, `county`,
  `state`, `phone`, `fax`, `new patients`, `children`, `Spanish`, `street`, `postal code`, `website`, `doctor`,
  `wait time`, `ages seen`, and one `insurer:<name>` column per insurer. An insurer cell is read by the closed yes or no rule
  (app/plain_answers.py): a plain yes or no is stored, anything else is unknown and counted for the review, and no
  cell ever refuses the list. An insurer column whose name says NOT ("Ins NOT accepted") is not read at all: its
  answers are left unknown and the review names it. Any other column is refused (`column_not_accepted`); a column that reads as
  notes in any spelling (notes, comments, remarks, memo...) is refused with its own sentence. A
  refusal names the column's position, never its header (a header is the clinic's own text).
* **Caps.** At most `MAX_ROWS` rows and `MAX_CELL` characters a cell (`MAX_TAGS_CELL` for `tags`, a list of names,
  and `MAX_BOOKING_DELAY` for `wait time`, the office editor's cap); the process-wide 1 MB body cap
  (app/main.py, the middleware's 413) stays in front of any route that takes a list.
* **The directory's own download** (app/list_export.py), sent with `own_list`, is read by two rules of its own: a cell
  may be as long as the office keeps it (`OWN_CELL_CAPS`), and an insurer column is a plan of the clinic whatever its
  name ("Remarkable Health", "Non-Medicaid"). Its names and cells get every screen below.
* **The screens.** `phi_guard.check_value` on every row, then the patient-information screen
  (`screen_for_patient_information`, below) on each row as a dict. A refusal names the row number
  only (its 1-based position in `rows[]`), never a value. Each insurer column's name is kept, so it gets the
  same: `phi_guard.check_text`, `markup_guard.check_name`, then the screen, a refusal naming the column number only.
* **The fingerprint**: the SHA-256, in lowercase hex, of the UTF-8 bytes of the canonical accepted rows. The
  canonical form is a JSON array with one object per accepted row, in the order the rows were sent; each object
  maps every accepted column's canonical name to its cell, Unicode NFC-normalized and stripped of surrounding
  white space; keys are sorted, separators are "," and ":" with no spaces, and non-ASCII characters are written
  as themselves. A row whose cells are all blank is not an accepted row. So one list is one fingerprint whatever
  the case, the column order or the file's spacing, and one changed cell changes it.
* **Locations**: the distinct (name, town) pairs among the accepted rows, compared case-blind with
  spacing ignored; a row with no name is not a location.

`leads_from_rows(rows)` turns the accepted rows into `ListLead`s, the shape `app/list_import_add.py` matches and
adds, in memory (nothing is written).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from . import markup_guard, phi_guard, plain_answers
from .schemas import MAX_ADDRESS_LINE, MAX_BOOKING_DELAY, MAX_PROVIDER_NAME, MAX_SUBSPECIALTY, MAX_WEBSITE

MAX_ROWS = 5000
MAX_COLUMNS = 200
# The per-cell cap.
MAX_CELL = 200
# A tags cell holds several names ("Sleep studies; EMG; Botox"). They are kept with the subspecialty in one text, the
# one the office editor saves, so the cap is the editor's (the load also checks the two together).
MAX_TAGS_CELL = 400
CELL_CAPS = {"tags": MAX_TAGS_CELL, "wait_time": MAX_BOOKING_DELAY}
# The directory's own download holds what an office may hold, and its doctor cell names everyone at the office.
MAX_DOCTOR_CELL = 10_000
OWN_CELL_CAPS = {"name": MAX_PROVIDER_NAME, "subspecialty": MAX_SUBSPECIALTY, "street": MAX_ADDRESS_LINE,
                 "website": MAX_WEBSITE, "tags": MAX_TAGS_CELL, "doctor": MAX_DOCTOR_CELL,
                 "wait_time": MAX_BOOKING_DELAY}
INSURER_PREFIX = "insurer:"
MAX_INSURER_NAME = 120

# The cell columns, in the list's canonical order (the column allow-list below maps its names onto these).
CELL_COLUMNS = ("name", "specialty", "subspecialty", "town", "state", "phone", "fax", "new_patients", "children",
                "spanish", "street", "postal_code", "website", "tags", "county", "doctor", "wait_time", "ages_seen")
# The cells a clinic writes in its own words, where "<" is one of them ("<2 weeks", "<18"): only web-page code is
# refused there, as in the office editor. In every other cell a "<" or ">" is refused.
_FREE_TEXT = frozenset({"wait_time", "ages_seen"})

# The canonical column names a caller sends, and the cell each one fills.
COLUMNS: dict[str, str] = {
    "name": "name",
    "specialty": "specialty",
    "subspecialty": "subspecialty",
    "town": "town",
    "state": "state",
    "phone": "phone",
    "fax": "fax",
    "new patients": "new_patients",
    "children": "children",
    "Spanish": "spanish",
    "street": "street",
    "postal code": "postal_code",
    "website": "website",
    "tags": "tags",
    "county": "county",
    # A list kept by doctor: the person who sees patients at the office (several in one cell, split by ; or a
    # line break).
    "doctor": "doctor",
    # How long a new patient waits for a visit, in the clinic's own words (the office's booking delay).
    "wait time": "wait_time",
    # The ages the office sees, in the words the directory shows them in (ages.read_cell).
    "ages seen": "ages_seen",
}
assert set(COLUMNS.values()) == set(CELL_COLUMNS)

# The fifty states and DC.
STATE_NAMES: dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin",
    "WY": "Wyoming",
}
US_STATE_CODES = frozenset(STATE_NAMES)

NOTES_SENTENCE = "Their list has a notes column. Notes are never taken; save the list without it."
_NOTES_WORDS = re.compile(r"note|comment|remark|memo|annotation", re.I)
# Words that hold a notes word but name no notes column ("Memorial ..." is an insurer's or a hospital's name).
_NOT_NOTES = re.compile(r"memorial", re.I)

CODE_COLUMN = "column_not_accepted"
CODE_ROWS = "list_too_long"
CODE_CELL = "cell_too_long"
CODE_SHAPE = "row_shape"
CODE_PATIENT = "patient_information"
CODE_NO_NAME = "name_column_missing"
CODE_EMPTY = "list_empty"


# ---------------------------------------------------------------------------
# The patient-information screen. Deliberately narrow -- "not taking new
# patients" and similar administrative mentions in general terms are
# expected; this screen looks for an actual identifier -- a birth date, a
# record number, a name -- never the bare word "patient".
# ---------------------------------------------------------------------------

class PatientInformationRefused(RuntimeError):
    """Raised by `screen_for_patient_information` on any hit."""


_PATIENT_INFO_PATTERNS = (
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "a social-security-number-shaped value"),
    (re.compile(r"\bsocial security\b", re.I), '"social security"'),
    (re.compile(r"\bdate of birth\b", re.I), '"date of birth"'),
    (re.compile(r"\bd\.?o\.?b\.?\s*[:=]", re.I), '"DOB"'),
    (re.compile(r"\bmedical record (?:number|no\.?|#)\b", re.I), '"medical record number"'),
    (re.compile(r"\bmrn\s*[:#=]", re.I), '"MRN"'),
    (re.compile(r"\bpatient(?:'s)? name\s*[:=]", re.I), '"patient name"'),
)


def screen_for_patient_information(rows: list) -> None:
    """Refuse the whole list on any hit, in any field of any row: every string value of every row is
    scanned."""
    for row in rows:
        for column, value in row.items():
            if not isinstance(value, str) or not value:
                continue
            for pattern, label in _PATIENT_INFO_PATTERNS:
                if pattern.search(value):
                    raise PatientInformationRefused(
                        f"Refusing to stage: row {row.get('id', '?')!r}, field {column!r} looks like it "
                        f"holds patient information ({label}). R1 needs this file cleaned before it can "
                        "be staged.")


class ListRefused(Exception):
    """A list the server will not take: a 422 whose detail is `{code, message}` (and `row` / `column` when the
    refusal is about one). Carries no cell value and no column header."""

    def __init__(self, code: str, message: str, *, row: Optional[int] = None, column: Optional[int] = None):
        super().__init__(code)
        self.code = code
        self.message = message
        self.row = row
        self.column = column

    def detail(self) -> dict:
        out: dict[str, object] = {"code": self.code, "message": self.message}
        if self.row is not None:
            out["row"] = self.row
        if self.column is not None:
            out["column"] = self.column
        return out


@dataclass
class ParsedList:
    """The accepted list: the columns as sent, the accepted rows (by cell name), the counts and the
    fingerprint."""
    columns: list[str]
    rows: list[dict]               # {"row_no", cell columns..., "insurers"}
    locations: int
    fingerprint: str
    insurer_names: list[str] = field(default_factory=list)
    # Insurer cells that were not a plain yes or no, by their text; and the insurer columns not read because their
    # name says NOT.
    unclear: Counter = field(default_factory=Counter)
    unread_columns: list[str] = field(default_factory=list)
    # The directory's own download, read by its own rules (the module docstring).
    own_list: bool = False


def _clean(value) -> str:
    if value is None:
        return ""
    return unicodedata.normalize("NFC", str(value)).strip()


def is_notes_column(header: str) -> bool:
    """Every spelling of a notes column (notes, Notes , NOTES, patient
    notes, comments, remarks, memo...), an insurer column's name included (`insurer:Notes`)."""
    return bool(_NOTES_WORDS.search(_NOT_NOTES.sub(" ", header or "")))


def _screen_header(i: int, insurer: str) -> None:
    """An insurer column's name is the clinic's own text and is kept: both door checks (their own refusals),
    then the patient-information screen on it the way it reads a cell, naming the column number only."""
    phi_guard.check_text("columns", insurer)
    markup_guard.check_name("columns", insurer)
    try:
        screen_for_patient_information([{"column": insurer}])
    except PatientInformationRefused:
        raise ListRefused(
            CODE_PATIENT,
            f"Column {i} looks like it holds patient information. Nothing was kept; clean that column's name and "
            "choose the file again.",
            column=i) from None


def check_columns(columns: list, own_list: bool = False) -> list[tuple[str, Optional[str]]]:
    """[(cell name or "insurer", insurer name or None)] per column, or `ListRefused`. In the directory's own download
    (`own_list`) an insurer column is a plan's name, whatever words it holds."""
    if not isinstance(columns, list) or not columns:
        raise ListRefused(CODE_COLUMN, "Their list has no columns we take.")
    if len(columns) > MAX_COLUMNS:
        raise ListRefused(CODE_COLUMN, f"Their list has more than {MAX_COLUMNS} columns.")
    out: list[tuple[str, Optional[str]]] = []
    seen: set[str] = set()
    for i, header in enumerate(columns, start=1):
        if not isinstance(header, str):
            raise ListRefused(CODE_COLUMN, f"Column {i} is not one we take. Only the columns shown are sent.",
                              column=i)
        insurer_name = header[len(INSURER_PREFIX):] if header.startswith(INSURER_PREFIX) else None
        own_plan = own_list and insurer_name is not None
        if is_notes_column(header) and not own_plan:
            # Checked first, so an insurer column named like notes (`insurer:Notes`) is refused too.
            raise ListRefused(CODE_COLUMN, NOTES_SENTENCE, column=i)
        if insurer_name is not None and insurer_name == _clean(insurer_name) \
                and 1 <= len(insurer_name) <= MAX_INSURER_NAME:
            # An insurer column: its cells are read by the yes or no rule; its name is screened like a cell.
            key, insurer = "insurer", insurer_name
            _screen_header(i, insurer)
            if says_not(insurer) and not own_plan:
                # "Ins NOT accepted", "No Medicaid": a Y there would be a no. Its answers are not read (left
                # unknown), whatever sent it; the web app sends such a column by its plan's own name, read the way
                # the person chose.
                key = "unread"
        elif header in COLUMNS:
            key, insurer = COLUMNS[header], None
        else:
            # A plain, generic refusal for a column off the list; its header is not echoed.
            raise ListRefused(CODE_COLUMN, f"Column {i} is not one we take. Only the columns shown are sent.",
                              column=i)
        marker = header.casefold()
        if marker in seen:
            raise ListRefused(CODE_COLUMN, f"Column {i} is sent twice.", column=i)
        seen.add(marker)
        out.append((key, insurer))
    if ("name", None) not in out and ("doctor", None) not in out:
        raise ListRefused(CODE_NO_NAME, "Their list needs its name or doctor column.")
    return out


_NEGATION = re.compile(r"\b(?:not|non|no|doesn t|doesnt|don t|dont|won t|wont|isn t|declined|declines|denied|"
                       r"excluded|excludes|excluding|except|refuses|refused|out of network|oon|never)\b")
_NOT_NEGATION = re.compile(r"\b(?:yes no|y n|y or n|yes or no|no fault|no of|no number)\b|\bno$")


def says_not(heading: str) -> bool:
    """Whether a column heading says the opposite of what it names ("Ins NOT accepted", "Not taking Medicaid",
    "No kids", "Medicaid - out of network"). "Y/N", "Yes/No", "No-Fault" and a trailing "No." (a number) are not."""
    text = re.sub(r"\bno\.\s*(?=of\b|\d)", "number ", heading or "", flags=re.I)
    folded = " ".join(re.findall(r"[a-z0-9]+", text.casefold().replace("'", "").replace("’", "")))
    folded = re.sub(r"\b(doesn|don|won|isn) t\b", r"\1 t", folded)
    return bool(_NEGATION.search(" ".join(_NOT_NEGATION.sub(" ", folded).split())))


def _screen_row(row_no: int, cells: dict, passed: Optional[set] = None) -> None:
    """phi_guard first, then the patient-information screen, on one row as a dict; refusals name the row number
    only. Every screen reads one cell (or column name) at a time, so a (column, value) pair in `passed` (the pairs
    earlier rows already passed) is not read again: a list repeats its towns, Y and N cells and specialties."""
    fresh = {k: v for k, v in cells.items() if passed is None or (k, v) not in passed}
    if not fresh:
        return
    try:
        phi_guard.check_value("row", fresh)
    except phi_guard.PhiRefused as exc:
        raise ListRefused(CODE_PATIENT, f"Row {row_no}: {phi_guard.refusal_message(exc.labels)}",
                          row=row_no) from None
    except (phi_guard.InvalidText, phi_guard.TextTooLong, phi_guard.PhiPayloadTooDeep):
        raise ListRefused(CODE_CELL, f"Row {row_no} holds text that cannot be stored.", row=row_no) from None
    try:
        screen_for_patient_information([fresh])
    except PatientInformationRefused:
        raise ListRefused(
            CODE_PATIENT,
            f"Row {row_no} looks like it holds patient information. Nothing was kept; clean that row and "
            "choose the file again.",
            row=row_no) from None
    for column, value in fresh.items():
        refused, message = ((markup_guard.text_refused, markup_guard.TEXT_MESSAGE) if column in _FREE_TEXT
                            else (markup_guard.name_refused, markup_guard.NAME_MESSAGE))
        if isinstance(value, str) and refused(value):
            raise ListRefused(CODE_CELL, f"Row {row_no}: {message}", row=row_no)
    if passed is not None:
        passed.update(fresh.items())


def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").casefold()))


def canonical_bytes(rows: list[dict], columns: list[tuple[str, Optional[str]]], headers: list[str]) -> bytes:
    """The canonical accepted rows (the module docstring), as UTF-8 bytes."""
    out = []
    for row in rows:
        obj = {}
        for header, (key, _insurer) in zip(headers, columns):
            if key in ("insurer", "unread"):
                obj[header] = (row.get("insurer_cells") or {}).get(header, "")
            else:
                obj[header] = row[key]
        out.append(obj)
    return json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def fingerprint_of(rows: list[dict], columns: list[tuple[str, Optional[str]]], headers: list[str]) -> str:
    return hashlib.sha256(canonical_bytes(rows, columns, headers)).hexdigest()


def parse_list(columns: list, rows: list, own_list: bool = False) -> ParsedList:
    """The whole check, in order: columns, row count, row shape and cell caps, then each row's screens.
    Raises `ListRefused` (or `phi_guard`'s own refusals for an insurer header); writes nothing. `own_list`: the
    directory's own download, by its own rules (the module docstring)."""
    spec = check_columns(columns, own_list)
    caps = OWN_CELL_CAPS if own_list else CELL_CAPS
    if not isinstance(rows, list):
        raise ListRefused(CODE_SHAPE, "The rows are not a list.")
    if len(rows) > MAX_ROWS:
        raise ListRefused(CODE_ROWS, f"Their list has more than {MAX_ROWS:,} rows. Send at most {MAX_ROWS:,}.")
    stored: list[dict] = []
    passed: set = set()
    insurer_names = [ins for key, ins in spec if key == "insurer"]
    unclear: Counter = Counter()
    for i, raw in enumerate(rows, start=1):
        if not isinstance(raw, list) or len(raw) != len(spec):
            raise ListRefused(CODE_SHAPE, f"Row {i} does not have one cell for each column.", row=i)
        row: dict[str, object] = {c: "" for c in CELL_COLUMNS}
        insurers: dict[str, str] = {}
        typed: dict[str, str] = {}
        for header, cell, (key, insurer) in zip(columns, raw, spec):
            if cell is not None and not isinstance(cell, (str, int, float)):
                raise ListRefused(CODE_SHAPE, f"Row {i} has a cell that is not text.", row=i)
            value = _clean(cell)
            cap = caps.get(key, MAX_CELL)
            if len(value) > cap:
                raise ListRefused(CODE_CELL, f"Row {i} has a cell longer than {cap} characters.", row=i)
            if key in ("insurer", "unread"):
                # Read once every row is in (a lone 0 or 1 is an answer only in a column of 0 and 1).
                if value:
                    typed[header] = value
                    if key == "insurer":
                        insurers[insurer] = value
            else:
                row[key] = value
        if not any(row.values()) and not typed:
            continue  # a blank line of the file: not a row
        cells = {k: v for k, v in row.items() if v}
        cells.update(typed)
        _screen_row(i, cells, passed)
        row["row_no"] = i
        row["insurers"] = insurers or None
        row["insurer_cells"] = typed or None
        stored.append(row)
    if not stored:
        raise ListRefused(CODE_EMPTY, "Their list has no rows.")
    binary = {ins for ins in insurer_names
              if plain_answers.is_binary((r["insurers"] or {}).get(ins, "") for r in stored)}
    for r in stored:
        for ins, value in list((r["insurers"] or {}).items()):
            mark = plain_answers.answer(value, "insurer", ins in binary)
            if plain_answers.not_plain(value, "insurer", ins in binary):
                unclear[value] += 1
            if mark in ("Y", "N"):
                r["insurers"][ins] = mark
            else:
                r["insurers"][ins] = "U"
    unread = [ins for key, ins in spec if key == "unread"]
    locations = {(_key(r["name"]), _key(r["town"])) for r in stored if _key(r["name"])}
    headers = list(columns)
    return ParsedList(columns=headers, rows=stored, locations=len(locations),
                      fingerprint=fingerprint_of(stored, spec, headers), insurer_names=insurer_names,
                      unclear=unclear, unread_columns=unread, own_list=own_list)


# ---------------------------------------------------------------------------
# The accepted rows as leads.
# ---------------------------------------------------------------------------


_STATE_BY_NAME = {name.casefold(): code for code, name in STATE_NAMES.items()}
_YES = {"yes", "y", "true", "1"}


def state_code(value: str) -> str:
    """'RI', 'ri', 'Rhode Island' -> 'RI'; anything else ''."""
    text = _clean(value)
    if text.upper() in STATE_NAMES:
        return text.upper()
    return _STATE_BY_NAME.get(text.casefold(), "")


def is_yes(value: str) -> bool:
    return _clean(value).casefold() in _YES


@dataclass
class ListLead:
    """One accepted row in the shape `app/list_import_add.py` reads: the cells its match and its add use.
    Never added to a session."""
    row_no: int
    provider_name: str
    location: str                  # the town
    phone: str
    state: str = ""                # the two-letter code, '' when the list gave none or one we do not know
    specialty: str = ""
    subspecialty: str = ""
    fax: str = ""
    children: str = ""
    spanish: str = ""
    # The street, ZIP and website cells, as typed (add_list_offices screens them).
    street: str = ""
    postal_code: str = ""
    website: str = ""
    # Tags (names separated by ; or ,) and the town's county, as typed.
    tags: str = ""
    county: str = ""


def leads_from_rows(rows: list[dict]) -> list[ListLead]:
    """`ParsedList.rows` as leads, in list order; nothing is written."""
    return [
        ListLead(
            row_no=row["row_no"], provider_name=row["name"], location=row["town"], phone=row["phone"],
            state=state_code(row["state"]), specialty=row["specialty"], subspecialty=row["subspecialty"],
            fax=row["fax"], children=row["children"], spanish=row["spanish"],
            street=row["street"], postal_code=row["postal_code"], website=row["website"])
        for row in rows
    ]
