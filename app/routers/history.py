"""Directory history -- the permanent, read-only record of what the directory
data has been through, for the people who maintain it.

Stewards run the review queue: they see every request, its payload, its
submitter and their own decision at the moment they make it. This module shows
the same thing *afterwards*, once a request has left the queue: it answers
"when did this number change, and who approved it" without the raw activity
log.

Three rules shape what this module is allowed to do.

1. **It reads. It never writes, and it invents nothing.** Every value here comes
   from a row that already exists: a decided `change_requests` payload, an
   `offices` column, an `office_closures` row. Where the data cannot answer a
   question, the answer is null -- not a guess. In particular there is no
   reconstructed "before": nothing records the value a field held at the moment
   a request was approved, and a direct steward edit (`PATCH /offices/{id}`)
   leaves no request behind at all, so chaining one approved payload to the next
   would produce a *plausible* previous value rather than a true one. What is
   offered instead is honest on both ends -- `after`, the value the request
   actually carried, against `current`, the value the record holds today.
2. **It is not the activity log.** `/logs` records what people *read* -- which
   staff member opened which provider, and when -- plus staff email addresses,
   and it stays with the Master role. Nothing in this module touches `usage_events`.
   Stewards see the change trail; they do not gain a view trail.
3. **Its serializers stay inside what a steward already sees.** Submitter and
   decider appear as display names, exactly as the review queue shows them
   today. No email addresses, no ids of accounts, no analytics.

Retention is the life of the organization's access -- see RETENTION.md.
Nothing here prunes, and nothing calls anything that does.
"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session, selectinload

from .. import age_filter, engine_user, reserved_read, scheduled_closures, specialty_links
from ..auth import require_role
from ..db import get_db
from ..engine_user import ENGINE_AUTHOR
from ..models import (
    AgeRange,
    ChangeRequest,
    Office,
    OfficeClosure,
    OfficeInsuranceStatus,
    OfficeScheduledClosure,
    Role,
    Specialty,
    Status,
    UsageEvent,
    User,
)
from ..normalize_office import SPECIALTIES_KEY
from ..schemas import HistoryPage, OfficeHistory
from ..serializers import INSURANCE_VERIFIED_METHOD
from .change_requests import (
    CLOSURE_FIELDS,
    LIFECYCLE_TYPES,
    PROVENANCE_KEY,
    SITES_KEY,
    STATIC_FIELDS,
    _office_ids,
    _office_refs,
    _user_labels,
    normalized_sites,
)

router = APIRouter(tags=["history"])

# Same shape of ceiling the rest of the API uses: a safety bound, not a page
# size. A steward paging a changelog wants 50 rows; 200 is the point past which
# a request stops being a page and starts being an export.
MAX_LIMIT = 200
DEFAULT_LIMIT = 50

# A request is history once it has been decided. Pending ones belong to the
# review queue, which is a working surface -- putting them here would mean the
# record of what happened changed depending on what had not happened yet.
# 'Applied' is a direct edit's status -- there was never a pending state to
# leave, but it belongs here the same way: something happened to the office.
DECIDED_STATUSES = ("Approved", "Rejected", "Applied")

# The filter values the client sends, mapped to the stored ones. The column
# holds "Approved"/"Rejected" with a capital; asking a URL to carry that is
# asking for a filter that silently matches nothing.
STATUS_FILTERS = {"approved": "Approved", "rejected": "Rejected"}

# Every change type the queue can produce. Used to refuse an unknown filter
# rather than answer it with an empty page -- "no results" and "that is not a
# thing" are different answers, and only one of them tells the user to fix the
# request.
CHANGE_TYPES = (
    "update", "bulk_update", "add_office", "add_offices",
    "close_office", "reopen_office", "direct_edit", "harvest_apply",
    # The ages seed's own row, "Set from the clinic's own records".
    # `UNREVIEWED_CHANGE_TYPES` keeps it out of the review queue.
    "clinic_seed",
    # An office added from the clinic's own list during onboarding
    # (app/onboarding_match.add_list_offices), "Added
    # from your list on {day}". Not Pending, so never in the review queue.
    "clinic_list",
    # An office the seed command added from a directory source (app/sources/seed.py), "Added from the directory
    # source". Not Pending, so never in the review queue; read as the system's work, never a person's.
    "directory_seed",
)

# The age payload keys. `age_ranges` is its own kind,
# `ages`; the "Clear all ages" flag rides beside it and is not a row of its
# own -- the `age_ranges` row already reads "Not recorded".
AGES_KEY = "age_ranges"
AGES_FLAG_KEY = "age_ranges_cleared"


def _text(value) -> str:
    """A payload or column value as the string the client should show.

    `Status` needs its `.value`: it is a `str` mixin, but `str()` on an enum
    member yields "Status.accepted", which would put the class name in front of
    every insurance status in the timeline.
    """
    if value is None:
        return ""
    if isinstance(value, Status):
        return value.value
    return str(value)


def _insurance_now(office: Office) -> dict[str, str]:
    """The office's current plan statuses, by plan name.

    A plan with no row is `unknown` rather than absent -- that is what a missing
    row means everywhere else in this application (see the note in
    routers/offices.py), and reporting it as "no current value" would make an
    approved `unknown` look like it had been undone.
    """
    return {row.plan.name: _text(row.status) for row in office.insurance_statuses}


def _payload_triples(value) -> Optional[list[tuple]]:
    """An `age_ranges` payload value as (min, under, tag_id) triples, or None
    for a value that is not the request shape (a row on disk from before the
    checks). Read defensively, never validated here: history reads."""
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if not isinstance(item, dict):
            return None
        m, u, t = item.get("min_age_months"), item.get("under_age_months"), item.get("tag_id")
        if not isinstance(m, int) or (u is not None and not isinstance(u, int)):
            return None
        out.append((m, u, t if isinstance(t, int) else None))
    return out


def _ages_context(db: Session, org_id: str, rows: list[ChangeRequest],
                  office: Optional[Office]) -> dict:
    """What an `ages` history row needs for one page, in two queries: the
    program names of every tag the page's payloads (and the office's current
    rows) name, and -- on a single office's timeline -- its current rows."""
    current: list[tuple] = []
    if office is not None:
        current = [(r.min_age_months, r.under_age_months, r.tag_id) for r in
                   db.query(AgeRange).filter(AgeRange.org_id == org_id, AgeRange.office_id == office.id)]
    tag_ids = {t for _, _, t in current}
    for cr in rows:
        triples = _payload_triples((cr.payload or {}).get(AGES_KEY))
        tag_ids |= {t for _, _, t in triples or []}
    return {"current": current, "names": age_filter.tag_names_for(db, org_id, tag_ids)}


def _ages_change(value, office: Optional[Office], ctx: dict) -> dict:
    """The `ages` row: `after` and `current` rendered
    through app/ages.py ("Not recorded" for an empty set); `still_applies`
    compares canonical sets, never text."""
    triples = _payload_triples(value)
    names = ctx.get("names", {})
    after = age_filter.describe_rows(triples, names) if triples is not None else ""
    current: Optional[str] = None
    still: Optional[bool] = None
    if office is not None:
        now = ctx.get("current", [])
        current = age_filter.describe_rows(now, names)
        still = triples is not None and age_filter.canonical_sets(triples) == age_filter.canonical_sets(now)
    return {"field": AGES_KEY, "kind": "ages", "after": after, "current": current, "still_applies": still}


def _live_specialty_names(db: Session, org_id: str, office: Office) -> list[str]:
    """The office's live specialty link names, main first -- what a `specialties` history row compares against."""
    links = specialty_links.links_for(db, org_id, office)
    if not links:
        return []
    by_id = {
        row.id: row.name for row in db.query(Specialty).filter(
            Specialty.org_id == org_id,
            Specialty.id.in_([link.specialty_id for link in links])).all()
    }
    return [by_id[link.specialty_id] for link in links if link.specialty_id in by_id]


# `clinic_list` payload keys that are for the engine's list check only, never a row of the clinic's "Office from
# your list" timeline: the row's own state and ZIP (what the check reads) and the specialty as typed (the timeline
# shows the stored `specialty`). The ZIP and state are not in STATIC_FIELDS, so without this they would read as
# insurance plans.
# The specialty a clinic's list typed, kept in a list row's payload beside the matched name; never shown.
TYPED_SPECIALTY_KEY = "typed_specialty"
# A person's change to an office's map place: `{"place": "<fixed words>"}` (app/map_places.py PLACE_WORDS).
PLACE_KEY = "place"
# The load that added the office (its snapshot's id): what undoing that load removes (app/snapshots.py).
LOAD_KEY = "load"
CLINIC_LIST_HIDDEN_KEYS = frozenset({"state", "postal_code", TYPED_SPECIALTY_KEY, LOAD_KEY})


def _changes(
    cr: ChangeRequest, office: Optional[Office], ages_ctx: Optional[dict] = None,
    spec_names: Optional[list[str]] = None,
) -> list[dict]:
    """What the request set, and -- when we know which office is being read --
    what that field holds now.

    `after` is the approved payload, so a value a steward corrected on the way
    through shows the correction: `approve` writes the remap back onto the row
    before applying it, which makes the payload the record of what was actually
    approved rather than what was originally typed.

    `current` is only populated for a single office's timeline, because it is
    only meaningful there. The org-wide changelog covers requests spanning up to
    fifty offices; one "current value" for such a row would be arbitrary.
    """
    if cr.change_type in LIFECYCLE_TYPES:
        # A closure payload is metadata -- why and when -- not a map of office
        # fields. Reading it as one reports `reason` as an insurance plan.
        return []

    statuses = _insurance_now(office) if office is not None else {}
    out = []
    for key, value in (cr.payload or {}).items():
        if cr.change_type == CLINIC_LIST and key in CLINIC_LIST_HIDDEN_KEYS:
            continue  # for the engine's list check, not the clinic's timeline
        if key == SITES_KEY:
            continue  # the add_offices site list, reported separately
        if key == PROVENANCE_KEY:
            continue  # who collected and checked a harvest fill; not a field
        if key == AGES_FLAG_KEY:
            continue  # "Clear all ages" rides beside the `age_ranges` row
        if key == AGES_KEY:
            out.append(_ages_change(value, office, ages_ctx or {}))
            continue
        if key == PLACE_KEY:
            # A person's change to the office's map place (app/map_places.py): fixed words, never the numbers.
            out.append({"field": key, "kind": "field", "after": _text(value), "current": None,
                        "still_applies": None})
            continue
        if key == SPECIALTIES_KEY:
            # The list is a field, never an insurance
            # plan. Rendered comma-joined; `current` is the office's live
            # link names, main first (rule 1 still holds: read rows only,
            # and None when no office is in scope).
            kind = "field"
            after = ", ".join(str(v) for v in value) if isinstance(value, list) else _text(value)
            current = ", ".join(spec_names) if spec_names is not None else None
            out.append({
                "field": key,
                "kind": kind,
                "after": after,
                "current": current,
                "still_applies": None if current is None else current == after,
            })
            continue
        kind = "field" if key in STATIC_FIELDS else "insurance"
        after = _text(value)
        current = None
        if office is not None:
            current = _text(getattr(office, key, "")) if kind == "field" else statuses.get(key, "unknown")
        out.append({
            "field": key,
            "kind": kind,
            "after": after,
            "current": current,
            "still_applies": None if current is None else current == after,
        })
    return out


# The pseudo-name a harvest fill reads under: the same words the insurance
# line already prints, from the one constant. It is never a person: no badge,
# no account, no contributor mark.
PIPELINE_VERIFIER = INSURANCE_VERIFIED_METHOD
ENGINE_SUMMARY = f"Applied by the {INSURANCE_VERIFIED_METHOD}. Not a user-submitted request."
# Every engine event reads as this one fixed sentence: the stored
# `changes_summary` is never read out to anyone. A word list would let a
# source code such as "seed-007" or a bare page address through, so stored
# text is not filtered at all, and no old or future wording can pass. Rows an
# older fill path wrote keep their stored sentence in the database. Who
# decided an engine fill: the engine, never the party that applied it, for
# every reader.

# The change types only the system writes: no signed-in route creates one. A
# row of either kind with no submitter is the engine's own work, never a
# deleted account's (otherwise a `clinic_seed` row would read "Submitted by
# someone no longer listed"). The web app's engine-event check follows the
# same rule.
#
# `clinic_list` is a system type too (no signed-in route writes one), but it is the clinic's own
# list, NOT the engine's work: it never reads as the data hygiene engine and
# never as a person. `is_engine_row` exempts it (`NOT_ENGINE_SYSTEM_TYPES`),
# and so must every other engine predicate (the web app's included).
CLINIC_LIST = "clinic_list"
SYSTEM_CHANGE_TYPES = ("harvest_apply", "clinic_seed", CLINIC_LIST, "directory_seed")
NOT_ENGINE_SYSTEM_TYPES = frozenset({CLINIC_LIST})


def is_engine_row(cr: ChangeRequest, engine_ids=frozenset()) -> bool:
    """True when the data hygiene engine, not a person, wrote `cr`.

    A harvest fill always is. A clinic seed is when no account submitted it;
    should a person ever submit one, their name stays on it. So is a row the
    organization's own engine account (`engine_ids`) submitted, or
    decided when nobody submitted it (the office stamp, a two-touch flag).
    A `clinic_list` row never is: it reads as their list."""
    if cr.change_type == "harvest_apply":
        return True
    if cr.change_type in NOT_ENGINE_SYSTEM_TYPES:
        return False  # the clinic's own list is never the engine's work
    if cr.submitted_by:
        return cr.submitted_by in engine_ids
    if cr.processed_by and cr.processed_by in engine_ids:
        return True
    return cr.change_type in SYSTEM_CHANGE_TYPES


def pipeline_verified(office: Office, rows: list[ChangeRequest], engine_ids=frozenset()) -> bool:
    """Whether the office's verified badge was set by the data hygiene engine rather
    than by a person: the verifier is the organization's engine user (`engine_ids`), or no verifier is recorded and a harvest fill was applied on the
    same day the badge was set (the apply step sets both in one
    transaction). A deleted verifier also nulls the column, which is why the
    same-day fill is required rather than the null alone."""
    if office.verified_by_id is not None and office.verified_by_id in engine_ids:
        return office.verified_at is not None
    if office.verified_by_id is not None or office.verified_at is None:
        return False
    day = office.verified_at.date()
    return any(
        cr.change_type == "harvest_apply" and cr.processed_at is not None
        and cr.processed_at.date() == day
        for cr in rows
    )


def _takes_effect_on(cr: ChangeRequest) -> Optional[str]:
    """The `closed_on` of an approved close request whose day was after the day it was approved
    (Eastern), i.e. one that was scheduled; else None."""
    if cr.change_type != "close_office" or cr.status != "Approved" or cr.processed_at is None:
        return None
    raw = (cr.payload or {}).get("closed_on")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        day = date.fromisoformat(raw.strip())
    except ValueError:
        return None
    return day.isoformat() if day > scheduled_closures.today_eastern(cr.processed_at) else None


def _schedule_ends(db: Session, org_id: str, rows: list[ChangeRequest]) -> dict[str, str]:
    """{request id: "applied" | "cancelled" | "dropped"} for the page's scheduled close requests whose closing day
    has ended, from the audit rows that name them (`scheduled_closures.END_EVENTS`). One read of only those
    requests' rows, and none when the page holds no scheduled close."""
    ids = [cr.id for cr in rows if _takes_effect_on(cr)]
    if not ids:
        return {}
    found = (db.query(UsageEvent.event_type, UsageEvent.details["request_id"].as_string())
             .filter(UsageEvent.org_id == org_id,
                     UsageEvent.event_type.in_(tuple(scheduled_closures.END_EVENTS)),
                     UsageEvent.details["request_id"].as_string().in_(ids))
             .order_by(UsageEvent.id).all())
    return {request_id: scheduled_closures.END_EVENTS[event] for event, request_id in found if request_id}


def _closure_detail(cr: ChangeRequest, schedule_ends: Optional[dict] = None) -> Optional[dict]:
    """The closure metadata a lifecycle request carried, or None. A close approved for a later
    day carries `takes_effect_on` (that day); once the hourly pass has closed the office, `applied_by` (the data
    hygiene engine); and, when the closing day ended without closing it, `schedule_ended` ("cancelled" by a
    steward or "dropped" by the pass). Null otherwise."""
    if cr.change_type not in LIFECYCLE_TYPES:
        return None
    payload = cr.payload or {}
    detail = {k: payload.get(k) for k in CLOSURE_FIELDS}
    takes_effect_on = _takes_effect_on(cr)
    ended = (schedule_ends or {}).get(cr.id) if takes_effect_on else None
    return {
        "closed_on": (detail.get("closed_on") or None),
        "reason": _text(detail.get("reason")),
        "notes": _text(detail.get("notes")),
        "successor_office_id": detail.get("successor_office_id") or None,
        "takes_effect_on": takes_effect_on,
        "applied_by": ENGINE_AUTHOR if ended == "applied" else None,
        "schedule_ended": ended if ended in ("cancelled", "dropped") else None,
    }


def _event(
    cr: ChangeRequest, names: dict[str, str], refs: dict[int, dict],
    office: Optional[Office] = None, ages_ctx: Optional[dict] = None,
    spec_names: Optional[list[str]] = None,
    engine_ids=frozenset(),
    schedule_ends: Optional[dict] = None,
) -> dict:
    """One history event. A direct edit's summary is the plain "Edited
    directly": the client prints "Edited directly by" and the person from
    `submitted_by`, so no name is baked into a sentence.

    An engine fill reads as the engine on both ends, with no provenance
    block, for every reader."""
    ids = _office_ids(cr)
    if cr.status == "Applied":
        outcome = "applied"
    elif cr.status == "Approved":
        outcome = "approved"
    else:
        outcome = "rejected"
    actor = names.get(cr.submitted_by) or cr.submitted_by or ""
    # A direct edit was never proposed and decided by two people at two
    # moments -- it is one steward, one action. Its summary is the plain
    # "Edited directly": the reader's byline adds the person from `submitted_by`.
    summary = "Edited directly" if cr.change_type == "direct_edit" else (cr.changes_summary or "")
    decided_by = names.get(cr.processed_by) or cr.processed_by
    provenance = None
    if cr.change_type == "harvest_apply":
        # No account proposed or decided it: the pipeline staged the value. A
        # reader sees the engine on both ends and no provenance.
        actor = PIPELINE_VERIFIER
        decided_by = PIPELINE_VERIFIER
        summary = ENGINE_SUMMARY
    elif is_engine_row(cr, engine_ids):
        # A clinic seed the engine wrote: the engine on both ends, the same as
        # a harvest fill, but its stored summary is a fixed sentence and stays -- unless it stored a provenance
        # block, which a clinic never reads.
        actor = PIPELINE_VERIFIER
        decided_by = PIPELINE_VERIFIER
        if isinstance(cr.payload, dict) and PROVENANCE_KEY in cr.payload:
            summary = ENGINE_SUMMARY
    elif isinstance(cr.payload, dict) and PROVENANCE_KEY in cr.payload:
        # Any other row that stored a provenance block (a hand edit in the
        # database) reads as the engine's sentence to a clinic, the same as
        # change_requests._sealed_view does.
        summary = ENGINE_SUMMARY
    changes = _changes(cr, office, ages_ctx, spec_names)
    return {
        "id": cr.id,
        "change_type": cr.change_type,
        "outcome": outcome,
        "submitted_at": cr.created_at,
        "decided_at": cr.processed_at,
        # Names, not ids -- the same choice the review queue makes, and for the
        # same reason: the client has no user directory to resolve an id
        # against. Empty when the account has since been deleted: deletion nulls
        # these columns (see models.py), and the durable record of who did what
        # is the audit trail, not this label.
        "submitted_by": actor,
        "decided_by": decided_by,
        "summary": summary,
        "rejection_reason": cr.rejection_reason or "",
        # Offices deleted since, or belonging to another org, simply do not
        # resolve; the count still reports what the request covered.
        "offices": [refs[i] for i in ids if i in refs],
        "office_count": len(ids),
        "changes": changes,
        "sites": normalized_sites(cr.payload or {}) if cr.change_type == "add_offices" else [],
        "closure": _closure_detail(cr, schedule_ends),
        "provenance": provenance,
    }


def _decided(db: Session, org_id: str):
    """Every decided request in the organization, newest decision first."""
    return (
        db.query(ChangeRequest)
        .filter(
            ChangeRequest.org_id == org_id,
            ChangeRequest.status.in_(DECIDED_STATUSES),
        )
        # nullslast for the same reason /offices/closed uses it: a decided row
        # always carries a timestamp, but Postgres and SQLite disagree on where
        # a null would land, and a changelog whose order depends on the engine
        # is not a record. created_at breaks ties within a single decision
        # sweep; the id makes the order total, so paging cannot repeat or skip.
        .order_by(
            desc(ChangeRequest.processed_at).nullslast(),
            desc(ChangeRequest.created_at),
            ChangeRequest.id,
        )
    )


def _touching_office(rows: list[ChangeRequest], office_id: int) -> list[ChangeRequest]:
    """The subset of `rows` that covers `office_id`.

    Refined in Python rather than in SQL because the multi-office list lives in
    a JSON column, and there is no containment predicate that behaves the same
    on SQLite (dev and the test suite) and Postgres (production) without a
    schema change. The SQL side still
    narrows hard -- only requests naming this office directly, plus the ones
    carrying a list at all, ever reach here.
    """
    return [
        cr for cr in rows
        if cr.office_id == office_id or office_id in (cr.office_ids or [])
    ]


@router.get("/offices/{office_id}/history", response_model=OfficeHistory)
def office_history(
    office_id: int,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """Everything the directory records about one office's past.

    Steward+, because this is the maintenance view of a record: it names who
    proposed each change and who decided it, which is the review queue's own
    information rather than the directory's.

    404 rather than 403 for an office in another organization, matching every
    other object-level check in this API -- a 403 would confirm that the id
    names a real record somewhere.
    """
    office = (
        db.query(Office)
        .options(
            selectinload(Office.insurance_statuses).selectinload(OfficeInsuranceStatus.plan),
            selectinload(Office.verified_by),
            selectinload(Office.town),  # the office's typed town
            selectinload(Office.closure).selectinload(OfficeClosure.recorded_by),
        )
        .filter(Office.id == office_id, Office.org_id == user.org_id, reserved_read.shown(user.org_id))
        .first()
    )
    if office is None:
        raise HTTPException(404, "Office not found")

    candidates = _decided(db, user.org_id).filter(
        or_(ChangeRequest.office_id == office_id, ChangeRequest.office_ids.isnot(None))
    ).all()
    rows = _touching_office(candidates, office_id)
    total = len(rows)
    page = rows[offset:offset + limit]

    names = _user_labels(
        db, user.org_id, [r.submitted_by for r in page] + [r.processed_by for r in page])
    refs = _office_refs(db, user.org_id, page)
    ages_ctx = _ages_context(db, user.org_id, page, office)

    closure = office.closure
    verifier = office.verified_by
    # A badge the pipeline set names the pipeline, not nobody: for those
    # offices "verified" means "applied and marked trusted", and the record
    # has to say which kind it is.
    verified_by = (verifier.display_name or verifier.username) if verifier else None
    engine_ids = engine_user.engine_ids(db, user.org_id)
    engine_stamped = office.verified_by_id is not None and office.verified_by_id in engine_ids
    if engine_stamped or (verified_by is None and pipeline_verified(office, rows)):
        verified_by = PIPELINE_VERIFIER
    schedule_ends = _schedule_ends(db, user.org_id, page)
    # The office's closing day still ahead, who approved it and when; null when none.
    scheduled = db.query(OfficeScheduledClosure).filter(
        OfficeScheduledClosure.office_id == office.id, OfficeScheduledClosure.org_id == user.org_id).first()
    scheduled_out = None
    if scheduled is not None and not office.is_closed:
        approver = _user_labels(db, user.org_id, [scheduled.approved_by_id]).get(scheduled.approved_by_id)
        scheduled_out = {"closing_on": scheduled.effective_on, "approved_by": approver or None,
                         "approved_at": scheduled.approved_at}
    return {
        "office": {
            "id": office.id,
            "provider_name": office.provider_name,
            "location": office.location or "",
        },
        "is_closed": bool(office.is_closed),
        "verification": {
            "verified_at": office.verified_at,
            "verified_by": verified_by,
        },
        "closure": None if closure is None else {
            "closed_on": closure.closed_on,
            "reason": closure.reason,
            "notes": closure.notes,
            "successor_office_id": closure.successor_office_id,
            "recorded_by": (
                (closure.recorded_by.display_name or closure.recorded_by.username)
                if closure.recorded_by else None
            ),
            "recorded_at": closure.recorded_at,
        },
        "total": total,
        "events": [_event(
            cr, names, refs, office, ages_ctx,
            _live_specialty_names(db, user.org_id, office),
            engine_ids=engine_ids,
            schedule_ends=schedule_ends,
        ) for cr in page],
        "scheduled_closure": scheduled_out,
    }


@router.get("/history", response_model=HistoryPage)
def directory_history(
    change_type: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, max_length=32),
    office_id: Optional[int] = None,
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.steward)),
):
    """The organization's changelog: every decided request, newest first.

    An unrecognized `change_type` or `status` is refused rather than answered
    with an empty page. "Nothing matched" and "that filter value does not exist"
    look identical in a table, and only one of them is the user's to fix.
    """
    q = _decided(db, user.org_id)

    if change_type:
        if change_type not in CHANGE_TYPES:
            raise HTTPException(400, f"Unknown change type. Expected one of {sorted(CHANGE_TYPES)}")
        q = q.filter(ChangeRequest.change_type == change_type)

    if status:
        stored = STATUS_FILTERS.get(status.lower())
        if stored is None:
            raise HTTPException(400, f"Unknown outcome. Expected one of {sorted(STATUS_FILTERS)}")
        q = q.filter(ChangeRequest.status == stored)

    if office_id is not None:
        # Scoped before it is used, so an id from another organization returns
        # an empty changelog rather than that organization's changelog.
        owned = db.query(Office.id).filter(
            Office.id == office_id, Office.org_id == user.org_id).first()
        if owned is None:
            raise HTTPException(404, "Office not found")
        rows = _touching_office(
            q.filter(or_(
                ChangeRequest.office_id == office_id,
                ChangeRequest.office_ids.isnot(None),
            )).all(),
            office_id,
        )
        total = len(rows)
        page = rows[offset:offset + limit]
    else:
        total = q.order_by(None).count()
        page = q.offset(offset).limit(limit).all()

    people = [r.submitted_by for r in page] + [r.processed_by for r in page]
    names = _user_labels(db, user.org_id, people)
    refs = _office_refs(db, user.org_id, page)
    ages_ctx = _ages_context(db, user.org_id, page, None)
    engine_ids = engine_user.engine_ids(db, user.org_id)
    schedule_ends = _schedule_ends(db, user.org_id, page)
    return {"total": total, "events": [
        _event(cr, names, refs, None, ages_ctx, engine_ids=engine_ids,
               schedule_ends=schedule_ends) for cr in page]}
