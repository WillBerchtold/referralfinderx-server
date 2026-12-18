"""The sealed-ship guard: no clinic-facing answer anywhere carries a sealed
word or a source address.

The rule: a clinic caller -- every clinic role, card visitors included --
sees a value plus at most one note naming the "ReferralFinderX data hygiene
engine" and a date. Never the name of a tool or model that checked the data
(SEALED_WORDS below), a trial or batch name (`trial-`, `seed-`, `batch`),
the words "harvest" or "pipeline", or a source page address or quote from
provenance, tag origins or citations. A person's NPI may still read
"matched in the national NPI registry" with its date, but the citation's
host is dropped.

Checking routes one at a time can miss a leak (a change-request action that
answers an engine fill's raw `_provenance`, for example). So this module
builds ONE fixture that holds every kind of
sealed row the engine writes, then walks EVERY route the live FastAPI app
serves -- generated from `app.routes` with route_audit.py's own walker, so a
route added next month is covered without anyone remembering it -- as each
clinic role, and scans each answer's raw body for the sealed words and for
every source address the fixture planted. A route can only be left out by
naming it in SKIPPED_GUARDS (by its guard) with a reason.

Every GET must answer 200 and every write
2xx, except the documented GET_NOT_200 and WRITE_NOT_2XX entries, so the
scan reads real success answers; and a second scan (`stray_urls`) fails any
web or email address outside the listed value fields (ALLOWED_URL_FIELDS),
so a source column the fixture never planted is caught as well.

The scan reads the raw body, keys included, case-insensitively. The words
are matched on word boundaries, so an identifier such as the change type
`harvest_apply` (a code the client maps, never a label) or a key such as
`batch_id` does not count -- the sentence "harvest pipeline" does.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from route_audit import _FRAMEWORK_MODULES, _endpoint_routes, _guard_for

from app import ticket_flow
from app.db import get_db
from app.main import app
from app.models import (
    AgeRange,
    ChangeRequest,
    ContactLine,
    DirectoryGroup,
    DirectorySource,
    Facility,
    FacilityTag,
    GroupAlias,
    GroupTag,
    InsurancePlan,
    InsuranceStatusSource,
    Notification,
    OfficeProvider,
    OfficeTag,
    PersonalNote,
    Practice,
    PracticeTag,
    Provider,
    ProviderAffiliation,
    ProviderLicense,
    ProviderTag,
    Role,
    SavedFilter,
    Specialty,
    Subspecialty,
    SupportTicket,
    Tag,
    Team,
    TeamMember,
    TicketRoute,
    Town,
    UsageEvent,
    User,
)
from app.snapshots import create_snapshot

from ._specialty_links import turn_on_specialty_links
from .conftest import _seed_tenant, auth_headers

MARKER = "ORGS-MARKER"
VISITOR_EMAIL = "card-visitor@example.org"
ROLE_EMAILS = {
    "lite": "lite@example.org",
    "staff": "staff@example.org",       # Basic
    "steward": "steward@example.org",   # Advanced
    "owner": "owner@example.org",       # the clinic's Master
    "visitor": VISITOR_EMAIL,           # an invited guest: Lite, with an expiry
}
ROLE_FLOOR = {"lite": Role.lite, "staff": Role.staff, "steward": Role.steward, "owner": Role.owner,
              "visitor": Role.lite}
_RANK = {Role.lite: 0, Role.staff: 1, Role.steward: 2, Role.owner: 3}

# Every word the sealed ship keeps from a clinic reader.
SEALED_WORDS = re.compile(
    r"\b(?:recorder-needle|collector-needle|checker-needle|tool-needle-one|tool-needle-two|tool-needle-three"
    r"|reviewer-needle|harvest|pipeline|batch)\b"
    r"|checkfile-needle|trial-|seed-",
    re.IGNORECASE,
)

# One source address per kind of row that stores one. Distinct hosts, so a
# leak names the table it came from. None of them is any office's own value
# (website, bio page): those are values, not sources, and may be read.
SOURCE_TABLES = (
    "provenance", "office-tag", "facility-tag", "practice-tag", "group-tag", "provider-tag",
    "contact-line", "office-provider", "provider-license", "provider-affiliation", "group-alias",
    "age-range", "provider-age-range", "insurance-source", "npi-source",
)
SOURCE_URLS = {t: f"https://{t}.source-page.example/p/{t}" for t in SOURCE_TABLES}
SOURCE_HOSTS = {t: f"{t}.source-page.example" for t in SOURCE_TABLES}
REGISTRY_URL = "https://npiregistry.cms.hhs.gov/api/?number=9234567893"
REGISTRY_HOST = "npiregistry.cms.hhs.gov"
# Quotes and page titles the engine stores beside a source.
QUOTE_NEEDLES = ("QUOTE-NEEDLE-INSURANCE", "TITLE-NEEDLE-SOURCE")

ENGINE = "ReferralFinderX data hygiene engine"
SEALED_SUMMARY = (
    "Applied 16 Sep 2026 from the harvest pipeline (collected by Collector-Needle, checked by Checker-Needle "
    "and a Reviewer-Needle pass; recorded by Recorder-Needle with Tool-Needle-One, Tool-Needle-Two and "
    "Tool-Needle-Three, trial-100, seed-007, "
    "batch b-12) from " + SOURCE_URLS["provenance"] + ". Not a user-submitted request."
)
PROVENANCE = {
    "collector": ["Collector-Needle", "Tool-Needle-One"], "checker": ["Checker-Needle", "Reviewer-Needle"], "trial": "trial-100",
    "batch": "batch-12", "seed": "seed-007", "pipeline": "harvest pipeline", "tools": ["Tool-Needle-Two", "Tool-Needle-Three"],
    "sample_index": 233, "applied_by": "Recorder-Needle", "applied_on": "16 Sep 2026",
    "fields": {"fax": {"source_url": SOURCE_URLS["provenance"], "source_title": "TITLE-NEEDLE-SOURCE",
                       "check_source": "checkfile-needle-230-239.json"}},
}


def leaks(text: str) -> list[str]:
    """Every sealed word, source host or quote in `text`."""
    found = sorted({m.group(0).lower() for m in SEALED_WORDS.finditer(text)})
    low = text.lower()
    found += [h for h in SOURCE_HOSTS.values() if h in low]
    if REGISTRY_HOST in low:
        found.append(REGISTRY_HOST)
    found += [q for q in QUOTE_NEEDLES if q.lower() in low]
    return found


# ─── Any URL at all ──────────────────────────────────────────────────────────
#
# `leaks` looks for the fixture's own source hosts, so a source column the
# fixture never planted would pass it. This second scan reads every string in
# a clinic answer and finds any web address -- with a scheme, `www.`, a bare
# host with a path ("plan-directory.example.org/find-a-doctor"), or a bare host on a common
# top-level domain -- and any email address, and fails unless it sits in one
# of the value fields below. Keys are the JSON key holding the string (a
# history change row is read under its `field`), or the CSV column.

# The only fields a clinic answer may carry an address in: values the clinic
# reads and uses, never where a value came from.
ALLOWED_URL_FIELDS = {
    "website": "an office's, site's or group's own website (a value the clinic opens)",
    "bio_url": "a person's own bio page on their practice's site (a value)",
    "email": "an account's own email address (Users, Me): who the account is",
    "user_email": "the account an event belongs to, on the clinic Master's Logs and its CSV export",
}
# Answers that are not text (none today).
URL_SCAN_SKIPPED: dict = {}

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL = re.compile(
    r"(?:https?://|www\.)[^\s\"'<>]+"
    r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,24}/[^\s\"'<>]*"
    r"|\b(?:[a-z0-9-]+\.)+(?:com|org|net|gov|edu|us|io|co|info|biz|health|care|clinic|hospital|doctor"
    r"|example|test|uk|ca|app|dev|ai|me)\b",
    re.IGNORECASE,
)
_CHANGE_VALUE_KEYS = ("before", "after", "current", "old", "new", "value")


def _addresses(node, key: str = "", out: list | None = None) -> list[tuple[str, str]]:
    """(key, address) for every web or email address in a decoded answer."""
    out = [] if out is None else out
    if isinstance(node, dict):
        field = node.get("field") if isinstance(node.get("field"), str) else None
        for k, v in node.items():
            _addresses(v, field if field and k in _CHANGE_VALUE_KEYS else str(k), out)
    elif isinstance(node, list):
        for v in node:
            _addresses(v, key, out)
    elif isinstance(node, str):
        rest = _EMAIL.sub(lambda m: out.append((key, m.group(0))) or " ", node)
        out.extend((key, m.group(0)) for m in _URL.finditer(rest))
    return out


def stray_urls(method: str, path: str, resp) -> list[str]:
    """Every address in the answer outside an allowed value field."""
    if (method, path) in URL_SCAN_SKIPPED or not resp.content:
        return []
    ctype = resp.headers.get("content-type", "")
    if "csv" in ctype:
        rows = list(csv.reader(io.StringIO(resp.text)))
        found = [a for row in rows[1:] for col, cell in zip(rows[0], row) for a in _addresses(cell, col)]
    else:
        try:
            decoded = resp.json()
        except (ValueError, json.JSONDecodeError):
            decoded = resp.text  # read as one string: any address in it is stray
        found = _addresses(decoded)
    allowed = set(ALLOWED_URL_FIELDS)
    return [f"{key}={value}" for key, value in found if key not in allowed]


def _body_text(resp) -> str:
    try:
        return resp.content.decode("utf-8", errors="replace")
    except Exception:  # pragma: no cover -- content is always bytes
        return str(resp.content)


# ─── The fixture ─────────────────────────────────────────────────────────────


def _build_world(db, seeded) -> dict:
    """One organization, granted the widened search, holding every kind of sealed row."""
    org = seeded["org"]
    turn_on_specialty_links(org)
    db.flush()
    users = dict(seeded["users"])
    visitor = User(org_id=org.id, username="card-visitor", email=VISITOR_EMAIL, auth_email=VISITOR_EMAIL,
                   role=Role.lite, analytics_excluded=True, display_name="Demo visitor",
                   expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
    db.add(visitor)
    db.flush()
    bundle = _seed_tenant(db, org, users, MARKER)
    office = bundle["office"]
    now = datetime.now(timezone.utc)

    # The directory around the engine-applied office.
    town = Town(org_id=org.id, name=f"{MARKER} Town", state="WI")
    db.add(town)
    db.flush()
    group = DirectoryGroup(org_id=org.id, name=f"{MARKER} Health System", website="https://group-own.example")
    db.add(group)
    db.flush()
    facility = Facility(org_id=org.id, group_id=group.id, name=f"{MARKER} Building",
                        address_line="1 Sample Way", town_id=town.id, state="WI")
    practice = Practice(org_id=org.id, group_id=group.id, name=f"{MARKER} Practice",
                        specialty_id=bundle["specialty"].id)
    db.add_all([facility, practice])
    db.flush()
    office.group_id, office.practice_id, office.facility_id, office.town_id = (
        group.id, practice.id, facility.id, town.id)
    office.verified_at = now
    office.verified_by_id = None  # set by the engine, the same day as its fill
    # The street the record page reads.
    office.address_line = "1 Sample Way"
    # The map on and a point on the office, so GET /offices/points answers 200 here and is scanned like every
    # other read (it is 404 with the map off).
    org.map_view = True
    office.lat, office.lon = 40.016008, -82.961863
    provider = Provider(org_id=org.id, full_name=f"{MARKER} Ana Probe, MD", first_name="Ana",
                        last_name="Probe", credentials="MD", specialty_id=bundle["specialty"].id,
                        npi="9234567893", npi_matched_at=now, bio_url="https://bio-own.example/ana")
    other = Provider(org_id=org.id, full_name=f"{MARKER} Ben Probe, DO", first_name="Ben",
                     last_name="Probe", credentials="DO", npi="1234567894", npi_matched_at=now)
    db.add_all([provider, other])
    db.flush()

    oc = "official-site"
    tags = [Tag(org_id=org.id, tag_type="service", name=f"{MARKER} Service {i}") for i in range(5)]
    db.add_all(tags)
    db.flush()
    db.add_all([
        OfficeTag(org_id=org.id, office_id=office.id, tag_id=tags[0].id,
                  source_url=SOURCE_URLS["office-tag"], source_class=oc),
        FacilityTag(org_id=org.id, facility_id=facility.id, tag_id=tags[1].id,
                    source_url=SOURCE_URLS["facility-tag"], source_class=oc),
        PracticeTag(org_id=org.id, practice_id=practice.id, tag_id=tags[2].id,
                    source_url=SOURCE_URLS["practice-tag"], source_class=oc),
        GroupTag(org_id=org.id, group_id=group.id, tag_id=tags[3].id,
                 source_url=SOURCE_URLS["group-tag"], source_class=oc),
        ProviderTag(org_id=org.id, provider_id=provider.id, tag_id=tags[4].id,
                    source_url=SOURCE_URLS["provider-tag"], source_class=oc),
        ContactLine(org_id=org.id, office_id=office.id, label="Referrals", phone="262-555-0110",
                    fax="262-555-0111", source_url=SOURCE_URLS["contact-line"], source_class=oc),
        OfficeProvider(org_id=org.id, office_id=office.id, provider_id=provider.id,
                       source_url=SOURCE_URLS["office-provider"], source_class=oc),
        OfficeProvider(org_id=org.id, office_id=office.id, provider_id=other.id),
        ProviderLicense(org_id=org.id, provider_id=provider.id, state="WI", number="MD-0001",
                        status="active", source_url=SOURCE_URLS["provider-license"], source_class="government"),
        ProviderAffiliation(org_id=org.id, provider_id=provider.id, kind="health_system", group_id=group.id,
                            name=f"{MARKER} Health System", source_url=SOURCE_URLS["provider-affiliation"],
                            source_class=oc),
        GroupAlias(org_id=org.id, group_id=group.id, alias=f"{MARKER} Former Name", kind="former_name",
                   source_url=SOURCE_URLS["group-alias"]),
        AgeRange(org_id=org.id, office_id=office.id, min_age_months=0, under_age_months=216,
                 source_url=SOURCE_URLS["age-range"], source_class=oc),
        AgeRange(org_id=org.id, provider_id=provider.id, min_age_months=0, under_age_months=216,
                 source_url=SOURCE_URLS["provider-age-range"], source_class=oc),
        # The person's NPI from the national registry ("matched in the
        # national NPI registry" and a date may show, the host may not) and
        # a second person's from an ordinary page.
        DirectorySource(org_id=org.id, provider_id=provider.id, field="npi", value="9234567893",
                        source_url=REGISTRY_URL, source_class="government", retrieved_at=now,
                        source_title="TITLE-NEEDLE-SOURCE"),
        DirectorySource(org_id=org.id, provider_id=other.id, field="npi", value="1234567894",
                        source_url=SOURCE_URLS["npi-source"], source_class=oc, retrieved_at=now),
        InsuranceStatusSource(org_id=org.id, office_id=office.id, plan_id=bundle["plan"].id,
                              source_class=oc, source_url=SOURCE_URLS["insurance-source"],
                              quote="QUOTE-NEEDLE-INSURANCE accepted here", fetched_at=now,
                              batch_id="batch-12 seed-007"),
    ])

    # The engine's own history rows: a fill whose stored payload and summary
    # carry every sealed word and the source page, and an ages seed.
    harvest = ChangeRequest(
        org_id=org.id, submitted_by=None, change_type="harvest_apply", office_id=office.id,
        payload={"fax": "262-555-0101", "address_line": "12 Example Street",
                 "website": "https://office-own.example/", "_provenance": PROVENANCE},
        changes_summary=SEALED_SUMMARY, status="Applied", processed_by=None, processed_at=now,
    )
    seed = ChangeRequest(
        org_id=org.id, submitted_by=None, change_type="clinic_seed", office_id=office.id,
        payload={"age_ranges": [{"min_age_months": 0, "under_age_months": 216}]},
        changes_summary="Ages set from this office's notes", status="Applied", processed_by=None,
        processed_at=now,
    )
    # A second fill whose summary names a bare page (no scheme, no www.) and
    # a seed batch: two shapes a plain word list would let through.
    bare = ChangeRequest(
        org_id=org.id, submitted_by=None, change_type="harvest_apply", office_id=office.id,
        payload={"fax": "262-555-0102"},
        changes_summary=f"Applied 16 Sep 2026 from seed-007 (sample 233), {SOURCE_HOSTS['provenance']}/find-a-doctor.",
        status="Applied", processed_by=None, processed_at=now,
    )
    db.add_all([harvest, seed, bare])
    db.flush()

    team = Team(org_id=org.id, kind="team", name=f"{MARKER} Referrals", description="", ceiling="staff")
    db.add(team)
    db.flush()
    # Once a clinic has teams, a Basic or Advanced account on none acts as
    # Lite; each sits on a team at its own ceiling so it reads as itself.
    advanced = Team(org_id=org.id, kind="team", name=f"{MARKER} Stewards", description="", ceiling="steward")
    db.add(advanced)
    db.flush()
    db.add(TeamMember(org_id=org.id, team_id=team.id, user_id=users["staff"].id, team_kind="team"))
    db.add(TeamMember(org_id=org.id, team_id=advanced.id, user_id=users["steward"].id, team_kind="team"))
    db.add(TicketRoute(org_id=org.id, category="question", team_id=team.id))

    # Each caller's own private rows, so the per-user routes have a row to act on.
    own = {}
    for role, user in {**users, "visitor": visitor}.items():
        note = PersonalNote(user_id=user.id, office_id=office.id, text=f"{MARKER} {role} note")
        saved = SavedFilter(user_id=user.id, name=f"{MARKER} {role} filter", filters={"specialty": "x"})
        notice = Notification(user_id=user.id, type="change_request.approved",
                              payload={"summary": f"{MARKER} {role} notification"})
        ticket = SupportTicket(org_id=org.id, user_id=user.id, category="question",
                               subject=f"{MARKER} {role} question", status="open")
        db.add_all([note, saved, notice, ticket])
        db.flush()
        own[role] = {"note_id": note.id, "saved_filter_id": saved.id, "notification_id": notice.id,
                     "ticket_id": ticket.id}
    # The engine-side events a clinic Master's Logs tab lists: the ages seed's
    # run record and a card claim (the demo-card redeem's own shape).
    db.add(UsageEvent(org_id=org.id, user_id=None, event_type="ages.seeded",
                      details={"considered": 3, "written": 1, "nudges": 1}))
    db.add(UsageEvent(org_id=org.id, user_id=visitor.id, event_type="demo_member.created",
                      details={"by": "demo_cards.redeem", "username": "card-visitor",
                               "batch_id": "6f1d2c1e-0000-4000-8000-000000000001", "card_no": 1}))
    db.flush()
    # Catalog rows nothing uses, for the walk's deletes and merges to succeed
    # on (a delete of the in-use rows is refused by design: PLAN_IN_USE etc.).
    spare_plan = InsurancePlan(org_id=org.id, name=f"{MARKER} Spare Plan")
    # A plan is added from the insurer x line reference, so the walk's add needs one reference line to name.
    from app.models import InsuranceNode
    db.add(InsuranceNode(id="probe-insurer", parent_id=None, level="insurer", insurer="Probe Insurer", line=None,
                         name="Probe Insurer", kind="carrier", states=["WI"]))
    db.flush()
    db.add(InsuranceNode(id="probe-insurer.commercial", parent_id="probe-insurer", level="line",
                         insurer="Probe Insurer", line="Commercial", name="Probe Insurer \u2014 Commercial",
                         kind="carrier", states=["WI"]))
    db.add_all([
        spare_plan,
        Specialty(org_id=org.id, name=f"{MARKER} Merge Specialty"),
        Specialty(org_id=org.id, name=f"{MARKER} Spare Specialty"),
        Subspecialty(org_id=org.id, name=f"{MARKER} Merge Subspecialty"),
        Subspecialty(org_id=org.id, name=f"{MARKER} Spare Subspecialty"),
    ])
    # A team with no members, for the Master's archive.
    spare_team = Team(org_id=org.id, kind="team", name=f"{MARKER} Spare", description="", ceiling="staff")
    db.add(spare_team)
    # One area of the clinic's own, for /catalog/areas/{area_id}.
    from app.models import Region
    area = Region(org_id=org.id, name=f"{MARKER} Area")
    db.add(area)
    db.flush()
    # A snapshot taken now, so its payload holds every engine row above.
    snapshot = create_snapshot(db, org.id, "remove_insurance_plan", f"{MARKER} late snapshot", users["owner"].id)
    db.commit()

    return {
        "snapshot": snapshot,
        "org": org, "users": {**users, "visitor": visitor}, "bundle": bundle, "office": office,
        "group": group, "facility": facility, "practice": practice, "provider": provider, "other": other,
        "harvest": harvest, "seed": seed, "pending": bundle["pending_request"],
        "decided": bundle["decided_request"], "team": team, "advanced": advanced, "own": own,
        "spare_plan": spare_plan, "spare_team": spare_team, "area": area,
    }


@pytest.fixture()
def client(monkeypatch, db_session, seeded):
    """The shared app, with the database session overridden for the walk."""

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.clear()


@pytest.fixture()
def world(client, db_session, seeded):
    return _build_world(db_session, seeded)


# ─── The live route table ────────────────────────────────────────────────────

# Routes no clinic caller can reach, by their guard, and why each is outside
# this rule. Anything with another guard is walked.
SKIPPED_GUARDS = {
    "": "Unauthenticated by design (route_audit.UNAUTHENTICATED_ALLOWLIST): no clinic session; fixed "
        "shapes that read no directory row (test_every_unauthenticated_route_is_allow_listed checks).",
    "require_provider_identity": "Using a setup link (POST /auth/oidc/link): a caller with no account here yet; "
        "answers only the linked username or a fixed refusal, and reads no directory row "
        "(tests/test_oidc_accounts.py).",
}


def _floor(guard: str):
    m = re.fullmatch(r"require_role\((\w+)\)", guard)
    if m:
        return Role(m.group(1))
    if guard in ("require_verified_user", "get_current_user"):
        return Role.lite
    return None


def clinic_routes() -> list[tuple[str, str, Role]]:
    """(method, path, lowest role) for every route a clinic caller can reach,
    read from the live app; every other route's guard must be in SKIPPED_GUARDS."""
    out, unknown = [], []
    for route in _endpoint_routes(app.routes):
        if route.endpoint.__module__.rsplit(".", 1)[-1] in _FRAMEWORK_MODULES:
            continue
        guard = _guard_for(route)
        floor = _floor(guard)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            if floor is not None:
                out.append((method, route.path, floor))
            elif guard not in SKIPPED_GUARDS:
                unknown.append((method, route.path, guard))
    assert not unknown, f"routes with a guard this walk does not know (add a reason or walk them): {unknown}"
    return sorted(out)


def _may_call(role: str, floor: Role) -> bool:
    return _RANK[ROLE_FLOOR[role]] >= _RANK[floor]


_PARAM = re.compile(r"\{([a-z_]+)\}")


def _path_values(w: dict, role: str) -> dict:
    b = w["bundle"]
    own = w["own"][role]
    return {
        "office_id": w["office"].id, "request_id": w["harvest"].id, "group_id": w["group"].id,
        "facility_id": w["facility"].id, "provider_id": w["provider"].id, "note_id": own["note_id"],
        "notification_id": own["notification_id"], "saved_filter_id": own["saved_filter_id"],
        "snapshot_id": w["snapshot"].id, "ticket_id": own["ticket_id"],
        "team_id": (w["advanced"] if role == "steward" else w["team"]).id, "user_id": w["users"]["staff"].id, "column_id": b["column"].id,
        "plan_id": b["plan"].id, "mapping_id": b["location"].id,
        "value": b["specialty"].name,
        "area_id": w["area"].id,
    }


def _fill(path: str, values: dict) -> str:
    missing = [p for p in _PARAM.findall(path) if p not in values]
    assert not missing, f"{path}: no fixture value for {missing} -- add one to _path_values"
    return _PARAM.sub(lambda m: str(values[m.group(1)]), path)


def _query(w: dict, method: str, path: str) -> dict:
    b = w["bundle"]
    return {
        ("GET", "/offices"): {"include_closed": "true"},
        ("GET", "/offices/groups"): {"include_closed": "true"},
        ("GET", "/offices/similar"): {"name": w["office"].provider_name},
        ("GET", "/change-requests"): {"status": "all"},
        ("GET", "/tickets"): {"view": "raised"},
        ("GET", "/directory/layer-matches"): {"specialty": b["specialty"].name},
        ("GET", "/vocabulary/suggest"): {"kind": "tag", "q": "card"},
        ("GET", "/vocabulary/standard"): {"kind": "specialty", "value": "Cardio"},
        ("GET", "/teams/{team_id}/ceiling-preview"): {"ceiling": "lite"},
    }.get((method, path), {})


def _body(w: dict, method: str, path: str):
    office = w["office"].id
    return {
        ("POST", "/catalog/custom-columns"): {"name": "Probe Column"},
        # Add from the list by id; PATCH hides (a rename answers 410).
        ("POST", "/catalog/insurance-plans"): {"ref_id": "probe-insurer.commercial"},
        ("POST", "/catalog/areas"): {"name": "Probe Area", "towns": []},
        ("PATCH", "/catalog/insurance-plans/{plan_id}"): {"hidden": True},
        # The names form, which staff may send too, so its answer is scanned for staff, steward and owner; the
        # text form's answer is the same shape less `names`.
        ("POST", "/requests/addition"): {"kind": "specialty",
                                         "names": [{"name": "Example Health", "list": "specialty"}]},
        ("POST", "/change-requests"): {"change_type": "update", "office_id": office,
                                       "payload": {"phone": "262-555-0142"}},
        ("POST", "/change-requests/{request_id}/approve"): {},
        ("POST", "/change-requests/{request_id}/reject"): {"reason": "probe"},
        ("PATCH", "/me"): {},
        ("POST", "/notes/{office_id}"): {"text": "probe note"},
        ("PATCH", "/notes/item/{note_id}"): {"text": "probe note edited"},
        ("POST", "/notifications/dismiss-many"): {"ids": []},
        ("POST", "/offices"): {"provider_name": "Probe Office", "specialty": "Cardiology"},
        ("PATCH", "/offices/{office_id}"): {"phone": "262-555-0143"},
        ("POST", "/saved-filters"): {"name": "probe", "filters": {}},
        ("PATCH", "/saved-filters/{saved_filter_id}"): {"name": "probe renamed"},
        # Catalog adds and renames take standard names.
        ("POST", "/specialties"): {"value": "Sleep Medicine"},
        ("PATCH", "/specialties/rename"): {"old_value": "Sleep Medicine", "new_value": "Dermatology"},
        ("POST", "/specialties/merge"): {"source_values": [f"{MARKER} Merge Specialty"],
                                         "target_value": w["bundle"]["specialty"].name},
        ("POST", "/subspecialties"): {"value": "Breast Surgery"},
        ("PATCH", "/subspecialties/rename"): {"old_value": "Breast Surgery",
                                              "new_value": "Electrophysiology"},
        ("POST", "/subspecialties/merge"): {"source_values": [f"{MARKER} Merge Subspecialty"],
                                            "target_value": w["bundle"]["subspecialty"].name},
        # Keys from the shared standard list.
        ("POST", "/vocabulary/library/add"): {"keys": ["specialty:gastroenterology", "service:physical-therapy"]},
        ("POST", "/teams"): {"name": "Probe Team", "ceiling": "staff"},
        ("PUT", "/ticket-routes"): {"question": w["team"].id},
        ("PUT", "/map/switch"): {"on": True},
        ("PUT", "/offices/{office_id}/place"): {"lat": 43.07, "lon": -89.4},
        ("POST", "/tickets"): {"category": "question", "subject": "probe", "body": "probe"},
        ("POST", "/tickets/{ticket_id}/messages"): {"body": "probe"},
        ("POST", "/tickets/{ticket_id}/assign"): {"user_id": w["users"]["staff"].id},
        ("POST", "/tickets/{ticket_id}/move"): {"team_id": w["advanced"].id},
        ("POST", "/tickets/{ticket_id}/send-to-triage"): {"reason": "needs_master_decision"},
        ("POST", "/tickets/{ticket_id}/resolve"): {"reply": "probe"},
        ("POST", "/tickets/{ticket_id}/category"): {"category": "question"},
        ("POST", "/users"): {"username": "probe-user", "role": "staff", "display_name": "Probe User",
                             "team_ids": [w["team"].id]},
        # A Master's spreadsheet: the preview and the load answer the same shape.
        **{("POST", f"/list-import/{step}"): {"columns": ["name", "specialty", "town", "state", "phone"],
                                               "rows": [["Probe Example Office", "Cardiology", "Twin Lakes", "WI",
                                                         "262-555-0144"]]}
           for step in ("preview", "apply")},
    }.get((method, path), {})


# Writes that remove or replace the rows later calls act on: walked last --
# signing a person out before deleting them, then the deletes and the restore.
_LAST = ("DELETE", "/snapshots/{snapshot_id}/restore")


def _write_order(item):
    method, path, _floor_ = item
    if path.endswith("/sign-out-everywhere"):
        rank = 1
    elif any(k == method or k in path for k in _LAST):
        rank = 2
    else:
        rank = 0
    return (rank, path, method)


# Each write that moves a row's state acts on a row of its own, so the order
# of the walk never turns a success into a refusal (a ticket resolved before
# it is withdrawn, a request decided before it is withdrawn, a person deleted
# before being signed out).
_TICKET_ACTIONS = ("take", "release", "assign", "move", "send-to-triage", "withdraw")


def _prepare_writes(db, w: dict, role: str) -> dict:
    """{(method, path): path values, plus "_body" where the body differs}
    for `role`'s write walk: a filed ticket per ticket action (a system
    ticket in a queue the caller works -- the Stewards queue for the
    Advanced account, Referrals otherwise; the withdraw one raised by the
    caller; the release one already held), a person-made pending request
    per request action (the engine fill's own actions are
    test_an_engine_change_request_is_not_actionable's), and catalog rows and
    a team nothing depends on for the deletes and the archive."""
    users, org_id, office = w["users"], w["org"].id, w["office"]
    me = users[role]
    over: dict = {}
    if role != "visitor":
        queue = w["advanced"] if role == "steward" else w["team"]
        tickets = {}
        for action in _TICKET_ACTIONS:
            raiser = me if action == "withdraw" else None
            tickets[action] = ticket_flow.file_ticket(
                db, org_id=org_id, raiser=raiser, category="question", body=f"{MARKER} {action} probe",
                subject=f"{MARKER} {action} probe", system_name=None if raiser else f"{MARKER} probe",
                team_id=queue.id)
        db.flush()
        holder = me if role in ("staff", "steward", "owner") else users["staff"]
        ticket_flow.take(db, holder, tickets["release"].id)
        for action, ticket in tickets.items():
            over[("POST", f"/tickets/{{ticket_id}}/{action}")] = {"ticket_id": ticket.id}
        if role == "steward":
            # The Advanced account assigns within its own queue and moves out of it.
            over[("POST", "/tickets/{ticket_id}/assign")]["_body"] = {"user_id": me.id}
            over[("POST", "/tickets/{ticket_id}/move")]["_body"] = {"team_id": w["team"].id}

        def pending(submitter) -> str:
            row = ChangeRequest(org_id=org_id, submitted_by=submitter.id, change_type="update",
                                office_id=office.id, payload={"phone": "262-555-0144"},
                                changes_summary=f"{MARKER} probe", status="Pending")
            db.add(row)
            db.flush()
            return row.id

        for action, submitter in (("approve", users["staff"]), ("reject", users["staff"]), ("withdraw", me)):
            over[("POST", f"/change-requests/{{request_id}}/{action}")] = {"request_id": pending(submitter)}
        # An office of the walk's clinic with a closing day, so a steward's and a Master's cancel
        # (DELETE /offices/{office_id}/scheduled-closure) succeeds and its answer (204, no body) is scanned like
        # every other write.
        from app.models import Office, OfficeScheduledClosure
        closing = Office(org_id=org_id, provider_name=f"{MARKER} Closing probe", specialty="Cardiology")
        db.add(closing)
        db.flush()
        db.add(OfficeScheduledClosure(office_id=closing.id, org_id=org_id,
                                      effective_on=datetime.now(timezone.utc).date() + timedelta(days=30)))
        over[("DELETE", "/offices/{office_id}/scheduled-closure")] = {"office_id": closing.id}
    over[("DELETE", "/specialties/{value}")] = {"value": f"{MARKER} Spare Specialty"}
    over[("DELETE", "/subspecialties/{value}")] = {"value": f"{MARKER} Spare Subspecialty"}
    over[("POST", "/teams/{team_id}/archive")] = {"team_id": w["spare_team"].id}
    for method in ("PUT", "DELETE"):
        over[(method, "/teams/{team_id}/members/{user_id}")] = {"team_id": w["advanced"].id}
    db.commit()
    return over


def _walk(client, w, role: str, methods: set[str], overrides: dict | None = None) -> tuple[list, dict]:
    headers = auth_headers(ROLE_EMAILS[role])
    base = _path_values(w, role)
    found, statuses = [], {}
    rows = [r for r in clinic_routes() if r[0] in methods and _may_call(role, r[2])]
    for method, path, _ in sorted(rows, key=_write_order):
        extra = dict((overrides or {}).get((method, path), {}))
        body = extra.pop("_body", None) or _body(w, method, path)
        values = {**base, **extra}
        resp = client.request(method, _fill(path, values), headers=headers,
                              params=_query(w, method, path),
                              json=None if method in ("GET", "DELETE") else body)
        statuses[(method, path)] = resp.status_code
        hits = leaks(_body_text(resp)) + stray_urls(method, path, resp)
        if hits:
            found.append((role, method, path, resp.status_code, hits))
    return found, statuses


CLINIC_ROLES = ("lite", "staff", "steward", "owner", "visitor")

# GET routes that may answer something other than 200 for a role, and why.
# Everything else must answer 200, so the scan is of a real read with real ids.
# (The log export is a POST, walked with the writes below.)
GET_NOT_200 = {
    ("lite", "/teams/{team_id}/members"): "A Lite account on no team reads no team's members (404).",
    ("visitor", "/teams/{team_id}/members"): "A guest on no team reads no team's members (404).",
}


# ─── The guard ───────────────────────────────────────────────────────────────


def test_the_walk_covers_every_route_a_clinic_caller_can_reach(client):
    routes = clinic_routes()
    reads = {(m, p) for m, p, _ in routes if m == "GET"}
    assert ("GET", "/offices/{office_id}/history") in reads
    assert ("GET", "/directory/people/{provider_id}") in reads
    actions = {(m, p) for m, p, _ in routes}
    for action in ("withdraw", "approve", "reject"):
        assert ("POST", f"/change-requests/{{request_id}}/{action}") in actions
    # The walk's size is the app's, not a hand count; the floor sits a little under it.
    assert len(routes) >= 110


def test_every_unauthenticated_route_is_allow_listed():
    from route_audit import UNAUTHENTICATED_ALLOWLIST
    for route in _endpoint_routes(app.routes):
        if route.endpoint.__module__.rsplit(".", 1)[-1] in _FRAMEWORK_MODULES:
            continue
        if _guard_for(route) == "":
            for method in route.methods - {"HEAD", "OPTIONS"}:
                assert (method, route.path) in UNAUTHENTICATED_ALLOWLIST, (method, route.path)


@pytest.mark.parametrize("role", CLINIC_ROLES)
def test_no_clinic_read_carries_a_sealed_word_or_a_source(client, world, role):
    found, statuses = _walk(client, world, role, {"GET"})
    assert found == [], "sealed words or sources in clinic reads:\n" + "\n".join(map(str, found))
    wrong = {k: v for k, v in statuses.items()
             if v != 200 and (role, k[1]) not in GET_NOT_200}
    assert wrong == {}, f"{role}: reads that did not answer 200, so prove nothing: {wrong}"


def _extra_reads(w: dict) -> list[tuple[str, dict]]:
    """The same reads again with the filters that put the engine's rows
    first: the changelog narrowed to engine fills, the office list searched
    for the engine-applied office, the directory searched by its specialty."""
    b = w["bundle"]
    return [
        ("/history", {"change_type": "harvest_apply"}),
        ("/history", {"change_type": "clinic_seed"}),
        (f"/offices/{w['office'].id}/history", {"limit": 50}),
        ("/offices", {"search": w["office"].provider_name, "include_closed": "true"}),
        ("/offices/groups", {"search": w["office"].provider_name}),
        ("/directory/search", {"specialty": b["specialty"].name}),
        ("/directory/search", {"name": w["office"].provider_name}),
        ("/directory/layer-matches", {"specialty": b["specialty"].name}),
        # The filter counts under every toggle. Counts only.
        ("/directory/filter-counts", {"new_patients": "true", "show_unknown": "false",
                                      "include_closed": "true"}),
        ("/change-requests", {"status": "Applied"}),
        # The Master's training reads (tour states).
        ("/training/tours", {}),
    ]


@pytest.mark.parametrize("role", CLINIC_ROLES)
def test_filtered_clinic_reads_carry_no_sealed_word_or_source(client, world, role):
    allowed = {(m, p) for m, p, f in clinic_routes() if m == "GET" and _may_call(role, f)}
    found, ran = [], 0
    for path, params in _extra_reads(world):
        template = re.sub(r"/\d+(?=/|$)", "/{office_id}", path)
        if ("GET", template) not in allowed:
            continue
        ran += 1
        resp = client.get(path, params=params, headers=auth_headers(ROLE_EMAILS[role]))
        assert resp.status_code == 200, (role, path, params, resp.text[:200])
        hits = leaks(resp.text) + stray_urls("GET", template, resp)
        if hits:
            found.append((role, path, params, hits))
    assert found == []
    # Every role reads the office list and the directory; a steward and up
    # read the history too.
    assert ran >= (9 if role in ("steward", "owner") else 5), ran


# Writes that may answer something other than 2xx for a role, with the exact
# status and why. Every other write must succeed, so
# its success answer is what the scan reads. Each refusal's own answer is
# scanned too. The guest account is walked for reads only (its writes are a
# Lite account's, walked as `lite`).
_NO_QUEUE = "A Lite account works no queue, so a queue ticket it did not raise is not found (404)."
_MASTER_CATEGORY = "Only a Master changes a ticket's category (403)."

WRITE_NOT_2XX: dict[tuple[str, str, str], tuple[int, str]] = {
    ("lite", "POST", "/tickets/{ticket_id}/assign"): (404, _NO_QUEUE),
    ("lite", "POST", "/tickets/{ticket_id}/move"): (404, _NO_QUEUE),
    ("lite", "POST", "/tickets/{ticket_id}/release"): (404, _NO_QUEUE),
    ("lite", "POST", "/tickets/{ticket_id}/send-to-triage"): (404, _NO_QUEUE),
    ("lite", "POST", "/tickets/{ticket_id}/take"): (404, _NO_QUEUE),
    ("lite", "POST", "/tickets/{ticket_id}/category"): (403, _MASTER_CATEGORY),
    ("staff", "POST", "/tickets/{ticket_id}/assign"):
        (403, "Only Advanced people on the team, or a Master, assign a ticket; Basic is refused."),
    ("staff", "POST", "/tickets/{ticket_id}/move"):
        (403, "Only Advanced people on the team, or a Master, move a ticket; Basic is refused."),
    ("staff", "POST", "/tickets/{ticket_id}/category"): (403, _MASTER_CATEGORY),
    ("steward", "POST", "/tickets/{ticket_id}/category"): (403, _MASTER_CATEGORY),
    ("owner", "POST", "/tickets/{ticket_id}/send-to-triage"):
        (403, "A Master moves a ticket instead of sending it to Master triage."),
    ("owner", "POST", "/users/{user_id}/mfa/reset"):
        (400, "The fixture accounts have no sign-in identity; success calls the sign-in service, which "
              "a unit walk never reaches. The answer is a fixed shape either way."),
    ("owner", "POST", "/users/{user_id}/reset-password"):
        (400, "The fixture accounts have no sign-in identity; success calls the sign-in service, which "
              "a unit walk never reaches. The answer is a fixed shape either way."),
}
# The Microsoft link start and finish answer 403 `microsoft_link_off` while MICROSOFT_LINK_ENABLED is off (its
# default, and the walk's). Their success answers carry only a random nonce (start) and the linked address
# (finish).
# A place's keep answers 409 in the walk: its office has no place whose address changed
# (tests/test_map_places_person.py walks it to success).
_PLACE_KEEP = "The walk's office has no place whose address changed (409); its success is tested on its own."
for _role in ("steward", "owner"):
    WRITE_NOT_2XX[(_role, "POST", "/offices/{office_id}/place/keep")] = (409, _PLACE_KEEP)
WRITE_ROLES = ("lite", "staff", "steward", "owner")


@pytest.mark.parametrize("role", WRITE_ROLES)
def test_no_clinic_write_answer_carries_a_sealed_word_or_a_source(client, world, db_session, role):
    found, statuses = _walk(client, world, role, {"POST", "PUT", "PATCH", "DELETE"},
                            _prepare_writes(db_session, world, role))
    assert found == [], "sealed words or sources in clinic write answers:\n" + "\n".join(map(str, found))
    assert statuses, role
    wrong = {}
    for (method, path), status in statuses.items():
        expected = WRITE_NOT_2XX.get((role, method, path))
        if expected is None and not 200 <= status < 300:
            wrong[(method, path)] = (status, "should succeed, so its success answer is scanned")
        elif expected is not None and status != expected[0]:
            wrong[(method, path)] = (status, f"documented as {expected[0]}")
    assert wrong == {}, f"{role}: writes off their documented status: {wrong}"
    stale = [k for k in WRITE_NOT_2XX if k[0] == role and (k[1], k[2]) not in statuses]
    assert stale == [], f"{role}: WRITE_NOT_2XX names routes the walk no longer makes: {stale}"


def test_the_account_create_answer_carries_nothing_sealed(client, world, db_session):
    """POST /users in a granted clinic: its answer is scanned the same way."""
    org = world["org"]
    turn_on_specialty_links(org)
    db_session.commit()
    resp = client.post("/users", headers=auth_headers(ROLE_EMAILS["owner"]),
                       json=_body(world, "POST", "/users"))
    assert 200 <= resp.status_code < 300, resp.text
    assert leaks(resp.text) == []
    assert stray_urls("POST", "/users", resp) == []


# ─── The engine-made change request's actions ────────────────────────────────


@pytest.mark.parametrize("role", ("staff", "steward", "owner"))
@pytest.mark.parametrize("action", ("withdraw", "approve", "reject"))
@pytest.mark.parametrize("which", ("harvest", "seed"))
def test_an_engine_change_request_is_not_actionable(client, world, db_session, role, action, which):
    """An engine fill (and every other never-reviewed kind) answers as an
    unknown id would, for every clinic role, and stays as it was."""
    row = world[which]
    body = {"reason": "probe"} if action == "reject" else ({} if action == "approve" else None)
    resp = client.post(f"/change-requests/{row.id}/{action}", headers=auth_headers(ROLE_EMAILS[role]), json=body)
    floor = Role.staff if action == "withdraw" else Role.steward
    if _RANK[ROLE_FLOOR[role]] < _RANK[floor]:
        assert resp.status_code == 403, resp.text
    else:
        assert resp.status_code == 404, resp.text
        unknown = client.post(f"/change-requests/no-such-id/{action}", headers=auth_headers(ROLE_EMAILS[role]),
                              json=body)
        assert resp.json() == unknown.json()
    assert leaks(resp.text) == []
    db_session.expire_all()
    stored = db_session.get(ChangeRequest, row.id)
    assert stored.status == "Applied"
    assert stored.processed_by is None


def test_a_direct_edit_is_not_actionable_either(client, world, db_session):
    office = world["office"]
    row = ChangeRequest(org_id=office.org_id, submitted_by=world["users"]["steward"].id,
                        change_type="direct_edit", office_id=office.id, payload={"phone": "262-555-0177"},
                        changes_summary="Edited directly", status="Applied",
                        processed_by=world["users"]["steward"].id, processed_at=datetime.now(timezone.utc))
    db_session.add(row)
    db_session.commit()
    for action in ("withdraw", "approve", "reject"):
        resp = client.post(f"/change-requests/{row.id}/{action}", headers=auth_headers(ROLE_EMAILS["steward"]),
                           json={} if action != "withdraw" else None)
        assert resp.status_code == 404, (action, resp.text)


@pytest.mark.parametrize("which", ("pending", "decided"))
@pytest.mark.parametrize("action", ("withdraw", "approve", "reject"))
def test_a_person_made_request_still_answers_without_sources(client, world, which, action):
    """A request a person filed is still actionable (or an idempotent no-op
    once decided); its answer carries no check-job address or quote."""
    row = world[which]
    who = "staff" if action == "withdraw" else "steward"
    body = {"reason": "probe"} if action == "reject" else ({} if action == "approve" else None)
    resp = client.post(f"/change-requests/{row.id}/{action}", headers=auth_headers(ROLE_EMAILS[who]), json=body)
    assert resp.status_code in (200, 403, 409), resp.text
    assert leaks(resp.text) == []


def test_a_clinic_serialized_request_never_carries_provenance(client, world, db_session):
    """Belt and braces: even a person-made row that somehow stored a
    `_provenance` block (a hand edit in the database) answers without it."""
    row = world["decided"]
    row.payload = {**(row.payload or {}), "_provenance": PROVENANCE}
    row.changes_summary = SEALED_SUMMARY
    db_session.commit()
    # The decided row's submitter is the clinic's Master; only the submitter
    # may withdraw, even as a no-op.
    for path, who in (("withdraw", "owner"), ("approve", "steward"), ("reject", "steward")):
        resp = client.post(f"/change-requests/{row.id}/{path}", headers=auth_headers(ROLE_EMAILS[who]),
                           json={"reason": "x"} if path == "reject" else ({} if path == "approve" else None))
        assert resp.status_code == 200, resp.text
        assert "_provenance" not in resp.json()["payload"]
        assert leaks(resp.text) == [], (path, leaks(resp.text))
    listed = client.get("/change-requests", params={"status": "all"}, headers=auth_headers(ROLE_EMAILS["steward"]))
    assert leaks(listed.text) == []
    db_session.expire_all()
    assert db_session.get(ChangeRequest, row.id).payload["_provenance"]["applied_by"] == "Recorder-Needle"


# ─── The directory: tags, inherited tags and the NPI citation ────────────────


@pytest.mark.parametrize("role", CLINIC_ROLES)
def test_directory_records_drop_every_source_key_for_a_clinic_caller(client, world, role):
    h = auth_headers(ROLE_EMAILS[role])
    person = client.get(f"/directory/people/{world['provider'].id}", headers=h).json()
    assert person["npi"] == "9234567893"
    assert person["npi_citation"]["registry"] is True
    assert person["npi_citation"]["retrieved_at"] is not None
    assert "host" not in person["npi_citation"]
    assert person["tags"] and all("source_url" not in t for t in person["tags"])
    other = client.get(f"/directory/people/{world['other'].id}", headers=h).json()
    assert other["npi_citation"]["registry"] is False and "host" not in other["npi_citation"]
    office = client.get(f"/directory/offices/{world['office'].id}", headers=h).json()
    group = client.get(f"/directory/groups/{world['group'].id}", headers=h).json()
    place = client.get(f"/directory/places/{world['facility'].id}", headers=h).json()
    # Every level's inherited tags are there -- the value stays -- and none
    # carries an address.
    origins = [o for t in office["tags"] for o in t["origins"]]
    origins += [o for t in group["tags"] for o in t["origins"]]
    origins += [o for p in group["practices"] for t in p["tags"] for o in t["origins"]]
    origins += [o for t in place["tags"] for o in t["origins"]]
    origins += [o for p in place["offices"] for t in p["tags"] for o in t["origins"]]
    assert {"office", "place", "practice", "group"} <= {o["level"] for o in origins}
    assert all("source_url" not in o for o in origins)
    for body in (office, group, place):
        assert "source_url" not in str(body)


@pytest.mark.parametrize("role", CLINIC_ROLES)
def test_the_office_record_carries_its_street_and_still_no_source(client, world, role):
    """GET /offices/{id} names the street, a value,
    and keeps every sealed-ship rule (no source address, quote or word)."""
    resp = client.get(f"/offices/{world['office'].id}", headers=auth_headers(ROLE_EMAILS[role]))
    assert resp.status_code == 200, resp.text
    assert resp.json()["address_line"] == "1 Sample Way"
    assert leaks(resp.text) == [] and stray_urls("GET", "/offices/{office_id}", resp) == []
    # The list keeps its own shape: no street on a list row.
    listed = client.get("/offices", params={"include_closed": "true"}, headers=auth_headers(ROLE_EMAILS[role]))
    assert all("address_line" not in row for row in listed.json())


class _Answer:
    """A stand-in response for the URL scan's own test."""
    def __init__(self, body, ctype="application/json"):
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()
        self.headers = {"content-type": ctype}

    def json(self):
        return json.loads(self.text)


def test_the_url_scan_finds_any_address_outside_a_value_field():
    """Any address, in any key the allow-list does not name, fails -- a
    source column the fixture never planted included."""
    def scan(body, path="/offices", ctype="application/json"):
        return stray_urls("GET", path, _Answer(body, ctype))

    assert scan({"website": "https://office-own.example/", "bio_url": "https://bio.example/a",
                 "email": "a@clinic.example.org"}) == []
    assert scan({"note": "from plan-directory.example.org/find-a-doctor"}) == ["note=plan-directory.example.org/find-a-doctor"]
    assert scan({"x": [{"y": "see www.page.example/p"}]}) == ["y=www.page.example/p"]
    assert scan({"checked": "https://brand-new-source.example/p"}) == ["checked=https://brand-new-source.example/p"]
    assert scan({"note": "listed on plan-directory.example.org"}) == ["note=plan-directory.example.org"]
    assert scan({"contact": "front.desk@clinic.example.org"}) == ["contact=front.desk@clinic.example.org"]
    # A history change row is read under its field.
    assert scan({"changes": [{"field": "website", "after": "https://office-own.example/"}]}) == []
    assert scan({"changes": [{"field": "notes", "after": "https://src.example/p"}]}) == [
        "notes=https://src.example/p"]
    # Identifiers with dots are not addresses.
    assert scan({"event_type": "ages.seeded", "waits_on": "npi.lookup", "note": "office.verified"}) == []
    # CSV columns are keys.
    assert scan("event_type,user_email\nsearch,a@clinic.example.org\n", "/logs/export", "text/csv") == []
    assert scan("event_type,source\nsearch,https://src.example/p\n", "/logs/export", "text/csv") == [
        "source=https://src.example/p"]
    assert scan({"source_url": "https://payer.example/policy"}, "/offices") == [
        "source_url=https://payer.example/policy"]


def test_the_scan_itself_finds_what_it_looks_for():
    """The scanner is the guard; prove it fires on each kind of needle and
    stays quiet on identifiers and values."""
    assert leaks('{"by": "Recorder-Needle"}') == ["recorder-needle"]
    assert leaks("from the Harvest Pipeline") == ["harvest", "pipeline"]
    assert leaks("Checker-Needle checkfile-needle-1.json") == ["checker-needle", "checkfile-needle"]
    assert leaks("trial-100 seed-007 batch b-12") == ["batch", "seed-", "trial-"]
    assert leaks(SOURCE_URLS["office-tag"]) == [SOURCE_HOSTS["office-tag"]]
    assert leaks(REGISTRY_URL) == [REGISTRY_HOST]
    assert leaks('{"change_type": "harvest_apply", "batch_id": "x", "raised_by": "seed_clinic_ages"}') == []
    assert leaks(f'"{ENGINE}"') == []
