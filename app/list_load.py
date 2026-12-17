"""A Master loads the clinic's own spreadsheet of offices into its own directory: the preview and the load.

The web app reads the file on the person's computer and sends only the columns they chose, under the list's own
column names (app/list_import.py: `name`, `town`, `state`, ..., `insurer:<name>`). The file itself never arrives.
`load(db, user, body, apply=...)` then does, in one transaction:

1. the list's own checks (`list_import.parse_list`: the column allow-list, the notes refusal, the caps, the
   patient-information screens; a refusal names a row or column number, never a value);
2. the clinic's list lock (`snapshots.lock_clinic_list`), so a load never interleaves an Undo, another load or a
   catalog change;
3. each row placed: its state (its own cell, a ", ST" ending on its town, or the one state the person chose for
   rows without one), then its town, found among the clinic's own towns or in the loaded geography (`geo_towns`,
   `geo_places`: a town's name, the name it is shown by, or one of its other names). A town that is not found, or
   that more than one town of the state is called, is never guessed: the row "needs a look", with its reason;
4. the rows matched against the clinic's own open offices (`list_import_add.match`); an office already there is
   never changed, only counted and listed. Two rows for one name and town make one office;
5. when anything is to be added: a snapshot first (action `clinic_list`, so the Undo in Undo history removes what
   this load added, app/snapshots.py), a town row for each town the clinic does not have yet (from the geography,
   with its id), the offices (`list_import_add.add_offices`, history type `clinic_list`), and each office's answer
   for every insurance column the person kept, against the plan they matched it to (an existing plan of the
   clinic, or a line of the insurance list added the way the catalog adds one);
6. one audit row, `directory.list_loaded`, with counts only.

The preview runs every step and rolls back, so its counts are the ones the load gives. A load of the same file
twice adds nothing the second time: every office is then already there.

New patients, children and Spanish are kept as the list says them: yes is accepted, no is declined, anything
else (blank, "call", "?") is unknown.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import audit, list_import, list_import_add, snapshots
from .geo_write import find_or_make_town
from .list_import import STATE_NAMES, ListLead, ListRefused
from .models import (GeoPlace, GeoTown, InsuranceNode, InsurancePlan, Office, OfficeInsuranceStatus, Organization,
                     Status, Town, User)

LOAD_EVENT = "directory.list_loaded"
SNAPSHOT_DESCRIPTION = "Before adding {n} offices from a spreadsheet"

# The reasons a row needs a look (its office is not added), and the reasons an office is already there.
NO_NAME = "No office name."
NO_STATE = "No state. Add a state column, or choose the state for rows without one."
UNKNOWN_STATE = "The state is not one we know. Use a two-letter state such as RI."
NO_TOWN = "No town."
TOWN_NOT_FOUND = "The town was not found in {state}. Check its spelling."
TOWN_TWICE = "More than one town in {state} has this name. Write it the way the town list shows it, with its county."
SAME_AS_ROW = "Same office as row {row} of this spreadsheet."
ALREADY_HERE = "Already in your directory (same name and town, or same phone). It was not changed."

PLAN_MISSING = "Choose a plan for each insurance column, or leave the column out."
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


def _fold(text: str) -> str:
    return " ".join(_WORDS.findall((text or "").casefold()))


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


@dataclass
class LoadReport:
    rows: int = 0
    to_add: list = field(default_factory=list)      # [{row, name, town, state}]
    already: list = field(default_factory=list)     # [{row, name, reason}]
    look: list = field(default_factory=list)        # [{row, reason}]
    blanked: list = field(default_factory=list)     # [{row, field}]: added, that cell left blank
    towns_added: int = 0
    plans_added: int = 0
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
            self._own.setdefault(((state or "").upper(), _fold(name)), []).append((town_id, geoid))
        self._states: dict = {}

    def _state_index(self, state: str):
        if state not in self._states:
            towns: dict = {}
            names: dict = {}
            for geoid, name, display, label, kind in self.db.query(
                    GeoTown.geoid, GeoTown.name, GeoTown.display, GeoTown.label, GeoTown.kind).filter(
                    GeoTown.state == state):
                names[geoid] = name
                for key in {_fold(name), _fold(display), _fold(label), _fold(f"{name} {kind}"),
                            _fold(f"{display} {kind}")}:
                    if key:
                        towns.setdefault(key, set()).add(geoid)
            places: dict = {}
            for pid, name, card, geoid in self.db.query(GeoPlace.id, GeoPlace.name, GeoPlace.card,
                                                         GeoPlace.geoid).filter(GeoPlace.state == state,
                                                                                GeoPlace.scope == "name"):
                for key in {_fold(name), _fold(card)}:
                    if key:
                        places.setdefault(key, {})[geoid] = (pid, card)
            self._states[state] = (towns, places, names)
        return self._states[state]

    def find(self, typed: str, state: str):
        """(town row id or None, geoid or None, place id or None, location text, reason or None)."""
        text = _TOWN_PREFIX.sub("", (typed or "").strip())
        tail = list_import_add._STATE_TAIL.search(text)
        if tail and tail.group(1).upper() in STATE_NAMES:
            text = text[:tail.start()].strip()
        key = _fold(text)
        if not key:
            return None, None, None, "", NO_TOWN
        own = self._own.get((state, key), [])
        if len(own) == 1:
            town_id, geoid = own[0]
            return town_id, geoid, None, None, None
        towns, places, names = self._state_index(state)
        hits = set(towns.get(key, set()))
        bracket = _BRACKET.search(text)
        if not hits and bracket:
            # "Jamaica Plain (Boston)": the other name and its town.
            inner = _fold(bracket.group(1))
            outer = _fold(text[:bracket.start()])
            for geoid, (pid, card) in places.get(outer, {}).items():
                if _fold(names.get(geoid, "")) == inner:
                    return None, geoid, pid, card, None
            hits = set(towns.get(outer, set()))
        state_name = STATE_NAMES.get(state, state)
        if len(hits) == 1:
            return None, hits.pop(), None, None, None
        if len(hits) > 1:
            return None, None, None, "", TOWN_TWICE.format(state=state_name)
        found = places.get(key, {})
        if len(found) == 1:
            geoid, (pid, card) = next(iter(found.items()))
            return None, geoid, pid, card, None
        if len(found) > 1:
            return None, None, None, "", TOWN_TWICE.format(state=state_name)
        return None, None, None, "", TOWN_NOT_FOUND.format(state=state_name)


# ---------------------------------------------------------------------------
# Insurance columns -> the clinic's plans.
# ---------------------------------------------------------------------------

def _check_plans(db: Session, org_id: str, insurer_names: list[str], plans: list) -> dict:
    """{insurer column name: ("plan", InsurancePlan) | ("line", InsuranceNode)}; 422 when a kept column has no
    plan, or two columns share one."""
    chosen: dict = {}
    for item in plans or []:
        name = item.get("column")
        if name in insurer_names and name not in chosen:
            chosen[name] = item
    out: dict = {}
    seen: set = set()
    for name in insurer_names:
        item = chosen.get(name)
        if item is None:
            raise HTTPException(422, {"code": "plan_missing", "message": PLAN_MISSING})
        if item.get("plan_id") is not None:
            plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org_id,
                                                  InsurancePlan.id == item["plan_id"]).first()
            if plan is None:
                raise HTTPException(409, {"code": "plan_not_found", "message": PLAN_NOT_FOUND})
            marker = ("line", plan.insurance_node_id) if plan.insurance_node_id is not None else ("plan", plan.id)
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


def _plans_for(db: Session, org: Organization, chosen: dict, at: datetime, report: LoadReport) -> dict:
    """{insurer column name: InsurancePlan}, each found or added the way the catalog does (a hidden plan is shown
    again; a line's plan is the clinic's own, a same-named plan typed before the lists, or a new one)."""
    from .sources.seed import _org_plan

    counter = SimpleNamespace(plans_added=0)
    out: dict = {}
    for name, (kind, row) in chosen.items():
        if kind == "plan":
            row.hidden = False
            out[name] = row
            continue
        plan = _org_plan(db, org, row, at, counter)
        if plan is None:
            raise HTTPException(409, {"code": "plan_name_taken", "message": PLAN_NAME_TAKEN})
        out[name] = plan
    report.plans_added = counter.plans_added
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
            website=row["website"],
            statuses={"new_patients": status_of(row["new_patients"]), "pedi": status_of(row["children"]),
                      "spanish": status_of(row["spanish"])},
            insurers=dict(row["insurers"] or {}), typed_state=row["state"]))
    return out


def _place(lead: LoadLead, towns: _Towns, choice: str) -> Optional[str]:
    """Sets the lead's state and town; returns the reason it needs a look, or None."""
    if not _fold(lead.provider_name):
        return NO_NAME
    state = lead.state
    if lead.typed_state and not state:
        return UNKNOWN_STATE
    if not state:
        state = list_import_add._tail_state(lead.location) or choice
    if not state:
        return NO_STATE
    lead.state = state
    if not (lead.location or "").strip():
        return NO_TOWN
    town_id, geoid, place_id, card, reason = towns.find(lead.location, state)
    if reason:
        return reason
    lead.town_id = town_id
    lead.geoid = geoid
    lead.place_id = place_id
    lead.location_text = card or None
    return None


def _lock(db: Session, org_id: str) -> None:
    """The clinic's list lock. On SQLite (one's own machine) the lock is the database's one writer: taken here with
    a write that changes nothing, so a second load waits until the first has committed and then reads what it
    added."""
    snapshots.lock_clinic_list(db, org_id)
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE organizations SET kind = kind WHERE id = :org_id"), {"org_id": org_id})


def load(db: Session, user: User, columns: list, rows: list, *, state: str = "", plans: Optional[list] = None,
         apply: bool, at: Optional[datetime] = None) -> LoadReport:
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
        towns = _Towns(db, org.id)
        report.towns_loaded = towns.loaded
        found: list[LoadLead] = []
        for lead in _leads(parsed):
            reason = _place(lead, towns, choice)
            if reason:
                report.look.append({"row": lead.row_no, "reason": reason})
            else:
                found.append(lead)
        # The match and the add read the town by name: the town row's own name (an other name's town included).
        # A town of the geography is shown by its display name, an other name by its card.
        geo_names = {g: (n, d) for g, n, d in db.query(GeoTown.geoid, GeoTown.name, GeoTown.display).filter(
            GeoTown.geoid.in_(sorted({p.geoid for p in found if p.geoid}) or [""]))}
        own_names = {t: n for t, n in db.query(Town.id, Town.name).filter(
            Town.org_id == org.id, Town.id.in_(sorted({p.town_id for p in found if p.town_id}) or [-1]))}
        placed: list[LoadLead] = []
        first_row: dict = {}
        for lead in found:
            if lead.town_id is not None:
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
            if lead.postal_code and not list_import_add._kept_zip(lead.postal_code):
                report.blanked.append({"row": lead.row_no, "field": "ZIP code"})
            if lead.website and not list_import_add._kept_website(lead.website):
                report.blanked.append({"row": lead.row_no, "field": "website"})
        if adding:
            snap = snapshots.create_snapshot(db, org.id, snapshots.LIST_LOAD_ACTION,
                                             SNAPSHOT_DESCRIPTION.format(n=len(adding)), user.id)
            report.snapshot_id = snap.id
            for lead in adding:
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
                    plan = plan_of.get(name)
                    if plan is None or mark not in ("Y", "N"):
                        continue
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
    spreadsheet, whether the town list is loaded, and the states of its towns (the likely answer when a list has no
    state column)."""
    org = db.get(Organization, user.org_id)
    offices = db.query(Office.id).filter(Office.org_id == user.org_id, Office.is_closed.is_(False)).count()
    states = sorted({(s or "").upper() for (s,) in db.query(Town.state).filter(Town.org_id == user.org_id)
                     if (s or "").upper() in STATE_NAMES})
    return {"offices": offices, "can_load": org is not None and org.kind == "tenant",
            "towns_loaded": db.query(GeoTown.geoid).first() is not None, "states": states}
