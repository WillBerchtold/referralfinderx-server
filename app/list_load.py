"""A Master loads the clinic's own spreadsheet of offices into its own directory: the preview and the load.

The web app reads the file on the person's computer and sends only the columns they chose, under the list's own
column names (app/list_import.py: `name`, `town`, `state`, ..., `insurer:<name>`). The file itself never arrives.
`load(db, user, body, apply=...)` then does, in one transaction:

1. the list's own checks (`list_import.parse_list`: the column allow-list, the notes refusal, the caps, the
   patient-information screens; a refusal names a row or column number, never a value);
2. the clinic's list lock (`snapshots.lock_clinic_list`), so a load never interleaves an Undo, another load or a
   catalog change;
3. each row placed: its state (its own cell, a ", ST" ending on its town, or the one state the person chose for
   rows without one), then its town and specialty names. The spreadsheet's own values define the clinic's lists.
   Each typed value (a town, a specialty, a subspecialty, a tag, an insurance heading) gets one outcome from
   `list_names.suggest`, covering every row with that value: a known spelling becomes the standard name (a town
   of the clinic, or the one Census town the loaded geography gives it, shown by its standard name); a close
   spelling, or a town name several Census towns share, is offered and applied only if the person accepts it;
   anything else is kept as typed (a town as the clinic's own town of that state). The person's answers come
   back in `answers` ("keep" keeps a standard spelling as typed). A `tags` cell holds several tags, separated by
   ; or ,; each is read on its own, and they are kept with the subspecialty cell in the office's one tags text, as
   the office editor keeps them. A `county` cell settles a town name two Census towns of the state share, and is
   kept on a town that is the clinic's own. Spellings are merged only when clearly the same
   (case, spacing, punctuation, a trailing ", ST", "Town of", "Saint"/"St"). A row with no town is added without
   one, as an office added by hand may be. Only a row with no name, or whose state cannot be read, "needs a
   look";
4. the rows matched against the clinic's own open offices (`list_import_add.match`); an office already there is
   never changed, only counted. Two rows for one name and town make one office;
5. when anything is to be added: a snapshot first (action `clinic_list`, so the Undo in Undo history removes what
   this load added, app/snapshots.py), a town row for each town the clinic does not have yet, the offices
   (`list_import_add.add_offices`, history type `clinic_list`), and each office's answer for every insurance
   column, against plans of the clinic: by default the clinic's own plan named by the column heading (found by
   name, or added with no link to the shipped insurance list; one per line when the person said which of
   Commercial, Medicaid, Medicare and Duals a column headed by an insurer alone covers), or a plan they chose;
6. one audit row, `directory.list_loaded`, with counts only.

The preview runs every step and rolls back, so its counts are the ones the load gives. A load of the same file
twice adds nothing the second time: every office is then already there.

New patients, children and Spanish are kept as the list says them: yes is accepted, no is declined, anything
else (blank, "call", "?") is unknown.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from . import audit, list_import, list_import_add, list_names, snapshots, vocabulary
from .geo_write import find_or_make_town
from .list_import import STATE_NAMES, ListLead, ListRefused
from .models import (GeoCounty, GeoPlace, GeoTown, InsuranceNode, InsurancePlan, Office, OfficeInsuranceStatus, Organization,
                     Status, Town, User)

LOAD_EVENT = "directory.list_loaded"
SNAPSHOT_DESCRIPTION = "Before adding {n} offices from a spreadsheet"

# The reasons a row needs a look (its office is not added), and the reasons an office is already there.
NO_NAME = "No office name."
NO_STATE = "No state. Add a state column, or choose the state for rows without one."
UNKNOWN_STATE = "The state is not one we know. Use a two-letter state such as RI."
NO_TOWN = "No town."
SAME_AS_ROW = "Same office as row {row} of this spreadsheet."
ALREADY_HERE = "Already in your directory (same name and town, or same phone). It was not changed."

PLAN_TWICE = "Two insurance columns are matched to the same plan. Match each to its own plan, or leave one out."
PLAN_NOT_FOUND = "One of the chosen plans is no longer there. Reload the page and choose again."
PLAN_NAME_TAKEN = "Another insurance plan in this clinic already has that name."
NOT_A_CLINIC = "Only a clinic's own directory can take a spreadsheet."

_YES = {"yes", "y", "true", "1", "x", "accepting", "accepts", "open", "taking", "taking new patients"}
_NO = {"no", "n", "false", "0", "not accepting", "closed", "not taking", "none"}
_WORDS = re.compile(r"[a-z0-9]+")
_BRACKET = re.compile(r"\s*\(([^()]*)\)\s*$")
_TOWN_PREFIX = re.compile(r"^(?:town|city|village|borough|township) of\s+", re.I)


def status_of(value: str) -> Status:
    """A new patients, children or Spanish cell as the list says it; blank or unclear is unknown."""
    text = " ".join(_WORDS.findall((value or "").casefold()))
    if text in _YES:
        return Status.accepted
    if text in _NO:
        return Status.declined
    return Status.unknown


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


KEEP = "keep"
# Insurance is insurer x line: a column headed by an insurer alone can be said to cover any of these.
LINES = {"commercial": "Commercial", "medicaid": "Medicaid", "medicare": "Medicare", "duals": "Duals"}


@dataclass
class LoadReport:
    rows: int = 0
    to_add: list = field(default_factory=list)      # [{row, name, town, state}]
    already: list = field(default_factory=list)     # [{row, name, reason}]
    look: list = field(default_factory=list)        # [{row, reason}]
    blanked: list = field(default_factory=list)     # [{row, field}]: added, that cell left blank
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
    unknown_specialties: list = field(default_factory=list)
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
                "unknown_specialties": self.unknown_specialties, "towns_loaded": self.towns_loaded,
                "names": self.names, "new_plans": self.new_plans,
                "no_town": self.no_town,
                "fingerprint": self.fingerprint}


# ---------------------------------------------------------------------------
# Towns: the clinic's own, then the loaded geography.
# ---------------------------------------------------------------------------

class _Towns:
    """Finds a typed town in one state. The clinic's own towns rows first (by name), then the geography's towns
    (by name, shown name, label, and name with its kind) and their other names. Read once per state."""

    def __init__(self, db: Session, org_id: str):
        self.db = db
        self.org_id = org_id
        self.loaded = db.query(GeoTown.geoid).first() is not None
        self._own: dict = {}
        for town_id, name, state, geoid in db.query(Town.id, Town.name, Town.state, Town.geoid).filter(
                Town.org_id == org_id):
            self._own.setdefault(((state or "").upper(), _town_key(name)), []).append((town_id, name, geoid))
        self._states: dict = {}
        self._found: dict = {}
        self._county: dict = {}  # a Census town's county, as `_county_key` spells it

    def _state_index(self, state: str):
        if state not in self._states:
            towns: dict = {}
            names: dict = {}
            for geoid, name, display, label, kind, county in self.db.query(
                    GeoTown.geoid, GeoTown.name, GeoTown.display, GeoTown.label, GeoTown.kind,
                    GeoCounty.name).outerjoin(GeoCounty, GeoCounty.id == GeoTown.county_id).filter(
                    GeoTown.state == state):
                names[geoid] = (name, display, label)
                self._county[geoid] = _county_key(county or "")
                for key in {_town_key(name), _town_key(display), _town_key(label), _town_key(f"{name} {kind}"),
                            _town_key(f"{display} {kind}")}:
                    if key:
                        towns.setdefault(key, set()).add(geoid)
            places: dict = {}
            for pid, name, card, geoid in self.db.query(GeoPlace.id, GeoPlace.name, GeoPlace.card,
                                                         GeoPlace.geoid).filter(GeoPlace.state == state,
                                                                                GeoPlace.scope == "name"):
                for key in {_town_key(name), _town_key(card)}:
                    if key:
                        places.setdefault(key, {})[geoid] = (pid, card)
            self._states[state] = (towns, places, names)
        return self._states[state]

    def find(self, typed: str, state: str, county: str = "") -> "TownAnswer":
        """What a typed town of `state` is; a `county` settles a name several Census towns share (`choose`)."""
        key = (state, _town_key(_Towns.written(typed)), _county_key(county))
        if key not in self._found:
            answer = self._find(typed, state) if not key[2] else self.find(typed, state)
            if key[2] and answer.kind == "choose":
                ids = [c["geoid"] for c in answer.choices if self._county.get(c["geoid"]) == key[2]]
                if len(ids) == 1:
                    _towns, _places, names = self._state_index(state)
                    answer = TownAnswer("linked", answer.written, names[ids[0]][1], geoid=ids[0])
            self._found[key] = answer
        return self._found[key]

    def _find(self, typed: str, state: str) -> "TownAnswer":
        """What a typed town of `state` is: the clinic's own town of that spelling; else the one Census town (or
        other name) the geography gives it; else several (the person picks, with their counties); else none (the
        closest names of the state are offered). The last two are added as written unless the person picks."""
        text = _Towns.written(typed)
        key = _town_key(text)
        own = self._own.get((state, key), [])
        if len(own) == 1:
            town_id, name, geoid = own[0]
            return TownAnswer("own", text, name, town_id=town_id, geoid=geoid)
        towns, places, names = self._state_index(state)
        hits = set(towns.get(key, set()))
        bracket = _BRACKET.search(text)
        if not hits and bracket:
            # "Jamaica Plain (Boston)": the other name and its town.
            inner = _town_key(bracket.group(1))
            outer = _town_key(text[:bracket.start()])
            for geoid, (pid, card) in places.get(outer, {}).items():
                if _town_key(names.get(geoid, ("",))[0]) == inner:
                    return TownAnswer("linked", text, card, geoid=geoid, place_id=pid, card=card)
            hits = set(towns.get(outer, set()))
        if len(hits) == 1:
            geoid = hits.pop()
            return TownAnswer("linked", text, names[geoid][1], geoid=geoid)
        found = places.get(key, {}) if not hits else {}
        if len(found) == 1:
            geoid, (pid, card) = next(iter(found.items()))
            return TownAnswer("linked", text, card, geoid=geoid, place_id=pid, card=card)
        if hits or len(found) > 1:
            ids = sorted(hits or found)
            return TownAnswer("choose", text, None, choices=[
                {"geoid": g, "name": names[g][1], "label": names[g][2]} for g in ids][:8])
        if not names:
            return TownAnswer("none", text, None, suggestions=[])
        close = difflib.get_close_matches(key, list(towns), n=8, cutoff=0.75)
        picks: list = []
        for k in close:
            for g in sorted(towns[k]):
                if g not in [p["geoid"] for p in picks]:
                    picks.append({"geoid": g, "name": names[g][1], "label": names[g][2]})
        return TownAnswer("none", text, None, suggestions=picks[:3])

    def geo(self, geoid: str, state: str) -> Optional[tuple]:
        """(name shown) of a Census town of `state`, or None: a pick the person sent is checked here."""
        _towns, _places, names = self._state_index(state)
        got = names.get(geoid)
        return got[1] if got else None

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

def _check_plans(db: Session, org_id: str, insurer_names: list[str], plans: list) -> dict:
    """{insurer column name: ("plan", InsurancePlan) | ("line", InsuranceNode) | ("own", name)}. A column with no
    choice is the clinic's own plan named by its heading. 422 when two columns would answer one plan."""
    chosen: dict = {}
    for item in plans or []:
        name = item.get("column")
        if name in insurer_names and name not in chosen:
            chosen[name] = item
    out: dict = {}
    seen: set = set()
    for name in insurer_names:
        item = chosen.get(name)
        if item is None or (item.get("plan_id") is None and not item.get("ref_id")):
            lines = [ln for ln in LINES if ln in ((item or {}).get("lines") or [])]
            plan_names = [f"{name} {LINES[ln]}" for ln in lines] or [name]
            for plan_name in plan_names:
                marker = ("name", plan_name.casefold())
                if marker in seen:
                    raise HTTPException(422, {"code": "plan_twice", "message": PLAN_TWICE})
                seen.add(marker)
            out[name] = ("own", plan_names)
            continue
        elif item.get("plan_id") is not None:
            plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org_id,
                                                  InsurancePlan.id == item["plan_id"]).first()
            if plan is None:
                raise HTTPException(409, {"code": "plan_not_found", "message": PLAN_NOT_FOUND})
            marker = ("name", plan.name.casefold())
            out[name] = ("plan", plan)
        else:
            node = db.query(InsuranceNode).filter(InsuranceNode.level == "line",
                                                  InsuranceNode.id == item.get("ref_id")).first()
            if node is None:
                raise HTTPException(409, {"code": "plan_not_found", "message": PLAN_NOT_FOUND})
            marker = ("line", node.id)
            out[name] = ("line", node)
        if marker in seen:
            raise HTTPException(422, {"code": "plan_twice", "message": PLAN_TWICE})
        seen.add(marker)
    return out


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
    for name, (kind, row) in chosen.items():
        if kind == "own":
            out[name] = [_own_plan(db, org, plan_name, at, report) for plan_name in row]
            continue
        if kind == "plan":
            row.hidden = False
            out[name] = [row]
            continue
        plan = _org_plan(db, org, row, at, counter)
        if plan is None:
            raise HTTPException(409, {"code": "plan_name_taken", "message": PLAN_NAME_TAKEN})
        out[name] = [plan]
    report.plans_added += counter.plans_added
    return out


# ---------------------------------------------------------------------------
# The load.
# ---------------------------------------------------------------------------

def _leads(parsed) -> list[LoadLead]:
    out = []
    for row in parsed.rows:
        own = list_import.state_code(row["state"]) if row["state"] else ""
        out.append(LoadLead(
            row_no=row["row_no"], provider_name=row["name"], location=row["town"], phone=row["phone"],
            state=own, specialty=row["specialty"], subspecialty=row["subspecialty"], fax=row["fax"],
            children=row["children"], spanish=row["spanish"], street=row["street"], postal_code=row["postal_code"],
            website=row["website"], tags=row["tags"], county=" ".join(row["county"].split()),
            statuses={"new_patients": status_of(row["new_patients"]), "pedi": status_of(row["children"]),
                      "spanish": status_of(row["spanish"])},
            insurers=dict(row["insurers"] or {}), typed_state=row["state"]))
    return out


class _Names:
    """The review's one list of typed values (towns, specialties, subspecialties, tags): each value's outcome from
    `list_names.suggest`, its office count, and the person's answer for it, which covers every row with that value.
    `answers` is {(kind, state, key): value or "keep"}."""

    def __init__(self, towns: "_Towns", answers: dict):
        self.towns = towns
        self.answers = answers
        self.entries: dict = {}

    def note(self, kind: str, typed: str, state: str = "", county: str = "") -> tuple[dict, Optional[str]]:
        """(the value's entry, the person's answer or None). A town's county is part of its value only when it
        settles the town (`_Towns.find`); otherwise the county is set aside and the town is one value."""
        written = _Towns.written(typed) if kind == "town" else " ".join(typed.split())
        if kind == "town" and county and self.towns.find(written, state, county).kind != "linked":
            county = ""
        if kind != "town" or self.towns.find(written, state).kind != "choose":
            county = ""
        key = (kind, state, _town_key(written) if kind == "town" else written.casefold())
        if county:
            key = key + (_county_key(county),)
        entry = self.entries.get(key)
        if entry is None:
            if county:
                got = self.towns.find(written, state, county)
                got = list_names.NameAnswer("standard", got.standard)
            else:
                got = list_names.suggest(kind, written, state=state, towns=self.towns)
            entry = self.entries[key] = {"kind": kind, "typed": written, "state": state, "offices": 0,
                                         "outcome": got.outcome, "standard": got.standard,
                                         "suggestions": got.suggestions, "chosen": None}
            if county:
                entry["county"] = " ".join(county.split())
        entry["offices"] += 1
        answer = self.answers.get(key)
        if answer == KEEP and entry["outcome"] != "own":
            entry["chosen"] = KEEP
            return entry, KEEP
        if answer and answer in [o["value"] for o in entry["suggestions"]]:
            entry["chosen"] = answer
            return entry, answer
        return entry, None

    def shown(self) -> list:
        """The values the review lists: a standard name other than the one typed, every suggestion, every value
        kept as the clinic's own; in kind order, then by office count."""
        order = {k: i for i, k in enumerate(list_names.KINDS)}
        out = [e for e in self.entries.values()
               if e["outcome"] != "standard" or e["standard"] != e["typed"] or e["chosen"]]
        return sorted(out, key=lambda e: (order[e["kind"]], -e["offices"], e["typed"].casefold()))


def _place(lead: LoadLead, towns: _Towns, choice: str, names: _Names) -> Optional[str]:
    """Sets the lead's state, town and specialty names; returns the reason it needs a look, or None."""
    if not _fold(lead.provider_name):
        return NO_NAME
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
            names.note("insurance", column)
    for kind in ("specialty", "subspecialty"):
        typed = (getattr(lead, kind) or "").strip()
        if not typed:
            continue
        entry, answer = names.note(kind, typed)
        if answer and answer != KEEP:
            setattr(lead, kind, answer)
        elif entry["outcome"] == "standard" and kind == "subspecialty":
            lead.subspecialty = entry["standard"]
    if lead.tags:
        # Each tag read on its own, then kept with the subspecialty cell in one text, as the office editor keeps
        # an office's tags ("Sleep Medicine, Sleep Study"), each name once.
        kept = split_tags(lead.subspecialty) if lead.subspecialty else []
        for typed in split_tags(lead.tags):
            entry, answer = names.note("tag", typed)
            if answer and answer != KEEP:
                kept.append(answer)
            elif entry["outcome"] == "standard" and answer != KEEP:
                kept.append(entry["standard"])
            else:
                kept.append(entry["typed"])
        lead.subspecialty = ", ".join(split_tags(", ".join(kept)))
    if not _fold(lead.location):
        lead.no_town = True
        lead.location = ""
        return None
    found = towns.find(lead.location, state, lead.county)
    entry, answer = names.note("town", lead.location, state, lead.county)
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


def _lock(db: Session, org_id: str) -> None:
    """The clinic's list lock. On SQLite (one's own machine) the lock is the database's one writer: taken here with
    a write that changes nothing, so a second load waits until the first has committed and then reads what it
    added."""
    snapshots.lock_clinic_list(db, org_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE organizations SET kind = kind WHERE id = :org_id"), {"org_id": org_id})


def load(db: Session, user: User, columns: list, rows: list, *, state: str = "", plans: Optional[list] = None,
         answers: Optional[list] = None, apply: bool, at: Optional[datetime] = None) -> LoadReport:
    """The preview (`apply=False`: every step, then a rollback) or the load (`apply=True`: committed)."""
    at = at or datetime.now(timezone.utc)
    org = db.get(Organization, user.org_id)
    if org is None or org.kind != "tenant":
        raise HTTPException(409, NOT_A_CLINIC)
    try:
        parsed = list_import.parse_list(columns, rows)
    except ListRefused as exc:
        raise HTTPException(422, exc.detail()) from None
    choice = list_import.state_code(state) if state else ""
    if state and not choice:
        raise HTTPException(422, {"code": "state_unknown", "message": UNKNOWN_STATE})
    report = LoadReport(rows=len(parsed.rows), fingerprint=parsed.fingerprint)
    try:
        _lock(db, org.id)
        chosen = _check_plans(db, org.id, parsed.insurer_names, plans or [])
        picks = {}
        for item in answers or []:
            kind, typed, choice_ = item.get("kind"), item.get("typed", ""), item.get("choice")
            if kind not in list_names.KINDS or not choice_:
                continue
            if kind == "town":
                st = list_import.state_code(item.get("state", ""))
                if st:
                    key = (kind, st, _town_key(_Towns.written(typed)))
                    county = _county_key(item.get("county") or "")
                    picks[key + (county,) if county else key] = choice_
            else:
                picks[(kind, "", " ".join(typed.split()).casefold())] = choice_
        towns = _Towns(db, org.id)
        report.towns_loaded = towns.loaded
        names = _Names(towns, picks)
        found: list[LoadLead] = []
        for lead in _leads(parsed):
            reason = _place(lead, towns, choice, names)
            if reason:
                report.look.append({"row": lead.row_no, "reason": reason})
            else:
                found.append(lead)
        report.names = names.shown()
        # The match and the add read the town by name: the town row's own name (an other name's town included).
        # A town of the geography is shown by its display name, an other name by its card.
        geo_names = {g: (n, d) for g, n, d in db.query(GeoTown.geoid, GeoTown.name, GeoTown.display).filter(
            GeoTown.geoid.in_(sorted({p.geoid for p in found if p.geoid}) or [""]))}
        own_names = {t: n for t, n in db.query(Town.id, Town.name).filter(
            Town.org_id == org.id, Town.id.in_(sorted({p.town_id for p in found if p.town_id}) or [-1]))}
        placed: list[LoadLead] = []
        first_row: dict = {}
        for lead in found:
            if lead.no_town:
                pass
            elif lead.written is not None:
                lead.location = lead.written
            elif lead.town_id is not None:
                lead.location = own_names.get(lead.town_id) or lead.location
            else:
                name, display = geo_names[lead.geoid]
                lead.location = name
                lead.location_text = lead.location_text or display
            # One office per name and town in a state, as the add counts them.
            key = (list_import_add._name_key(lead.provider_name), list_import_add._town_key(lead.location),
                   lead.state)
            if key in first_row:
                report.already.append({"row": lead.row_no, "name": lead.provider_name,
                                       "reason": SAME_AS_ROW.format(row=first_row[key])})
                continue
            first_row[key] = lead.row_no
            placed.append(lead)
        adding: list[LoadLead] = []
        for lead, outcome in list_import_add.match(db, org, placed).outcomes:
            if outcome == "excluded":
                adding.append(lead)
            else:
                report.already.append({"row": lead.row_no, "name": lead.provider_name, "reason": ALREADY_HERE})
        report.already.sort(key=lambda r: r["row"])
        for lead in adding:
            report.to_add.append({"row": lead.row_no, "name": lead.provider_name,
                                  "town": lead.location_text or lead.location, "state": lead.state})
            if lead.no_town:
                report.no_town.append(lead.row_no)

            if lead.postal_code and not list_import_add._kept_zip(lead.postal_code):
                report.blanked.append({"row": lead.row_no, "field": "ZIP code"})
            if lead.website and not list_import_add._kept_website(lead.website):
                report.blanked.append({"row": lead.row_no, "field": "website"})
        if adding:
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
                                                find=source.find_office)
            if added.count != len(adding):
                # Every row was placed above, so the add takes each one; anything else is a fault, never a half load.
                raise RuntimeError("the spreadsheet's add did not take every placed row")
            report.added = added.count
            report.unknown_specialties = list(added.unknown_specialties)
            for office, lead in zip(added.added, added.added_leads):
                for name, mark in (lead.insurers or {}).items():
                    if mark not in ("Y", "N"):
                        continue
                    for plan in plan_of.get(name, []):
                        db.add(OfficeInsuranceStatus(office_id=office.id, plan_id=plan.id,
                                                     status=Status.accepted if mark == "Y" else Status.declined))
                        report.insurance_answers += 1
            db.flush()
            audit.record(db, user, LOAD_EVENT, **report.counts(), snapshot_id=snap.id)
            if apply:
                from .sources import CheckRequest

                source.request_check(org.slug, [
                    CheckRequest(office_id=office.id, name=office.provider_name, town=office.location or "",
                                 state=st, ref=office.source_ref or "")
                    for office, st in zip(added.added, added.added_states)])
        if apply:
            db.commit()
            report.applied = True
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    return report


def directory_state(db: Session, user: User) -> dict:
    """What the screen needs before a file is chosen: how many open offices the clinic has, whether it can take a
    spreadsheet, whether the town list is loaded, the states of its towns (the likely answer when a list has no
    state column), and the standard tag names (services, procedures, conditions, tests, subspecialties), so a yes/no
    column headed by one is read as that tag rather than as an insurance plan."""
    org = db.get(Organization, user.org_id)
    offices = db.query(Office.id).filter(Office.org_id == user.org_id, Office.is_closed.is_(False)).count()
    states = sorted({(s or "").upper() for (s,) in db.query(Town.state).filter(Town.org_id == user.org_id)
                     if (s or "").upper() in STATE_NAMES})
    return {"offices": offices, "can_load": org is not None and org.kind == "tenant",
            "towns_loaded": db.query(GeoTown.geoid).first() is not None, "states": states,
            "tags": _standard_tags()}


def _standard_tags() -> list[str]:
    names = {e.canonical for e in vocabulary.load().entries
             if e.kind in vocabulary.TOKEN_KINDS and not e.reserved and e.rule not in ("joint", "search_only")}
    return sorted(names, key=str.casefold)
