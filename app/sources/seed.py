"""Seed one organization's directory from a directory source (`python -m app.admin seed`).

The offices the source offers become offices of that organization's OWN directory, through the list import's add
(`list_import_add.add_offices`), with one history row each of the system type `directory_seed`. In order, in one
transaction:

1. the clinic's list lock (`snapshots.lock_clinic_list`), so the seed never interleaves an Undo or a list add;
2. the source's offices whose `ref` no office of the organization holds yet (so a second run adds nothing twice);
3. a snapshot of the directory (action `directory_seed`): restoring it removes the offices this run added, as
   long as nobody has changed them since (app/snapshots.py);
4. each office's town (`_ensure_towns`): the Census town, or a row that keeps the name as written;
5. the organization's own directory match (`list_import_add.match`): an office it already holds under the same
   name and town, or the same phone, is not added again;
6. the add, carrying each record's `ref` into `offices.source_ref`, its map point into `offices.lat`/`lon`, and its
   notes into `offices.notes` (with a sentence naming the other languages its staff speak, Spanish being its own
   status field);
7. each added office's insurance answers, against the organization's plans: an answer for an insurer's line is
   about the insurance tree's line node (`python -m app.admin db load-reference` loads the tree), and the
   organization's plan for that node is used, or added the way the catalog adds one from the list. An answer whose
   insurer and line name no node of the loaded tree is left out and counted;
8. each added office's closed state, when the source offers it closed: the flag, and a closure row with the
   reason, the day, the notes and the successor (the organization's office with the successor's `ref`, when it
   holds one). Like every pipeline write, none of this stamps the office as touched, so restoring the seed's
   snapshot still removes it;
9. one audit row, `directory.seeded`, by the organization's system account, with counts only.

A dry run does all of it and rolls back, so its counts are the ones `--apply` would give and nothing changes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from .. import audit, engine_user, geo_names, list_import_add, snapshots
from ..geo_write import find_or_make_town
from ..models import (
    GeoTown,
    InsuranceNode,
    InsurancePlan,
    Office,
    OfficeClosure,
    OfficeInsuranceStatus,
    Organization,
    Status,
    Town,
    User,
)
from .base import DirectorySource, SourceOffice

SEED_CHANGE_TYPE = snapshots.SOURCE_SEED_TYPE
SEED_SUMMARY = "Added from the directory source"
SEED_EVENT = "directory.seeded"


class SeedRefused(Exception):
    """Refused before anything changed. One plain sentence."""


@dataclass
class SeedLead:
    """One source office in the shape `list_import_add.add_offices` reads."""
    row_no: int
    provider_name: str
    location: str
    phone: str
    state: str
    specialty: str = ""
    subspecialty: str = ""
    fax: str = ""
    street: str = ""
    postal_code: str = ""
    website: str = ""
    booking_delay: str = ""
    ref: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    statuses: Optional[dict] = None
    children: str = ""
    spanish: str = ""
    town_id: Optional[int] = None   # its towns row (`_ensure_towns`)


def notes_of(office: SourceOffice) -> str:
    """The office's notes line: its own notes, then "Staff also speak X and Y." for each language other than
    Spanish (Spanish has its own status field), as the web app's sample shows them."""
    others = [name for name in office.languages if name.casefold() != "spanish"]
    spoken = f"Staff also speak {' and '.join(others)}." if others else ""
    return " ".join(part for part in (office.notes.strip(), spoken) if part)


def lead_from(i: int, office: SourceOffice) -> SeedLead:
    return SeedLead(
        row_no=i, provider_name=office.name, location=office.town, phone=office.phone, state=office.state,
        specialty=office.specialty, subspecialty=office.subspecialty, fax=office.fax, street=office.street,
        postal_code=office.postal_code, website=office.website, booking_delay=office.booking_delay,
        ref=office.ref, lat=office.lat, lon=office.lon,
        statuses={"new_patients": Status(office.new_patients), "pedi": Status(office.pedi),
                  "spanish": Status(office.spanish)})


@dataclass
class SeedReport:
    offered: int = 0
    already_seeded: int = 0         # the organization already holds the source's id
    already_in_directory: int = 0   # matched an office the organization holds by name and town, or phone
    added: int = 0
    with_point: int = 0
    repeated: int = 0               # two records for one name and town in one state: added once
    towns_added: int = 0
    insurance_answers: int = 0
    insurance_left_out: int = 0     # the insurer and line name no line of the loaded insurance tree
    plans_added: int = 0
    closed: int = 0
    snapshot_id: Optional[str] = None
    applied: bool = False

    def counts(self) -> dict:
        return {"offered": self.offered, "already_seeded": self.already_seeded,
                "already_in_directory": self.already_in_directory, "added": self.added,
                "with_point": self.with_point, "repeated": self.repeated, "towns_added": self.towns_added,
                "insurance_answers": self.insurance_answers, "insurance_left_out": self.insurance_left_out,
                "plans_added": self.plans_added, "closed": self.closed}

    def sentence(self) -> str:
        verb = "added" if self.applied else "would be added"
        return (f"{self.added} {verb} ({self.with_point} with a map point); {self.already_seeded} already seeded, "
                f"{self.already_in_directory} already in the directory, {self.repeated} repeated; "
                f"{self.towns_added} new towns; {self.insurance_answers} insurance answers on {self.plans_added} "
                f"new plans, {self.insurance_left_out} left out (not on the loaded insurance list); "
                f"{self.closed} closed; {self.offered} offered by the source.")


def _ensure_towns(db: Session, org: Organization, leads: list[SeedLead], offices: list[SourceOffice]) -> int:
    """Gives every lead its towns row: the Census town its office is in (`geo_names.only_town`), else a row of the
    organization's own with the name as written, one for each name and state. Such a row says a county only when its
    offices agree on it. Returns how many rows were made."""
    count = db.query(Town).filter(Town.org_id == org.id).count
    before = count()
    filed: dict = {None: None}  # {GEOID: towns.id, or None when the database does not hold that town}
    held = db.query(Town).filter(Town.org_id == org.id, Town.geoid.is_(None)).order_by(Town.id.desc())
    own = {(t.state, list_import_add._town_key(t.name)): t for t in held}
    made = set()
    for lead, office in zip(leads, offices):
        geoid = geo_names.only_town(office.town, office.state, zip5=office.postal_code[:5], county=office.county)
        if geoid not in filed:
            filed[geoid] = find_or_make_town(db, org.id, geoid).id if db.get(GeoTown, geoid) else None
        lead.town_id = filed[geoid]
        if lead.town_id is None:
            key = (office.state, list_import_add._town_key(office.town))
            if key not in own:
                own[key] = Town(org_id=org.id, name=office.town, state=office.state, county=office.county,
                                is_active=True)
                db.add(own[key])
                db.flush()
                made.add(key)
            elif key in made and own[key].county != office.county:
                own[key].county = ""
            lead.town_id = own[key].id
    return count() - before


def _line_node(lines_by_insurer: dict, insurer: str, line: str) -> Optional[InsuranceNode]:
    """The tree's line node an answer for (`insurer`, `line`) is about: the insurer's line of that name, else the
    insurer's only line (a program such as Medicare has one). None when the tree holds neither."""
    lines = lines_by_insurer.get(insurer, [])
    if line:
        named = [n for n in lines if n.line == line]
        if len(named) == 1:
            return named[0]
    return lines[0] if len(lines) == 1 else None


def _org_plan(db: Session, org: Organization, node: InsuranceNode, at: datetime,
              report: SeedReport) -> Optional[InsurancePlan]:
    """The organization's plan for `node`, as the catalog's add from the list finds or makes it: its own (shown
    again if hidden), a plan of the same name typed before the lists (linked to `node`), or a new one. None when
    the name is held by another line's plan."""
    plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org.id,
                                          InsurancePlan.insurance_node_id == node.id).first()
    if plan is None:
        plan = db.query(InsurancePlan).filter(InsurancePlan.org_id == org.id, InsurancePlan.name == node.name).first()
        if plan is not None and plan.insurance_node_id is not None:
            return None
        if plan is not None:
            plan.insurance_node_id = node.id
    if plan is not None:
        plan.hidden = False
        return plan
    plan = InsurancePlan(org_id=org.id, name=node.name, insurance_node_id=node.id, added_at=at)
    db.add(plan)
    db.flush()
    report.plans_added += 1
    return plan


def _add_insurance(db: Session, org: Organization, pairs: list, at: datetime, report: SeedReport) -> None:
    """Step 7 of the module docstring, for `pairs` of (added office, its source record)."""
    answers = [(office, answer) for office, rec in pairs for answer in rec.insurance]
    if not answers:
        return
    lines_by_insurer: dict = {}
    for node in db.query(InsuranceNode).filter(InsuranceNode.level == "line").order_by(InsuranceNode.id):
        lines_by_insurer.setdefault(node.insurer, []).append(node)
    plans: dict = {}
    written: set = set()
    for office, (insurer, line, status) in answers:
        node = _line_node(lines_by_insurer, insurer, line)
        if node is not None and node.id not in plans:
            plans[node.id] = _org_plan(db, org, node, at, report)
        plan = plans.get(node.id) if node is not None else None
        if plan is None or (office.id, plan.id) in written:
            report.insurance_left_out += 1
            continue
        written.add((office.id, plan.id))
        db.add(OfficeInsuranceStatus(office_id=office.id, plan_id=plan.id, status=Status(status)))
        report.insurance_answers += 1


def _add_closed(db: Session, org: Organization, pairs: list, system_id: str, report: SeedReport) -> None:
    """Step 8 of the module docstring, for `pairs` of (added office, its source record)."""
    closed = [(office, rec.closed) for office, rec in pairs if rec.closed is not None]
    if not closed:
        return
    wanted = {state.successor_ref for _office, state in closed if state.successor_ref}
    by_ref = {ref: oid for oid, ref in db.query(Office.id, Office.source_ref).filter(
        Office.org_id == org.id, Office.source_ref.in_(sorted(wanted) or [""]))}
    for office, state in closed:
        successor = by_ref.get(state.successor_ref)
        office.is_closed = True
        db.add(OfficeClosure(office_id=office.id, closed_on=state.closed_on, reason=state.reason, notes=state.notes,
                             successor_office_id=successor if successor != office.id else None,
                             recorded_by_id=system_id))
        report.closed += 1


def seed(db: Session, org: Organization, source: DirectorySource, *, apply: bool,
         at: Optional[datetime] = None) -> SeedReport:
    """Seed `org`'s directory from `source` (the module docstring). Commits on `apply`, else rolls back."""
    if org.kind != "tenant":
        raise SeedRefused("Only a clinic's own directory can be seeded.")
    at = at or datetime.now(timezone.utc)
    report = SeedReport()
    try:
        snapshots.lock_clinic_list(db, org.id)
        offered = source.fetch_offices()
        report.offered = len(offered)
        held = {r for (r,) in db.query(Office.source_ref).filter(Office.org_id == org.id,
                                                                  Office.source_ref.isnot(None))}
        fresh = [o for o in offered if o.ref not in held]
        report.already_seeded = len(offered) - len(fresh)
        if fresh:
            snap = snapshots.create_snapshot(
                db, org.id, snapshots.SOURCE_SEED_ACTION,
                f"Before adding up to {len(fresh)} offices from the directory source")
            report.snapshot_id = snap.id
            leads = [lead_from(i, o) for i, o in enumerate(fresh, start=1)]
            report.towns_added = _ensure_towns(db, org, leads, fresh)
            matched = list_import_add.match(db, org, leads)
            report.already_in_directory = len(leads) - len(matched.excluded_leads)
            added = list_import_add.add_offices(
                db, org, matched.excluded_leads, sorted({o.state for o in fresh}), at=at,
                change_type=SEED_CHANGE_TYPE, summary=SEED_SUMMARY)
            report.added = added.count
            report.repeated = added.repeated
            fresh_by_ref = {o.ref: o for o in fresh}
            pairs = [(office, fresh_by_ref[office.source_ref]) for office in added.added]
            for office, rec in pairs:
                office.notes = notes_of(rec)
            by_ref = {lead.ref: lead for lead in leads}
            report.with_point = sum(1 for o in added.added if by_ref[o.source_ref].lat is not None)
            system = db.get(User, engine_user.get_or_create(db, org.id))
            _add_insurance(db, org, pairs, at, report)
            _add_closed(db, org, pairs, system.id, report)
            db.flush()
            audit.record(db, system, SEED_EVENT, **report.counts(), snapshot_id=snap.id)
        if apply:
            db.commit()
            report.applied = True
        else:
            db.rollback()
    except Exception:
        db.rollback()
        raise
    return report
