"""A Master loads the clinic's own spreadsheet of offices into its own directory: the preview and the load.

The web app reads the file on the person's computer and sends only the columns they chose, under the list's own
column names (app/list_import.py: `name`, `town`, `state`, ..., `insurer:<name>`). The file itself never arrives.
`load(db, user, body, apply=...)` reads the rows (steps 1, 3 and 4) the same way for the review and the load. The
review writes nothing and takes no lock, so it stays quick while a person answers; the load takes the lock and
reads again before it writes:

1. the list's own checks (`list_import.parse_list`: the column allow-list, the notes refusal, the caps, the
   patient-information screens; a refusal names a row or column number, never a value);
2. for the load only, the clinic's list lock (`snapshots.lock_clinic_list`), so a load never interleaves an Undo,
   another load or a catalog change;
3. each row placed: its state (its own cell, a ", ST" ending on its town, or the one state the person chose for
   rows without one), then its town and specialty names. The spreadsheet's own values define the clinic's lists.
   Each typed value (a town, a specialty, a subspecialty, a tag, an insurance heading) gets one outcome from
   `list_names.suggest` (the answer `GET /vocabulary/standard` gives, read with the row's state, ZIP and county),
   covering every row with that value: a known spelling becomes the standard name (a town
   of the clinic, or the one Census town the loaded geography gives it, shown by its standard name); a close
   spelling, or a town name several Census towns share, is offered and applied only if the person accepts it;
   anything else is kept as typed (a town as the clinic's own town of that state). The person's answers come
   back in `answers` ("keep" keeps a standard spelling as typed). A `tags` cell holds several tags, separated by
   ; or ,; each is read on its own, and they are kept with the subspecialty cell in the office's one tags text, as
   the office editor keeps them. A ZIP or `county` cell settles a town name two Census towns of the state share;
   the county is kept on a town that is the clinic's own. Spellings are merged only when clearly the same
   (case, spacing, punctuation, a trailing ", ST", "Town of", "Saint"/"St"). A row with no town is added without
   one, as an office added by hand may be. A row with no name, whose state cannot be read, that is a totals row
   or a name alone, "needs a look". At most `MAX_DISTINCT` different values of a kind are read one by one; the
   rest are kept as typed and counted (`unread`);
4. repeats: two rows are one office when they have the same name, town and specialty and no phone, fax or street
   that differs (a row that gives one where the other is blank still matches). A repeat is set aside with the
   row it repeats; the same rule finds offices already in the clinic's directory, which are never changed, only
   counted. The same name in two towns, or one office's two departments, stay two offices. A list kept by doctor
   (a `doctor` column, `doctors_in`) has a row per doctor: rows of one office join, with all their doctors, the
   tags of each, and their insurance answers (where the doctors of one office differ on a plan, the answer is
   left unknown and said in `disagree`). With no office name the doctor's name is the office's, as when an office
   is added by hand;
5. when anything is to be added: a snapshot first (action `clinic_list`, so the Undo in Undo history removes what
   this load added, app/snapshots.py), a town row for each town the clinic does not have yet, the offices
   (`list_import_add.add_offices`, history type `clinic_list`), its doctors (`_add_doctors`: a provider of the
   clinic, one per person, linked to each of their offices), and each office's answer for every insurance
   column, against plans of the clinic (`_check_plans`): a heading the insurance list knows exactly is a plan
   linked to that line; an insurer alone is a plan linked to each line the person said it covers; anything else is
   the clinic's own plan named by the heading (found by name, or added with no link; one per line when the person
   said which lines a column headed by an unknown insurer covers), or a plan they chose. A heading asked as a
   question ("Takes Medicaid?") is read by its plain words. Two columns that answer one plan give one answer
   where they agree; where they differ the row's answer is left unknown (`combined`, `disagree`);
6. one audit row, `directory.list_loaded`, with counts only.

The review's counts are the ones the load gives. A load of the same file twice adds nothing the second time: every
office is then already there. Each load's offices carry the load's own key, so the Undo of one load removes only
what that load added.

New patients, children and Spanish are kept as the list says them (`status_of`): yes is accepted, no is declined,
a yes or no followed by more ("yes - 3 month wait") is that, and a word that answers that column ("Sí" for Spanish,
"Kids only" for children) is read; anything else (blank, "Waitlist", "12+", "call", "?") is unknown.

A wait time is kept as typed; one that is only a date, or only a number with no unit, is named in `blanked`. Ages seen
are read by `ages.read_cell`; a cell it cannot read is left blank and named in `blanked`, like a ZIP code.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from . import (
    ages,
    audit,
    geo_names,
    list_import,
    list_import_add,
    list_names,
    plain_answers,
    snapshots,
    standard_names,
    vocabulary,
)
from .geo_write import find_or_make_town
from .list_import import STATE_NAMES, ListLead, ListRefused
from .models import (
    AgeRange,
    GeoTown,
    InsuranceNode,
    InsurancePlan,
    Office,
    OfficeInsuranceStatus,
    OfficeProvider,
    Organization,
    Provider,
    Status,
    Town,
    User,
)
from .schemas import MAX_SUBSPECIALTY

LOAD_EVENT = "directory.list_loaded"
SNAPSHOT_DESCRIPTION = "Before adding {n} offices from a spreadsheet"

# The reasons a row needs a look (its office is not added), and the reasons an office is already there.
NO_NAME = "No office name."
NO_STATE = "No state. Choose the state for rows without one at the top of the review, or add it to the row."
UNKNOWN_STATE = "The state is not one we know. Use a two-letter state such as RI."
NO_TOWN = "No town."
SAME_AS_ROW = "Same office as row {row}: the same name, town and specialty, and no phone, fax or street that differs."
# A repeat that names another doctor of the office: the office is added once, with every doctor.
DOCTOR_JOINS = "Same office as row {row}, with another doctor: {doctor} is added to it."
ALREADY_HERE = ("Already in your directory: an office with the same name, town and specialty, and no phone, fax or "
                "street that differs. It was not changed.")
# What is said beside a wait or ages cell of an added office (`blanked`). Two rows of one office can say different things,
# and so can one row's children answer and its ages: what cannot be told is left blank, never chosen.
AGES_UNREAD = ("These ages could not be read, so they are not loaded. Write them like “5 to 12”, “18 and over” or "
               "“All ages”.")
AGES_DIFFER = "Row {row} says “{ages}” for the same office, so the office’s ages are left blank."
WAITS_DIFFER = "Row {row} says “{wait}” for the same office, and that wait is kept."
WAIT_IS_A_DATE = ("This is only a date. It is kept as typed. Excel can turn “2-3” into a date: write “2 to 3 weeks” if "
                  "that is what was meant.")
WAIT_HAS_NO_UNIT = ("This is only a number, with no unit. It is kept as typed. Write it with its unit, like “4 days” or "
                    "“4 weeks”.")
NO_CHILDREN = "This row says no children, and its ages include children, so the ages are left blank."
NO_CHILDREN_ROW = "Row {row} says no children, and these ages include children, so the office’s ages are left blank."
SEES_CHILDREN = "This row says it sees children, and its ages start at 18 or later, so the ages are left blank."
SEES_CHILDREN_ROW = ("Row {row} says the office sees children, and these ages start at 18 or later, so the office’s ages "
                     "are left blank.")
# In the directory's own download both answers are kept, as the directory holds them, and the row is named.
NO_CHILDREN_KEPT = "This row says no children, and its ages include children. Both are kept, so check which is right."
SEES_CHILDREN_KEPT = ("This row says it sees children, and its ages start at 18 or later. Both are kept, so check which is "
                      "right.")
# The most different values of one kind (specialties, subspecialties, tags, insurance headings) read against the
# standard names in one load; the rest are kept as typed, and the review says how many.
MAX_DISTINCT = 400

PLAN_NOT_FOUND = "One of the chosen plans is no longer there. Reload the page and choose again."
PLAN_NAME_TAKEN = "Another insurance plan in this clinic already has that name."
NOT_A_CLINIC = "Only a clinic's own directory can take a spreadsheet."

_WORDS = re.compile(r"[a-z0-9]+")
_TOWN_PREFIX = re.compile(r"^(?:town|city|village|borough|township) of\s+", re.I)


# ---------------------------------------------------------------------------
# Doctors: a list kept by doctor names the person who sees patients at the office.
# ---------------------------------------------------------------------------

# Credentials written after a name ("Ames, Rita MD", "Sam Bowen, D.O.").
CREDENTIALS = frozenset({
    "MD", "DO", "NP", "PA", "PAC", "APRN", "CNP", "FNP", "FNPC", "FNPBC", "DNP", "RN", "LCSW", "LICSW", "LISW",
    "LPC", "LPCC", "LMFT", "LMHC", "LMSW", "MSW", "PSYD", "PHD", "DPM", "DDS", "DMD", "OD", "AUD", "DC", "DPT",
    "PT", "OT", "OTR", "OTRL", "SLP", "CCCSLP", "RD", "MBBS", "FACC", "FACS", "FAAP", "FACP", "CRNP", "ANP",
    "PMHNP", "PMHNPBC", "NPC", "CNM", "MPH", "LAC", "LADC", "LCDC", "BCBA", "CPNP", "AGNP", "DMSC",
})
_CRED_KEY = re.compile(r"[^A-Z]")
_HONORIFIC = re.compile(r"^\s*(?:dr|doctor)\.?\s+", re.I)
_PAREN = re.compile(r"\s*\([^)]*\)")
_BLANKS = re.compile(r"[^\S\n]+")
_NEXT_DOCTOR = re.compile(r"\s*(?:;|\n|\s/\s)\s*")
# "Rita Ames [LMHCA]": the name exactly as written, then the credentials. The directory's own download
# (app/list_export.py) writes a doctor this way when the rules below would read the plain form as another name.
_AS_WRITTEN = re.compile(r"^([^\[\]]*[^\[\]\s])\s*\[([^\[\]]*)\]$")
_BRACKETS_OR_NEXT = re.compile(r"\[[^\[\]]*\]|" + _NEXT_DOCTOR.pattern)


def is_credential(word: str) -> bool:
    return _CRED_KEY.sub("", (word or "").upper()) in CREDENTIALS and bool(word.strip(" .,"))


@dataclass
class Doctor:
    """One doctor as a list names them: the name shown ("Rita Ames"), its parts, and the credentials ("MD")."""
    full_name: str
    first_name: str
    last_name: str
    credentials: str

    @property
    def shown(self) -> str:
        """The name as an office is named after a doctor alone: "Rita Ames, MD"."""
        return f"{self.full_name}, {self.credentials}" if self.credentials else self.full_name

    @property
    def key(self) -> str:
        return _fold(self.full_name)


def _doctor_parts(cell: str, own_list: bool) -> list[str]:
    """A doctor cell, one part per doctor. A run of blanks is one blank first, so a cell of them costs nothing. In the
    directory's own download, what is inside square brackets is one doctor's credentials ("[MD / PhD]")."""
    text = _BLANKS.sub(" ", cell or "")
    if not own_list:
        return _NEXT_DOCTOR.split(text)
    parts, start = [], 0
    for found in _BRACKETS_OR_NEXT.finditer(text):
        if not found.group().startswith("["):
            parts.append(text[start:found.start()])
            start = found.end()
    return [*parts, text[start:]]


def doctors_in(cell: str, own_list: bool = False) -> list[Doctor]:
    """The doctors one cell names: "Ames, Rita MD", "Rita Ames, M.D.", "Dr. Sam Bowen DO", several split by ; or a
    line break. "Last, First" is turned round; credentials are kept apart; a note in brackets stays with the name.
    In the directory's own download (`own_list`), "Rita Ames [LMHCA]" is taken as written, the credentials in the
    square brackets."""
    out: list[Doctor] = []
    for part in _doctor_parts(cell, own_list):
        written = _AS_WRITTEN.match(part.strip()) if own_list else None
        if written and _fold(written.group(1)):
            full = " ".join(written.group(1).split())
            first, _, last = full.rpartition(" ")
            out.append(Doctor(full_name=full, first_name=first, last_name=last,
                              credentials=" ".join(written.group(2).split())))
            continue
        # Read up to the last ")" only: past it no "(" closes, and looking for one from each is slow.
        closed = part.rfind(")") + 1
        notes = " ".join(m.strip() for m in _PAREN.findall(part[:closed]))
        text = _HONORIFIC.sub("", _PAREN.sub("", part[:closed]) + part[closed:]).strip(" ,")
        if not _fold(text):
            continue
        words = re.split(r"(?<=,)\s*|\s+", text)
        creds: list[str] = []
        while words and (is_credential(words[-1].rstrip(",")) or not words[-1].strip(" ,")):
            word = words.pop().strip(" ,")
            if word:
                creds.insert(0, word.replace(".", "").upper())
        rest = " ".join(w for w in words).strip(" ,")
        if "," in rest:
            last, _, first = rest.partition(",")
            last, first = last.strip(), first.strip(" ,")
            # A trailing credential after the comma ("Bowen, Sam, DO") was taken above; "Last, First" turns round.
            full = f"{first} {last}".strip()
        else:
            bits = rest.split()
            first, last = (" ".join(bits[:-1]), bits[-1]) if len(bits) > 1 else ("", rest)
            full = rest
        if notes:
            full = f"{full} {notes}"
        out.append(Doctor(full_name=" ".join(full.split()), first_name=first, last_name=last,
                          credentials=", ".join(creds)))
    return out


_STATUS = {"Y": Status.accepted, "N": Status.declined}


def status_of(value: str, kind: str = "", binary: bool = False) -> Status:
    """A new patients (`kind` "new_patients"), children ("pedi") or Spanish ("spanish") cell by the closed yes or
    no rule (app/plain_answers.py): a plain answer, or a plain answer with a note that does not say the opposite
    ("Y - 3 month wait"). Anything else ("Not sure", "Closed Saturdays", "0+") is unknown, never guessed."""
    return _STATUS.get(plain_answers.answer(value, kind, binary), Status.unknown)


# Words written short or long in town names; both fold to one spelling ("St Louis", "Saint Louis", "St. Louis").
_SHORT = {"saint": "st", "sainte": "ste", "mount": "mt", "fort": "ft", "north": "n", "south": "s", "east": "e",
          "west": "w"}


def _fold(text: str) -> str:
    return " ".join(_WORDS.findall((text or "").casefold()))


_COUNTY_WORDS = {"county", "parish", "borough", "census", "area", "municipality", "city", "and", "co"}
_TAG_SPLIT = re.compile(r"[;,]")


def _county_key(text: str) -> str:
    """A county's spelling with case, punctuation and the word "County" (Parish, Borough...) set aside."""
    return " ".join(w for w in _WORDS.findall((text or "").casefold()) if w not in _COUNTY_WORDS)


def split_tags(cell: str) -> list[str]:
    """A tags cell's names, in order, each once (case and spacing aside)."""
    out: list[str] = []
    seen: set = set()
    for part in _TAG_SPLIT.split(cell or ""):
        name = " ".join(part.split())
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            out.append(name)
    return out


def _town_key(text: str) -> str:
    """A town's spelling with case, spacing, punctuation and the usual short words set aside."""
    return " ".join(_SHORT.get(w, w) for w in _WORDS.findall((text or "").casefold()))


@dataclass
class LoadLead(ListLead):
    """A row as `list_import_add.add_offices` reads it, with what this load placed: the town row, the town's other
    name, the location shown, the three answers and the insurance cells."""
    town_id: Optional[int] = None
    place_id: Optional[str] = None
    location_text: Optional[str] = None
    statuses: Optional[dict] = None
    insurers: dict = field(default_factory=dict)
    # The geography's id of a town the clinic does not have yet (its towns row is made on load).
    geoid: Optional[str] = None
    # The state cell as typed ('' when blank), for its reason only.
    typed_state: str = ""
    # A town neither the clinic nor the geography names alone: added as written (this text).
    written: Optional[str] = None
    # No town at all: the office is added without one.
    no_town: bool = False
    # The doctors the row names (a list kept by doctor), and those of its repeats.
    doctors: list = field(default_factory=list)
    # The wait for a visit, as typed; and the ages seen, as typed and as read (None: the cell cannot be read). Each with
    # the row it came from, which is a later one when the office's first row has a blank cell.
    booking_delay: str = ""
    wait_row: int = 0
    ages_seen: str = ""
    age_ranges: Optional[list] = None
    ages_row: int = 0
    # Every cell that gave these ages (rows of one office can write the same ages two ways); whether another row
    # gave different ones; and the rows that said yes or no to children: [(row, Status)].
    ages_cells: list = field(default_factory=list)
    ages_differ: bool = False
    children_rows: list = field(default_factory=list)


@dataclass
class TownAnswer:
    """What one typed town is (`_Towns.find`): `own` (a town of the clinic), `linked` (the one Census town the
    geography gives it), `choose` (several: `choices`), or `none` (`suggestions`, the closest names)."""
    kind: str
    written: str
    standard: Optional[str]
    town_id: Optional[int] = None
    geoid: Optional[str] = None
    place_id: Optional[str] = None
    card: Optional[str] = None
    choices: list = field(default_factory=list)
    suggestions: list = field(default_factory=list)
    # A linked town's label, which tells same-named towns apart ("Lincoln, Penobscot County").
    label: Optional[str] = None


KEEP = "keep"
# Insurance is insurer x line: a column headed by an insurer alone can be said to cover any of these.
LINES = {"commercial": "Commercial", "medicaid": "Medicaid", "medicare": "Medicare", "duals": "Duals"}


@dataclass
class LoadReport:
    rows: int = 0
    to_add: list = field(default_factory=list)      # [{row, name, town, state}]
    already: list = field(default_factory=list)     # [{row, name, reason}]
    look: list = field(default_factory=list)        # [{row, reason}]
    # A cell of an added office left blank, or kept with something to say: [{row, name, field, typed, reason}]
    # (`reason` empty: the cell could not be read).
    blanked: list = field(default_factory=list)
    # How each different ages cell was read, in the words an office page uses: [{typed, read_as, offices}].
    ages_read: list = field(default_factory=list)
    towns_added: int = 0
    # The typed values the review lists, one per value (app/list_names.py): [{kind, typed, state, offices, outcome,
    # standard, suggestions, chosen}] (`chosen`: the accepted value, "keep", or None).
    names: list = field(default_factory=list)
    plans_added: int = 0
    # The plans this load added, by name.
    new_plans: list = field(default_factory=list)
    # Rows added with no town: [row].
    no_town: list = field(default_factory=list)
    insurance_answers: int = 0
    # Rows given the state the person chose for rows without one: [row].
    state_chosen: list = field(default_factory=list)
    # Values past `MAX_DISTINCT`, kept as typed unread: [{kind, count}].
    unread: list = field(default_factory=list)
    # Insurance columns that answer one plan: [{plan, columns}]; and the rows where they disagree: [{row, plan}].
    combined: list = field(default_factory=list)
    disagree: list = field(default_factory=list)
    # The doctors the offices added name (each person once), and how many are new to the clinic.
    doctors: int = 0
    doctors_added: int = 0
    # Rows that joined an office above them and added its doctor (not a repeat of it).
    joined: int = 0
    unknown_specialties: list = field(default_factory=list)
    # Yes or no cells that were not a plain answer, left unknown: [{text, count}]; and insurer columns not read
    # because their name says NOT.
    unclear: list = field(default_factory=list)
    unread_columns: list = field(default_factory=list)
    towns_loaded: bool = True
    snapshot_id: Optional[str] = None
    applied: bool = False
    added: int = 0
    fingerprint: str = ""

    def counts(self) -> dict:
        return {"rows": self.rows, "to_add": len(self.to_add), "already_there": len(self.already),
                "needs_look": len(self.look), "towns_added": self.towns_added, "plans_added": self.plans_added,
                "insurance_answers": self.insurance_answers}

    def out(self) -> dict:
        return {**self.counts(), "added": self.added, "applied": self.applied, "snapshot_id": self.snapshot_id,
                "adding": self.to_add, "already": self.already, "look": self.look, "blanked": self.blanked,
                "ages_read": self.ages_read,
                "unknown_specialties": self.unknown_specialties, "towns_loaded": self.towns_loaded,
                "names": self.names, "new_plans": self.new_plans,
                "no_town": self.no_town, "state_chosen": self.state_chosen, "unread": self.unread,
                "combined": self.combined, "disagree": self.disagree, "doctors": self.doctors,
                "doctors_added": self.doctors_added, "joined": self.joined,
                "unclear": self.unclear, "unread_columns": self.unread_columns,
                "fingerprint": self.fingerprint}


# ---------------------------------------------------------------------------
# Towns: the clinic's own, then the loaded geography.
# ---------------------------------------------------------------------------

def town_answer(text: str, state: str, zip5: str = "", county: str = "") -> standard_names.Answer:
    """A town nobody is asked about (the directory's own download, a directory source's office, a town already
    stored): the standard-names answer, and past it three questions the row has already answered:
    a county that settles the name outranks a ZIP whose land lies in the next town (one post office often serves
    both), a county the state's list does not have (Connecticut's old ones) decides nothing, and a part of a town
    written as the directory shows it ("Jamaica Plain (Boston)") is that place."""
    if not geo_names.has_county(state, county):
        county = ""
    got = standard_names.answer(text, "town", state, zip5=zip5 or None, county=county or None)
    if got.outcome == standard_names.STANDARD:
        return got
    if zip5 and county:
        by_county = standard_names.answer(text, "town", state, county=county)
        if by_county.outcome == standard_names.STANDARD:
            return by_county
    place = geo_names.place_shown_as(text, state, county or None)
    return standard_names.place_answer(text, place) if place else got


class _Towns:
    """Finds a typed town in one state, with the row's ZIP and county: the clinic's own town kept as typed under that
    spelling first; then the standard-names answer (app/standard_names.py, the one `GET /vocabulary/standard` gives),
    which reads the geography with the ZIP and county; then a town of the clinic carrying that name. A Census town
    is used only when the database holds it (`db load-reference`). The directory's own download (`own_list`) is read
    by `town_answer`."""

    def __init__(self, db: Session, org_id: str, own_list: bool = False):
        self.db = db
        self.org_id = org_id
        self.own_list = own_list
        self.loaded = db.query(GeoTown.geoid).first() is not None
        self._own: dict = {}
        for town_id, name, state, geoid in db.query(Town.id, Town.name, Town.state, Town.geoid).filter(
                Town.org_id == org_id):
            self._own.setdefault(((state or "").upper(), _town_key(name)), []).append((town_id, name, geoid))
        self._found: dict = {}
        self._held: dict = {}  # geoid -> its shown name in the database, or None

    def _shown(self, geoid: str) -> Optional[str]:
        if geoid not in self._held:
            row = self.db.query(GeoTown.display).filter(GeoTown.geoid == geoid).first()
            self._held[geoid] = row[0] if row else None
        return self._held[geoid]

    def find(self, typed: str, state: str, zip5: str = "", county: str = "") -> TownAnswer:
        text = _Towns.written(typed)
        zip5 = zip5 if re.fullmatch(r"[0-9]{5}", zip5 or "") else ""
        key = (state, _town_key(text), zip5, _county_key(county))
        if key not in self._found:
            self._found[key] = self._find(text, state, zip5, " ".join((county or "").split()))
        return self._found[key]

    def _find(self, text: str, state: str, zip5: str, county: str) -> TownAnswer:
        own = self._own.get((state, _town_key(text)), [])
        kept = [r for r in own if r[2] is None]
        if len(kept) == 1:
            town_id, name, geoid = kept[0]
            return TownAnswer("own", text, name, town_id=town_id, geoid=geoid)
        got = None
        if self.loaded and state:
            got = (town_answer(text, state, zip5, county) if self.own_list else
                   standard_names.answer(text, "town", state, zip5=zip5 or None, county=county or None))
            if got.outcome == standard_names.STANDARD and self._shown(got.standard["geoid"]):
                town = got.standard
                place = town.get("place_id")
                return TownAnswer("linked", text, town["name"], geoid=town["geoid"], place_id=place,
                                  card=town["name"] if place else None, label=town.get("label"))
        if len(own) == 1:
            town_id, name, geoid = own[0]
            return TownAnswer("own", text, name, town_id=town_id, geoid=geoid)
        options = [{"geoid": t["geoid"], "name": t["name"], "label": t.get("label") or t["name"]}
                   for t in (got.suggestions if got is not None else ()) if self._shown(t["geoid"])]
        if options:
            return TownAnswer("choose", text, None, choices=options[:8])
        return TownAnswer("none", text, None, suggestions=[])

    def geo(self, geoid: str, state: str) -> Optional[str]:
        """(name shown) of a Census town the database holds, or None: a pick the person sent is checked here."""
        return self._shown(geoid)

    @staticmethod
    def written(typed: str) -> str:
        """The town as it will be added when written: "Town of", a ", ST" ending and extra spaces taken off."""
        text = _TOWN_PREFIX.sub("", " ".join((typed or "").split()))
        tail = list_import_add._STATE_TAIL.search(text)
        if tail and tail.group(1).upper() in STATE_NAMES:
            text = text[:tail.start()].strip()
        return text.strip(" ,")


# ---------------------------------------------------------------------------
# Insurance columns -> the clinic's plans.
# ---------------------------------------------------------------------------

def _check_plans(db: Session, org_id: str, insurer_names: list[str], plans: list, heading,
                 own_list: bool = False) -> dict:
    """{insurer column name: ("plan", InsurancePlan) | ("lines", [InsuranceNode]) | ("own", [names])
    | ("each", ({state: InsuranceNode or own plan name}, heading))}.

    "each" is a heading whose meaning depends on the state, answered "each office's own state": a row is answered
    for its state's line, its state's insurer as a plan of the clinic's own when the heading says no line, or the
    heading as written where its state has neither. A state's answer ("state:NY") is that state's for every row.

    The person's choice for a column first: one of the clinic's plans, lines of the insurance list (`ref_ids`, or
    one `ref_id`: the lines a heading such as "Aetna" covers), "keep" (the clinic's own plan under the heading), or
    the lines a column headed by an unknown insurer alone covers (one own plan per line). Then the review's answer
    for the heading (`heading(name)`): a suggestion accepted, or "keep". With neither, a heading the insurance list
    knows exactly ("Aetna Medicare", "TennCare") is that line; anything else, a suggestion included, is the
    clinic's own plan named by its heading. Two columns may answer one plan: their answers are combined where they
    agree (`_combined_answers`). In the directory's own download (`own_list`) a heading is a plan's name, kept as it
    is."""
    chosen: dict = {}
    for item in plans or []:
        name = item.get("column")
        if name in insurer_names and name not in chosen:
            chosen[name] = item
    out: dict = {}

    for name in insurer_names:
        item = chosen.get(name) or {}
        ref_ids = [r for r in (item.get("ref_ids") or []) if r] or ([item["ref_id"]] if item.get("ref_id") else [])
        if item.get("plan_id") is not None:
            plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org_id,
                                                  InsurancePlan.id == item["plan_id"]).first()
            if plan is None:
                raise HTTPException(409, {"code": "plan_not_found", "message": PLAN_NOT_FOUND})
            out[name] = ("plan", plan)
            continue
        if not ref_ids and not item.get("keep") and not item.get("lines"):
            got = heading(name)
            by_state = got.get("by_state") or {}
            chosen_state = (got["chosen"] or "")[len(list_names.STATE):] if (got["chosen"] or "").startswith(
                list_names.STATE) else None
            if by_state and (got["chosen"] == list_names.EACH or chosen_state in by_state):
                plain = list_names.plain_heading(name)
                found = {st: _meant(db, m, plain) for st, m in by_state.items()}
                if chosen_state:
                    # One state's plan for every office.
                    meant = found[chosen_state]
                    out[name] = ("lines", [meant]) if isinstance(meant, InsuranceNode) else ("own", [meant])
                else:
                    out[name] = ("each", (found, plain))
                continue
            if got["chosen"] and got["chosen"] != KEEP:
                ref_ids = [got["chosen"]]
            elif got["chosen"] is None and got["outcome"] == "standard" and got.get("node"):
                ref_ids = [got["node"]["id"]]
        if ref_ids:
            nodes = []
            for ref in dict.fromkeys(ref_ids):
                node = db.query(InsuranceNode).filter(InsuranceNode.level == "line", InsuranceNode.id == ref).first()
                if node is None:
                    raise HTTPException(409, {"code": "plan_not_found", "message": PLAN_NOT_FOUND})
                if node not in nodes:
                    nodes.append(node)
            out[name] = ("lines", nodes)
            continue
        lines = [ln for ln in LINES if ln in (item.get("lines") or [])]
        # The plan is named by what the heading names ("Takes Sunshine Health?" is "Sunshine Health").
        plain = name if own_list else list_names.plain_heading(name)
        plan_names = [f"{plain} {LINES[ln]}" for ln in lines] or [plain]
        out[name] = ("own", plan_names)
    return out


def _meant(db: Session, meaning: Optional[dict], plain: str):
    """What a heading is in one state, for the load: a line of the list (InsuranceNode), or the name of the clinic's
    own plan (the state's insurer when its line is not said, else the heading as written)."""
    if meaning and meaning.get("node"):
        node = db.query(InsuranceNode).filter(InsuranceNode.level == "line", InsuranceNode.id == meaning["node"]).first()
        if node is not None:
            return node
    if meaning and meaning.get("insurer"):
        return meaning["insurer"]
    return plain


def _own_plan(db: Session, org: Organization, name: str, at: datetime, report: LoadReport) -> InsurancePlan:
    """The clinic's plan of this name (any case; a hidden one is shown again), or a new plan of its own with no
    link to the shipped insurance list, after the clinic's other plans."""
    plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org.id,
                                          func.lower(InsurancePlan.name) == name.casefold()).first()
    if plan is not None:
        plan.hidden = False
        return plan
    last = db.query(func.max(InsurancePlan.sort_order)).filter(InsurancePlan.org_id == org.id).scalar() or 0
    plan = InsurancePlan(org_id=org.id, name=name, sort_order=last + 1, insurance_node_id=None, added_at=at)
    db.add(plan)
    db.flush()
    report.plans_added += 1
    report.new_plans.append(name)
    return plan


def _plans_for(db: Session, org: Organization, chosen: dict, at: datetime, report: LoadReport) -> dict:
    """{insurer column name: [InsurancePlan]}: the clinic's own plans by the heading (one, or one per line the
    person said the column covers; found or added), a plan it chose, or a line of the insurance list added the way
    the catalog adds one."""
    from .sources.seed import _org_plan

    counter = SimpleNamespace(plans_added=0)
    out: dict = {}

    def line_plan(node):
        before = counter.plans_added
        plan = _org_plan(db, org, node, at, counter)
        if plan is None:
            raise HTTPException(409, {"code": "plan_name_taken", "message": PLAN_NAME_TAKEN})
        if counter.plans_added > before:
            report.new_plans.append(plan.name)
        return plan

    for name, (kind, row) in chosen.items():
        if kind == "own":
            out[name] = [_own_plan(db, org, plan_name, at, report) for plan_name in row]
            continue
        if kind == "each":
            by_state, _ = row
            out[name] = {st: [line_plan(m) if isinstance(m, InsuranceNode) else _own_plan(db, org, m, at, report)]
                         for st, m in by_state.items()}
            continue
        if kind == "plan":
            row.hidden = False
            out[name] = [row]
            continue
        out[name] = [line_plan(node) for node in row]
    report.plans_added += counter.plans_added
    return out


# ---------------------------------------------------------------------------
# The load.
# ---------------------------------------------------------------------------

_NOTHING = {"n/a", "na", "none", "nil", "null", "tbd", "unknown", "-", "--", "x", "?"}


def _said(text: str) -> str:
    """A cell as typed, or empty when it only says there is nothing ("n/a", "none", "-")."""
    return "" if (text or "").strip().casefold() in _NOTHING else text


def _wait(text: str, own_list: bool) -> str:
    """A wait time as typed. "None" is an answer here (no wait), and the clinic's own download is kept whole."""
    return text if own_list or text.strip().casefold() == "none" else _said(text)


_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
# "2026-02-03", "2/3/2026", "3-Feb", "3 Feb 2026", "Feb-03", "February 3, 2026".
_ONLY_A_DATE = re.compile(rf"\d{{4}}-\d\d?-\d\d?|\d\d?[/-]\d\d?[/-]\d{{2,4}}|\d\d?[ -]{_MONTH}(?:[ -]\d{{2,4}})?|"
                          rf"{_MONTH}[ -]\d{{1,4}}(?:,? \d{{4}})?", re.I)
# "4", "0", "2-3", "2 to 3", "6+": a wait whose heading names no unit (under "Wait (weeks)" the app sends "4 weeks").
_ONLY_A_NUMBER = re.compile(r"\d+(?:\.\d+)?(?:\s*(?:-|–|to)\s*\d+(?:\.\d+)?)?\+?", re.I)


def _typed_key(text: str) -> str:
    """A cell as typed, case and spacing aside ("<18" and "18+" stay two cells)."""
    return " ".join((text or "").casefold().split())


def _number(text: str) -> str:
    """A phone or fax as typed; a cell with no digit in it ("n/a", "none") is no number."""
    return text if any(c.isdigit() for c in text or "") else ""


_STATUS_CELLS = (("new_patients", "new_patients"), ("children", "pedi"), ("spanish", "spanish"))


def _binary_columns(parsed) -> set:
    """The yes or no columns that hold nothing but 0 and 1, where a lone 0 or 1 is an answer."""
    return {cell for cell, _ in _STATUS_CELLS if plain_answers.is_binary(r[cell] for r in parsed.rows)}


def _unclear(parsed) -> list[dict]:
    """The yes or no cells (insurer cells included) that were not a plain answer and are left unknown."""
    counter = Counter(parsed.unclear)
    binary = _binary_columns(parsed)
    for row in parsed.rows:
        for cell, kind in _STATUS_CELLS:
            if plain_answers.not_plain(row[cell], kind, cell in binary):
                counter[row[cell]] += 1
    return plain_answers.counted(counter)


def _leads(parsed) -> list[LoadLead]:
    out = []
    binary = _binary_columns(parsed)
    for row in parsed.rows:
        own = list_import.state_code(row["state"]) if row["state"] else ""
        out.append(LoadLead(
            row_no=row["row_no"], provider_name=row["name"], location=row["town"], phone=_number(row["phone"]),
            state=own, specialty=row["specialty"], subspecialty=row["subspecialty"], fax=_number(row["fax"]),
            children=row["children"], spanish=row["spanish"], street=_said(row["street"]),
            postal_code=_said(row["postal_code"]), website=_said(row["website"]), tags=row["tags"], county=" ".join(row["county"].split()),
            statuses={kind: status_of(row[cell], kind, cell in binary) for cell, kind in _STATUS_CELLS},
            insurers=dict(row["insurers"] or {}), typed_state=row["state"],
            doctors=doctors_in(row["doctor"], parsed.own_list), booking_delay=_wait(row["wait_time"], parsed.own_list),
            ages_seen=_said(row["ages_seen"])))
        lead = out[-1]
        lead.age_ranges = ages.read_cell(lead.ages_seen) if lead.ages_seen else None
        lead.wait_row = lead.ages_row = lead.row_no
        lead.ages_cells = [lead.ages_seen]
        if lead.statuses["pedi"] != Status.unknown:
            lead.children_rows = [(lead.row_no, lead.statuses["pedi"])]
        if not _fold(lead.provider_name) and lead.doctors:
            # A row with a doctor and no office name: the office is named after the doctor, as it would be when
            # added by hand.
            lead.provider_name = lead.doctors[0].shown[:list_import.MAX_PROVIDER_NAME]
    return out


class _Names:
    """The review's one list of typed values (towns, specialties, subspecialties, tags, insurance headings): each
    value's outcome from `list_names.suggest`, its office count, and the person's answer for it, which covers every
    row with that value. `answers` is {key: value or "keep"}; each entry carries its key as `ref`, which an answer
    sends back. A town settled only by its row's ZIP or county is a value of its own (keyed by the town it is).

    Each distinct value is answered once. A kind with more than `MAX_DISTINCT` different values (towns aside: a
    long list has many) has the rest kept as typed, unread, and the review says how many (`unread`).

    In the directory's own download (`own_list`) an insurance heading is a plan's name: the list's line of that very
    name, else the clinic's own plan, with nothing suggested or asked."""

    def __init__(self, towns: _Towns, answers: dict, insurance=None, insurance_state: str = "",
                 own_list: bool = False):
        self.own_list = own_list
        self.towns = towns
        self.answers = answers
        self.insurance = insurance
        self.insurance_state = insurance_state
        self.entries: dict = {}
        self.counted: dict = {}
        self.unread: dict = {}
        # Insurance headings are read once every row is placed, in the states of the rows that use them:
        # {written: Counter of states}, in the order first seen.
        self.insurance_rows: dict = {}

    def note_insurance(self, typed: str, state: str) -> None:
        """A row in `state` that answers the insurance column `typed`; read by `settle_insurance`."""
        written = " ".join(typed.split())
        self.insurance_rows.setdefault(written, Counter())[state or ""] += 1

    def _plan_named(self, got, written: str):
        """The answer for an insurance heading; in the directory's own download, only one that keeps its name."""
        if not self.own_list or (got.outcome == "standard" and got.standard == written):
            return got
        return list_names.NameAnswer("own")

    def settle_insurance(self) -> None:
        """Each insurance heading's entry, read in the states of the rows that use it
        (`list_names.insurance_in_states`), with the person's answer for it."""
        for written, states in self.insurance_rows.items():
            key = ("insurance", "", written.casefold())
            if key in self.entries:
                self.entries[key]["offices"] += sum(states.values())
                continue
            if self.counted.get("insurance", 0) >= MAX_DISTINCT:
                self.unread["insurance"] = self.unread.get("insurance", 0) + 1
                got = list_names.NameAnswer("own")
            else:
                got = self._plan_named(list_names.insurance_in_states(written, states, self.insurance,
                                                                      fallback=self.insurance_state), written)
                self.counted["insurance"] = self.counted.get("insurance", 0) + 1
            entry = self._entry(key, "insurance", written, "", got)
            entry["offices"] = sum(states.values())
            entry["states"] = sorted(s for s in states if s)
            if got.by_state is not None:
                entry["by_state"] = {s: ({"node": m["node"]["id"]} if m and "node" in m else m)
                                     for s, m in got.by_state.items()}
                entry["ask_state"] = len(got.by_state)
            answer = self.answers.get(key)
            if answer and answer in [o["value"] for o in entry["suggestions"]]:
                entry["chosen"] = answer
            elif answer == KEEP and entry["outcome"] != "own":
                entry["chosen"] = KEEP

    def _entry(self, key: tuple, kind: str, written: str, state: str, got) -> dict:
        entry = self.entries[key] = {"kind": kind, "typed": written, "state": state, "offices": 0,
                                     "outcome": got.outcome, "standard": got.standard,
                                     "suggestions": got.suggestions, "chosen": None, "ref": json.dumps(list(key))}
        if got.node is not None:
            entry["node"] = got.node
        if got.ask_lines:
            entry["ask_lines"] = True
        if got.subspecialty:
            entry["subspecialty"] = got.subspecialty
        if got.read_as and got.read_as != written:
            entry["read_as"] = got.read_as
        return entry

    def note(self, kind: str, typed: str, state: str = "", zip5: str = "", county: str = "") -> tuple[dict, Optional[str]]:
        """(the value's entry, the person's answer or None)."""
        written = _Towns.written(typed) if kind == "town" else " ".join(typed.split())
        key = (kind, state, _town_key(written) if kind == "town" else written.casefold())
        settled = None
        if kind == "town" and (zip5 or county):
            plain, full = self.towns.find(written, state), self.towns.find(written, state, zip5, county)
            if full.kind == "linked" and (plain.kind != "linked" or plain.geoid != full.geoid):
                settled = full
                key = key + (full.geoid,)
        entry = self.entries.get(key)
        if entry is None:
            if settled is not None:
                got = list_names.NameAnswer("standard", settled.label or settled.standard)
            elif kind != "town" and self.counted.get(kind, 0) >= MAX_DISTINCT:
                # Past the cap: kept as typed, and counted for the review's sentence.
                self.unread[kind] = self.unread.get(kind, 0) + 1
                got = list_names.NameAnswer("own")
            else:
                got = list_names.suggest(kind, written, state=state or self.insurance_state, towns=self.towns,
                                         insurance=self.insurance)
                self.counted[kind] = self.counted.get(kind, 0) + 1
            entry = self._entry(key, kind, written, state, got)
        entry["offices"] += 1
        answer = self.answers.get(key)
        if answer == KEEP and entry["outcome"] != "own":
            entry["chosen"] = KEEP
            return entry, KEEP
        if answer and answer in [o["value"] for o in entry["suggestions"]]:
            entry["chosen"] = answer
            return entry, answer
        return entry, None

    def heading(self, name: str) -> dict:
        """An insurance column's heading as the review read it: its entry, with the person's answer as `chosen`."""
        written = " ".join(name.split())
        key = ("insurance", "", written.casefold())
        entry = self.entries.get(key)
        if entry is None:
            got = self._plan_named(list_names.suggest("insurance", written, state=self.insurance_state,
                                                      insurance=self.insurance), written)
            entry = {"outcome": got.outcome, "node": got.node, "suggestions": got.suggestions, "chosen": None}
            answer = self.answers.get(key)
            if answer == KEEP or answer in [o["value"] for o in got.suggestions]:
                entry["chosen"] = answer
        return entry

    def shown(self) -> list:
        """The values the review lists: a standard name other than the one typed, every suggestion, every value
        kept as the clinic's own, every insurance heading; in kind order, then by office count."""
        order = {k: i for i, k in enumerate(list_names.KINDS)}
        # An insurance heading is always listed (one per column): the review asks its lines from it.
        out = [e for e in self.entries.values()
               if e["outcome"] != "standard" or e["standard"] != e["typed"] or e["chosen"] or e["kind"] == "insurance"
               or e.get("subspecialty")]
        return sorted(out, key=lambda e: (order[e["kind"]], -e["offices"], e["typed"].casefold()))


# A row that is not an office: a totals line, the column names repeated, or a name with nothing else to add it by.
TOTALS = "A totals row, not an office."
NAME_ONLY = "Only a name: nothing else (town, phone, specialty, street) to add the office by."
TAGS_TOO_LONG = (f"The tags and subspecialty together are longer than {MAX_SUBSPECIALTY} characters, the most an "
                 "office keeps. Shorten them.")
_TOTALS = re.compile(r"^\s*(?:grand\s+)?(?:totals?|sum|count|subtotals?)\b\s*:?\s*\d*\s*$", re.I)
_LETTER = re.compile(r"[A-Za-z]")


def _not_an_office(lead: LoadLead) -> Optional[str]:
    if _TOTALS.match(lead.provider_name or ""):
        return TOTALS
    usable = [lead.location, lead.street, lead.website, lead.tags, lead.subspecialty]
    if any(_fold(v) for v in usable) or _LETTER.search(lead.specialty or ""):
        return None
    if list_import_add._phone_key(lead.phone) or list_import_add._phone_key(lead.fax):
        return None
    if any(mark in ("Y", "N") for mark in (lead.insurers or {}).values()):
        return None
    return NAME_ONLY


def _place(lead: LoadLead, towns: _Towns, choice: str, names: _Names) -> Optional[str]:
    """Sets the lead's state, town and specialty names; returns the reason it needs a look, or None."""
    if not _fold(lead.provider_name):
        return NO_NAME
    not_office = _not_an_office(lead)
    if not_office:
        return not_office
    state = lead.state
    if lead.typed_state and not state:
        return UNKNOWN_STATE
    if not state:
        state = list_import_add._tail_state(lead.location) or choice
    if not state and _fold(lead.location):
        return NO_STATE
    lead.state = state
    for column, mark in (lead.insurers or {}).items():
        if mark in ("Y", "N"):
            names.note_insurance(column, state)
    extra: list[str] = []
    for kind in ("specialty", "subspecialty"):
        typed = (getattr(lead, kind) or "").strip()
        if not typed:
            continue
        entry, answer = names.note(kind, typed)
        if answer and answer != KEEP:
            setattr(lead, kind, answer)
        elif entry["outcome"] == "standard" and answer != KEEP and (kind == "subspecialty" or entry.get("subspecialty")):
            setattr(lead, kind, entry["standard"])
            if entry.get("subspecialty"):
                # A specialty cell naming one part of a specialty ("Peds dentist"): the specialty, with the part
                # kept as a tag.
                extra.append(entry["subspecialty"])
    if lead.tags or extra:
        # Each tag read on its own, then kept with the subspecialty cell in one text, as the office editor keeps
        # an office's tags ("Sleep Medicine, Sleep Study"), each name once.
        kept = split_tags(lead.subspecialty) if lead.subspecialty else []
        kept.extend(extra)
        for typed in split_tags(lead.tags or ""):
            entry, answer = names.note("tag", typed)
            if answer and answer != KEEP:
                kept.append(answer)
            elif entry["outcome"] == "standard" and answer != KEEP:
                kept.append(entry["standard"])
            else:
                kept.append(entry["typed"])
        lead.subspecialty = ", ".join(split_tags(", ".join(kept)))
    if len(lead.subspecialty or "") > MAX_SUBSPECIALTY:
        return TAGS_TOO_LONG
    if not _fold(lead.location):
        lead.no_town = True
        lead.location = ""
        return None
    zip5 = (lead.postal_code or "").strip()[:5]
    found = towns.find(lead.location, state, zip5, lead.county)
    entry, answer = names.note("town", lead.location, state, zip5, lead.county)
    if answer == KEEP:
        lead.written = found.written
        return None
    if answer:
        lead.geoid = answer
        return None
    if found.kind in ("choose", "none"):
        lead.written = found.written
        return None
    lead.town_id = found.town_id
    lead.geoid = found.geoid
    lead.place_id = found.place_id
    lead.location_text = found.card or None
    return None


def _clinic_state(db: Session, org_id: str, leads: list, choice: str) -> str:
    """The state an insurance heading is read in: the state most rows give, else the one the person chose for rows
    without one, else the state most of the clinic's towns are in."""
    counted = Counter(lead.state for lead in leads if lead.state)
    if counted:
        return counted.most_common(1)[0][0]
    if choice:
        return choice
    towns = Counter((s or "").upper() for (s,) in db.query(Town.state).filter(Town.org_id == org_id) if s)
    return towns.most_common(1)[0][0] if towns else ""


def _lock(db: Session, org_id: str) -> None:
    """The clinic's list lock. On SQLite (one's own machine) the lock is the database's one writer: taken here with
    a write that changes nothing, so a second load waits until the first has committed and then reads what it
    added."""
    snapshots.lock_clinic_list(db, org_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE organizations SET kind = kind WHERE id = :org_id"), {"org_id": org_id})


# ---------------------------------------------------------------------------
# One office or two: the same name, town and specialty, with no phone, fax or street that differs.
# ---------------------------------------------------------------------------

_STREET_SHORT = {"street": "st", "avenue": "ave", "av": "ave", "road": "rd", "drive": "dr", "boulevard": "blvd",
                 "lane": "ln", "court": "ct", "place": "pl", "suite": "ste", "building": "bldg", "floor": "fl",
                 "parkway": "pkwy", "highway": "hwy", "north": "n", "south": "s", "east": "e", "west": "w",
                 "unit": "ste", "number": "", "no": ""}


def _street_key(text: str) -> str:
    return " ".join(w for w in (_STREET_SHORT.get(w, w) for w in _WORDS.findall((text or "").casefold())) if w)


def _number_key(text: str) -> str:
    """A phone or fax as its ten digits (a leading 1 and an extension set aside)."""
    digits = re.sub(r"\D", "", text or "")
    if len(digits) >= 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits[:10]


def _specialty_key(text: str) -> str:
    return _fold(list_import_add._canonical_specialty((text or "").strip()))


@dataclass
class _Seen:
    """An office as the repeat rule compares it."""
    row: Optional[int]
    geoid: Optional[str]
    state: str
    specialty: str
    phone: str
    fax: str
    street: str

    def same(self, other: _Seen) -> bool:
        def differ(a, b):
            return bool(a) and bool(b) and a != b

        return (self.specialty == other.specialty
                and not differ(self.geoid, other.geoid) and not differ(self.state, other.state)
                and not differ(self.phone, other.phone) and not differ(self.fax, other.fax)
                and not differ(self.street, other.street))


def _seen_lead(lead: LoadLead, geoid: Optional[str]) -> _Seen:
    return _Seen(lead.row_no, geoid, lead.state or "", _specialty_key(lead.specialty), _number_key(lead.phone),
                 _number_key(lead.fax), _street_key(lead.street))


def _directory_offices(db: Session, org_id: str) -> dict:
    """{(name key, town key): [_Seen]} for the clinic's open offices."""
    rows = (db.query(Office.provider_name, Office.location, Office.specialty, Office.phone, Office.fax,
                     Office.address_line, Town.name, Town.state, Town.geoid)
            .outerjoin(Town, Town.id == Office.town_id)
            .filter(Office.org_id == org_id, Office.is_closed.is_(False)).all())
    out: dict = {}
    for name, location, specialty, phone, fax, street, town, state, geoid in rows:
        key = (list_import_add._name_key(name), list_import_add._town_key(town or location))
        out.setdefault(key, []).append(_Seen(None, geoid, (state or "").upper(), _specialty_key(specialty),
                                             _number_key(phone), _number_key(fax), _street_key(street)))
    return out


# ---------------------------------------------------------------------------
# Insurance columns that answer one plan.
# ---------------------------------------------------------------------------

def _plan_keys(chosen: dict) -> dict:
    """{insurer column: [plan key]}: the plan each column's answers go to, before any plan is added, keyed so two
    columns that answer one plan share a key (a line of the list, a plan of the clinic, an own plan's name). A
    column answered "each office's own state" has {state: [plan key]} (`_keys_for` reads either)."""
    out: dict = {}
    for name, (kind, row) in chosen.items():
        if kind == "each":
            by_state, _ = row
            out[name] = {st: [("line", m.id) if isinstance(m, InsuranceNode) else ("name", m.casefold())]
                         for st, m in by_state.items()}
        elif kind == "plan":
            out[name] = [("name", row.name.casefold())]
        elif kind == "lines":
            out[name] = [("line", node.id) for node in row]
        else:
            out[name] = [("name", plan_name.casefold()) for plan_name in row]
    return out


def _keys_for(keys: dict, column: str, state: str) -> list:
    """The plan keys a row in `state` answers through `column`."""
    got = keys.get(column, ())
    return list(got.get(state, ())) if isinstance(got, dict) else list(got)


def _every_key(column_keys) -> list:
    """All the plan keys of one column, for every state."""
    if isinstance(column_keys, dict):
        return list(dict.fromkeys(k for ks in column_keys.values() for k in ks))
    return list(column_keys)


def _combined_answers(lead: LoadLead, keys: dict) -> tuple[dict, list]:
    """({plan key: "Y" | "N"}, [plan keys the columns disagree on]) for one row: two columns that answer one plan
    give one answer where they agree; where they disagree it is left unknown."""
    marks: dict = {}
    for column, mark in (lead.insurers or {}).items():
        if mark not in ("Y", "N"):
            continue
        for key in _keys_for(keys, column, lead.state):
            marks.setdefault(key, set()).add(mark)
    agreed = {k: next(iter(v)) for k, v in marks.items() if len(v) == 1}
    return agreed, [k for k, v in marks.items() if len(v) > 1]


def _plan_label(key, chosen: dict) -> str:
    for kind, row in chosen.values():
        if kind == "each":
            for m in row[0].values():
                if isinstance(m, InsuranceNode) and key == ("line", m.id):
                    return m.name
                if isinstance(m, str) and key == ("name", m.casefold()):
                    return m
        if kind == "lines" and key[0] == "line":
            for node in row:
                if node.id == key[1]:
                    return node.name
        if kind == "plan" and key == ("name", row.name.casefold()):
            return row.name
        if kind == "own":
            for plan_name in row:
                if key == ("name", plan_name.casefold()):
                    return plan_name
    return str(key[1])


def _plans_to_add(db: Session, org: Organization, chosen: dict) -> list[str]:
    """The names of the plans the load would add, read only (what `_plans_for` adds)."""
    names = {n.casefold() for (n,) in db.query(InsurancePlan.name).filter(InsurancePlan.org_id == org.id)}
    linked = {i for (i,) in db.query(InsurancePlan.insurance_node_id).filter(
        InsurancePlan.org_id == org.id, InsurancePlan.insurance_node_id.isnot(None))}
    taken = {n for (n,) in db.query(InsurancePlan.name).filter(InsurancePlan.org_id == org.id,
                                                              InsurancePlan.insurance_node_id.isnot(None))}
    out: list[str] = []
    for kind, row in chosen.values():
        if kind == "each":
            meant = list(dict.fromkeys(row[0].values()))
            for own_name in (m for m in meant if isinstance(m, str)):
                if own_name.casefold() not in names:
                    names.add(own_name.casefold())
                    out.append(own_name)
            kind, row = "lines", [m for m in meant if isinstance(m, InsuranceNode)]
        if kind == "own":
            for plan_name in row:
                if plan_name.casefold() not in names:
                    names.add(plan_name.casefold())
                    out.append(plan_name)
        elif kind == "lines":
            for node in row:
                if node.id in linked:
                    continue
                if node.name in taken:
                    raise HTTPException(409, {"code": "plan_name_taken", "message": PLAN_NAME_TAKEN})
                linked.add(node.id)
                if node.name.casefold() not in names:
                    names.add(node.name.casefold())
                    out.append(node.name)
    return out


# ---------------------------------------------------------------------------
# The load.
# ---------------------------------------------------------------------------

def _plan(db: Session, org: Organization, parsed, choice: str, plans: Optional[list], answers: Optional[list],
          report: LoadReport) -> tuple[list, dict]:
    """Everything the load decides, read only: each row placed, the repeats and the offices already there, the
    plans. Returns (the leads to add, the chosen plans) and fills `report` with what the load would do."""
    picks = {}
    for item in answers or []:
        kind, typed, choice_ = item.get("kind"), item.get("typed", ""), item.get("choice")
        if kind not in list_names.KINDS or not choice_:
            continue
        if item.get("ref"):
            # The review's own key for the value, sent back as it came.
            try:
                picks[tuple(json.loads(item["ref"]))] = choice_
            except (ValueError, TypeError):
                pass
            continue
        if kind == "town":
            st = list_import.state_code(item.get("state", ""))
            if st:
                picks[(kind, st, _town_key(_Towns.written(typed)))] = choice_
        else:
            picks[(kind, "", " ".join(typed.split()).casefold())] = choice_
    towns = _Towns(db, org.id, parsed.own_list)
    report.towns_loaded = towns.loaded
    leads = _leads(parsed)
    report.unclear = _unclear(parsed)
    report.unread_columns = list(parsed.unread_columns)
    index = standard_names.insurance_index(db) if parsed.insurer_names else None
    names = _Names(towns, picks, index, _clinic_state(db, org.id, leads, choice), parsed.own_list)
    found: list[LoadLead] = []
    for lead in leads:
        reason = _place(lead, towns, choice, names)
        if reason:
            report.look.append({"row": lead.row_no, "reason": reason})
        else:
            found.append(lead)
            if not lead.typed_state and not list_import_add._tail_state(lead.location) and choice and lead.state == choice:
                report.state_chosen.append(lead.row_no)
    names.settle_insurance()
    report.names = names.shown()
    report.unread = [{"kind": k, "count": n} for k, n in sorted(names.unread.items())]
    chosen = _check_plans(db, org.id, parsed.insurer_names, plans or [], names.heading, parsed.own_list)
    # The match and the add read the town by name: the town row's own name (an other name's town included).
    # A town of the geography is shown by its display name, an other name by its card.
    geo_names = {g: (n, d) for g, n, d in db.query(GeoTown.geoid, GeoTown.name, GeoTown.display).filter(
        GeoTown.geoid.in_(sorted({p.geoid for p in found if p.geoid}) or [""]))}
    own_rows = {t: (n, g) for t, n, g in db.query(Town.id, Town.name, Town.geoid).filter(
        Town.org_id == org.id, Town.id.in_(sorted({p.town_id for p in found if p.town_id}) or [-1]))}
    directory = _directory_offices(db, org.id)
    keys = _plan_keys(chosen)
    kept: dict = {}
    adding: list[LoadLead] = []
    lead_of_row: dict = {}
    for lead in found:
        geoid = lead.geoid
        if lead.no_town:
            pass
        elif lead.written is not None:
            lead.location = lead.written
        elif lead.town_id is not None:
            name, geoid = own_rows.get(lead.town_id, (lead.location, None))
            lead.location = name or lead.location
        else:
            name, display = geo_names[lead.geoid]
            lead.location = name
            lead.location_text = lead.location_text or display
        # One office, or two: the same name, town and specialty with no phone, fax or street that differs is the
        # same office; anything else is an office of its own (two departments of one group at one address).
        key = (list_import_add._name_key(lead.provider_name), list_import_add._town_key(lead.location))
        seen = _seen_lead(lead, geoid)
        if any(seen.same(other) for other in directory.get(key, ())):
            report.already.append({"row": lead.row_no, "name": lead.provider_name, "reason": ALREADY_HERE})
            continue
        if lead.ages_seen and lead.age_ranges is None:
            _note(report, lead, "ages seen", lead.ages_seen, AGES_UNREAD)
        twin = next((other for other in kept.get(key, ()) if seen.same(other)), None)
        if twin is not None:
            first = lead_of_row[twin.row]
            new = _join(first, lead, keys, chosen, report)
            reason = (DOCTOR_JOINS.format(row=twin.row, doctor=", ".join(d.full_name for d in new)) if new
                      else SAME_AS_ROW.format(row=twin.row))
            report.joined += 1 if new else 0
            report.already.append({"row": lead.row_no, "name": lead.provider_name, "reason": reason})
            continue
        kept.setdefault(key, []).append(seen)
        lead_of_row[lead.row_no] = lead
        adding.append(lead)
    report.already.sort(key=lambda r: r["row"])
    columns_of: dict = {}
    for column, column_keys in keys.items():
        for k in _every_key(column_keys):
            columns_of.setdefault(k, []).append(column)
    report.combined = [{"plan": _plan_label(k, chosen), "columns": cols}
                       for k, cols in columns_of.items() if len(cols) > 1]
    made: set = set()
    people: set = set()
    readings: dict = {}
    held_geoids = {g for (g,) in db.query(Town.geoid).filter(Town.org_id == org.id, Town.geoid.isnot(None))}
    held_own = {((s or "").upper(), (n or "").casefold()) for n, s in db.query(Town.name, Town.state).filter(
        Town.org_id == org.id, Town.geoid.is_(None))}
    for lead in adding:
        report.to_add.append({"row": lead.row_no, "name": lead.provider_name,
                              "town": lead.location_text or lead.location, "state": lead.state})
        if lead.no_town:
            report.no_town.append(lead.row_no)
        elif lead.written is not None:
            mark = ("own", lead.state, _town_key(lead.written))
            if mark not in made and (lead.state, lead.written.casefold()) not in held_own:
                report.towns_added += 1
            made.add(mark)
        elif lead.town_id is None and lead.geoid and lead.geoid not in held_geoids and ("geo", lead.geoid) not in made:
            report.towns_added += 1
            made.add(("geo", lead.geoid))
        if lead.postal_code and not list_import_add._kept_zip(lead.postal_code):
            _note(report, lead, "ZIP code", lead.postal_code)
        if lead.website and not list_import_add._kept_website(lead.website):
            _note(report, lead, "website", lead.website)
        for only, reason in ((_ONLY_A_DATE, WAIT_IS_A_DATE), (_ONLY_A_NUMBER, WAIT_HAS_NO_UNIT)):
            if only.fullmatch(lead.booking_delay.strip()):
                _note(report, lead, "wait time", lead.booking_delay, reason, lead.wait_row)
        _settle_ages(lead, parsed.own_list, report)
        for cell in lead.ages_cells if lead.age_ranges else ():
            read = readings.setdefault(_typed_key(cell), {
                "typed": cell, "read_as": ages.format_ranges(ages.read_cell(cell) or []), "offices": 0})
            read["offices"] += 1
        agreed, disagreed = _combined_answers(lead, keys)
        report.insurance_answers += len(agreed)
        people.update(d.key for d in lead.doctors)
        for k in disagreed:
            report.disagree.append({"row": lead.row_no, "plan": _plan_label(k, chosen)})
        typed = (lead.specialty or "").strip()
        if typed and not vocabulary.lookup("specialty", typed) and typed not in report.unknown_specialties:
            report.unknown_specialties.append(typed)
    report.new_plans = _plans_to_add(db, org, chosen) if adding else []
    report.plans_added = len(report.new_plans)
    report.disagree.sort(key=lambda d: d["row"])
    report.blanked.sort(key=lambda b: b["row"])
    report.ages_read = sorted(readings.values(), key=lambda r: (-r["offices"], r["typed"]))
    report.doctors = len(people)
    held = _clinic_doctors(db, org.id)
    report.doctors_added = len(people - set(held))
    return adding, chosen


def _note(report: LoadReport, lead: LoadLead, cell: str, typed: str, reason: str = "", row: int = 0) -> None:
    """Names a cell of an added office in the review: its row, the office, what was typed and why."""
    report.blanked.append({"row": row or lead.row_no, "name": lead.provider_name, "field": cell, "typed": typed,
                           "reason": reason})


def _same_ages(one: list, other: list) -> bool:
    """Whether two readings are the same ages, however they are cut ("5 to 12; 13 to 17" is "5 to 17")."""
    def joined(ranges: list) -> list:
        return ages.join_ranges([{"min_age_months": m, "under_age_months": u} for m, u in ranges])
    return joined(one) == joined(other)


def _settle_ages(lead: LoadLead, own_list: bool, report: LoadReport) -> None:
    """The office's ages once every row of it is read: left blank where two rows gave different ones, and where a row
    said no to children beside ages that include them, or yes beside ages that start at 18 or later. The children
    answer is kept. In the directory's own download both are what the directory holds: both are kept, and named."""
    if lead.ages_differ:
        lead.age_ranges = None
    if not lead.age_ranges:
        return
    children = min(low for low, _ in lead.age_ranges) < 18 * 12
    against = Status.declined if children else Status.accepted
    row = next((n for n, said in sorted(lead.children_rows, key=lambda r: r[0] != lead.ages_row) if said == against), None)
    if row is None:
        return
    if own_list:
        _note(report, lead, "ages seen", lead.ages_seen, NO_CHILDREN_KEPT if children else SEES_CHILDREN_KEPT,
              lead.ages_row)
        return
    here, elsewhere = (NO_CHILDREN, NO_CHILDREN_ROW) if children else (SEES_CHILDREN, SEES_CHILDREN_ROW)
    _note(report, lead, "ages seen", lead.ages_seen, here if row == lead.ages_row else elsewhere.format(row=row),
          lead.ages_row)
    lead.age_ranges = None


def _join(first: LoadLead, other: LoadLead, keys: dict, chosen: dict, report: LoadReport) -> list:
    """A repeat row joins the office of the row it repeats: its doctors, tags and insurance answers are added to
    it, and its wait and ages where the rows above have none. Where the two rows differ on a plan the answer is left
    unknown, and the review says so; a different wait or different ages are named too. Returns the doctors it added."""
    if other.booking_delay and not first.booking_delay:
        first.booking_delay, first.wait_row = other.booking_delay, other.row_no
    elif other.booking_delay and _typed_key(other.booking_delay) != _typed_key(first.booking_delay):
        _note(report, other, "wait time", other.booking_delay,
              WAITS_DIFFER.format(row=first.wait_row, wait=first.booking_delay))
    if other.age_ranges and not first.age_ranges:
        first.age_ranges, first.ages_seen, first.ages_row = other.age_ranges, other.ages_seen, other.row_no
        first.ages_cells = other.ages_cells
    elif other.age_ranges and _same_ages(first.age_ranges, other.age_ranges):
        first.ages_cells = first.ages_cells + other.ages_cells
    elif other.age_ranges:
        first.ages_differ = True
        _note(report, other, "ages seen", other.ages_seen, AGES_DIFFER.format(row=first.ages_row, ages=first.ages_seen))
    first.children_rows = first.children_rows + other.children_rows
    had = {d.key for d in first.doctors}
    new = [d for d in other.doctors if d.key not in had]
    first.doctors = first.doctors + new
    if other.subspecialty:
        # The stored tags text of each row is already built (its tags read and named); the other row's names are
        # added to the office's, each once, while the text stays inside the editor's cap.
        kept = split_tags(first.subspecialty or "")
        folded = {_fold(t) for t in kept}
        for tag in split_tags(other.subspecialty):
            if _fold(tag) not in folded and len(", ".join(kept + [tag])) <= MAX_SUBSPECIALTY:
                folded.add(_fold(tag))
                kept.append(tag)
        first.subspecialty = ", ".join(kept)
    for column, mark in (other.insurers or {}).items():
        had_mark = (first.insurers or {}).get(column, "")
        if mark not in ("Y", "N"):
            continue
        if had_mark in ("", "U") and column not in first.insurers:
            first.insurers[column] = mark
        elif had_mark in ("Y", "N") and had_mark != mark:
            first.insurers[column] = "U"
            for k in _keys_for(keys, column, other.state):
                report.disagree.append({"row": other.row_no, "plan": _plan_label(k, chosen)})
    return new


def _clinic_doctors(db: Session, org_id: str) -> dict:
    """{folded full name: provider} for the clinic's own doctors."""
    out: dict = {}
    for provider in db.query(Provider).filter(Provider.org_id == org_id).order_by(Provider.id):
        out.setdefault(_fold(provider.full_name), provider)
    return out


def _add_doctors(db: Session, org_id: str, pairs, at: datetime) -> int:
    """Each office's doctors, stored as the directory stores people: a provider of the clinic (one per person, a
    doctor already there by that name used again) linked to the office. Returns how many providers were added."""
    held = _clinic_doctors(db, org_id)
    added = 0
    for office, lead in pairs:
        linked: set = set()
        for doctor in lead.doctors:
            provider = held.get(doctor.key)
            if provider is None:
                provider = Provider(org_id=org_id, full_name=doctor.full_name, first_name=doctor.first_name,
                                    last_name=doctor.last_name, credentials=doctor.credentials,
                                    specialty_id=office.specialty_id)
                db.add(provider)
                db.flush()
                held[doctor.key] = provider
                added += 1
            if provider.id not in linked:
                linked.add(provider.id)
                db.add(OfficeProvider(org_id=org_id, office_id=office.id, provider_id=provider.id,
                                      retrieved_at=at))
    return added


def load(db: Session, user: User, columns: list, rows: list, *, state: str = "", plans: Optional[list] = None,
         answers: Optional[list] = None, own_list: bool = False, apply: bool,
         at: Optional[datetime] = None) -> LoadReport:
    """The preview (`apply=False`: read only, no lock, nothing written) or the load (`apply=True`: under the
    clinic's list lock, every step read again, then written and committed). `own_list`: the rows are the directory's
    own download (app/list_export.py), whose cells are read by its own rules; no other list is."""
    at = at or datetime.now(timezone.utc)
    org = db.get(Organization, user.org_id)
    if org is None or org.kind != "tenant":
        raise HTTPException(409, NOT_A_CLINIC)
    try:
        parsed = list_import.parse_list(columns, rows, own_list)
    except ListRefused as exc:
        raise HTTPException(422, exc.detail()) from None
    choice = list_import.state_code(state) if state else ""
    if state and not choice:
        raise HTTPException(422, {"code": "state_unknown", "message": UNKNOWN_STATE})
    report = LoadReport(rows=len(parsed.rows), fingerprint=parsed.fingerprint)
    try:
        if not apply:
            # The review reads and writes nothing, so it holds no lock: another clinic's saves (and, on SQLite,
            # every write of the database) never wait for it. The load reads everything again under the lock.
            _plan(db, org, parsed, choice, plans, answers, report)
            db.rollback()
            return report
        _lock(db, org.id)
        adding, chosen = _plan(db, org, parsed, choice, plans, answers, report)
        if adding:
            report.towns_added = report.plans_added = 0
            report.new_plans = []
            snap = snapshots.create_snapshot(db, org.id, snapshots.LIST_LOAD_ACTION,
                                             SNAPSHOT_DESCRIPTION.format(n=len(adding)), user.id)
            report.snapshot_id = snap.id
            made: dict = {}
            for lead in adding:
                if lead.written is not None:
                    # The clinic's own town, as written; one row per spelling clearly the same.
                    key = (lead.state, _town_key(lead.written))
                    if key not in made:
                        town = db.query(Town).filter(Town.org_id == org.id, Town.state == lead.state,
                                                     Town.geoid.is_(None),
                                                     func.lower(Town.name) == lead.written.casefold()).first()
                        if town is None:
                            # The county the row gave, kept (a town of the clinic's own has no Census county).
                            town = Town(org_id=org.id, name=lead.written, state=lead.state,
                                        county=lead.county, geoid=None)
                            db.add(town)
                            db.flush()
                            report.towns_added += 1
                        made[key] = town.id
                    lead.town_id = made[key]
                    continue
                if lead.town_id is None and lead.geoid:
                    before = db.query(Town.id).filter(Town.org_id == org.id, Town.geoid == lead.geoid).first()
                    town = find_or_make_town(db, org.id, lead.geoid)
                    if before is None:
                        report.towns_added += 1
                    lead.town_id = town.id
            plan_of = _plans_for(db, org, chosen, at, report)
            from .sources import configured_source

            source = configured_source()
            added = list_import_add.add_offices(db, org, adding, sorted({lead.state for lead in adding}), at=at,
                                                find=source.find_office, load_id=snap.id, repeats_checked=True)
            if added.count != len(adding):
                # Every row was placed above, so the add takes each one; anything else is a fault, never a half load.
                raise RuntimeError("the spreadsheet's add did not take every placed row")
            report.added = added.count
            keys = _plan_keys(chosen)
            plan_by_key: dict = {}
            for column, column_keys in keys.items():
                plans_of = plan_of.get(column, [])
                if isinstance(column_keys, dict):
                    for st, ks in column_keys.items():
                        for k, plan in zip(ks, plans_of.get(st, [])):
                            plan_by_key[k] = plan
                    continue
                for k, plan in zip(column_keys, plans_of):
                    plan_by_key[k] = plan
            for office, lead in zip(added.added, added.added_leads):
                db.add_all(AgeRange(org_id=org.id, office_id=office.id, min_age_months=low, under_age_months=under)
                           for low, under in lead.age_ranges or ())
                agreed, _ = _combined_answers(lead, keys)
                # Two keys can still land on one plan (a plan the person chose that is linked to a line another
                # column names): one answer per plan, and only where they agree.
                by_plan: dict = {}
                for k, mark in agreed.items():
                    plan = plan_by_key.get(k)
                    if plan is not None:
                        by_plan.setdefault(plan.id, set()).add(mark)
                for plan_id, marks in by_plan.items():
                    if len(marks) == 1:
                        db.add(OfficeInsuranceStatus(office_id=office.id, plan_id=plan_id,
                                                     status=Status.accepted if "Y" in marks else Status.declined))
            db.flush()
            report.doctors_added = _add_doctors(db, org.id, zip(added.added, added.added_leads), at)
            db.flush()
            audit.record(db, user, LOAD_EVENT, **report.counts(), snapshot_id=snap.id)
            from .sources import CheckRequest

            source.request_check(org.slug, [
                CheckRequest(office_id=office.id, name=office.provider_name, town=office.location or "",
                             state=st, ref=office.source_ref or "")
                for office, st in zip(added.added, added.added_states)])
        db.commit()
        report.applied = True
    except Exception:
        db.rollback()
        raise
    return report


def directory_state(db: Session, user: User) -> dict:
    """What the screen needs before a file is chosen: how many open offices the clinic has, whether it can take a
    spreadsheet, whether the town list is loaded, the states of its towns (the likely answer when a list has no
    state column), and the standard tag names (services, procedures, conditions, tests, subspecialties), so a yes/no
    column headed by one is read as that tag rather than as an insurance plan. `insurers` are the insurer names the
    insurance list knows (and the other names people write for them), folded: a column whose cells mostly name them
    is read as a list of insurance plans, whatever it is called. `specialties` are the specialty names and their
    other spellings ("Cardiologist", "Ortho"), so a column whose cells name specialties is read as the specialty
    whatever it is called. `columns` are the column names this server takes, so a newer web app never sends one it
    would refuse."""
    org = db.get(Organization, user.org_id)
    index = standard_names.insurance_index(db)
    insurers = sorted(set(index.names) | {"medicaid", "medicare"}) if index is not None else []
    offices = db.query(Office.id).filter(Office.org_id == user.org_id, Office.is_closed.is_(False)).count()
    states = sorted({(s or "").upper() for (s,) in db.query(Town.state).filter(Town.org_id == user.org_id)
                     if (s or "").upper() in STATE_NAMES})
    return {"offices": offices, "can_load": org is not None and org.kind == "tenant",
            "towns_loaded": db.query(GeoTown.geoid).first() is not None, "states": states,
            "tags": _standard_tags(), "insurers": insurers, "specialties": _specialty_words(),
            "columns": list(list_import.COLUMNS)}


def _standard_tags() -> list[str]:
    names = {e.canonical for e in vocabulary.load().entries
             if e.kind in vocabulary.TOKEN_KINDS and not e.reserved and e.rule not in ("joint", "search_only")}
    return sorted(names, key=str.casefold)


def _specialty_words() -> list[str]:
    """The specialty names and every other spelling the vocabulary knows for one, as written."""
    names: set = set()
    for e in vocabulary.load().entries:
        if e.kind != "specialty" or e.reserved or e.rule == "search_only":
            continue
        names.add(e.canonical)
        names.update(e.replaces)
        if e.abbreviation:
            names.add(e.abbreviation)
    return sorted(names, key=str.casefold)
