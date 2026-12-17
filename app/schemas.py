import enum
import json
import re
from datetime import date, datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_serializer
from pydantic import model_validator

from .models import Status, Role, TicketCategory, TicketStatus
from . import markup_guard, phi_guard
from .engine_user import ENGINE_USERNAME_PREFIX, is_engine_username
# OfficeOut.specialty_match and OfficeOut.derived need these two shapes,
# already built in directory_schemas.py for the /directory/* routes -- one
# pydantic class per name, not two.
from .directory_schemas import DerivedValues, SpecialtyMatch, SpecialtyName, StatusOut

_USERNAME_RE = re.compile(r"^[a-z0-9._-]+$")

# Per-field ceilings on everything a client can write.
#
# Without them a bare `str` goes into a Postgres `Text` column with no
# ceiling in the schema and none in the database either.
#
# These are deliberately loose. Each is set well above the longest value a
# real directory holds (measured, longest in brackets below), so the
# ceilings bound abuse without ever rejecting a real entry. They are a
# denial-of-service and storage control, not a data-quality one -- a limit
# tight enough to argue with is a limit that will one day reject a
# legitimate provider name at the worst moment.
MAX_PROVIDER_NAME = 400       # [77]
MAX_SPECIALTY = 200           # [32]
# At most this many names in one `specialties` list, on the body and in a
# change-request payload alike.
MAX_SPECIALTIES = 10
MAX_SUBSPECIALTY = 400        # [94]
MAX_LOCATION = 200            # [46]
MAX_REGION = 120              # [17]
MAX_PHONE = 60                # [13] -- room for extensions and formatting
MAX_FAX = 60                  # [13]
MAX_BOOKING_DELAY = 120       # [20]
MAX_OFFICE_NOTES = 4_000      # [601] -- matches MAX_NOTE_LENGTH in routers/notes.py
MAX_WEBSITE = 500             # URLs with query strings get long
MAX_CATALOG_NAME = 200        # insurance plans, custom columns, towns
MAX_DISPLAY_NAME = 120
# The street, filled by the harvest (change_requests.STATIC_FIELDS). This
# class has no `address_line` field below, so this exists for the one caller
# that needs a ceiling on it without one: the remap length check. Sized like
# MAX_LOCATION, the closest existing address-shaped field, with headroom
# for a longer street line than a bare town name needs.
MAX_ADDRESS_LINE = 300
# `office_closures.reason` -- why an office closed, in a steward's own
# words. It travels as a change-request payload key, never a typed request
# field, so a remap correcting it needs a ceiling to check against. Sized
# like MAX_REJECTION_REASON: a short, one-line "why", not prose.
MAX_CLOSURE_REASON = 500
# `office_custom_values.value` -- one org-defined column's text for one
# office. A `Text` column reached through a bare `dict[str, str]` on
# OfficeUpdate.custom would be unbounded in the schema and in the database.
# Reuses MAX_OFFICE_NOTES's figure -- a custom column is exactly as
# prose-shaped as the notes field, just under a name a Master chose.
MAX_CUSTOM_VALUE = MAX_OFFICE_NOTES
MAX_USERNAME = 64             # charset already constrained by _USERNAME_RE
MAX_EMAIL = 320               # the RFC 5321 ceiling
MAX_CHANGES_SUMMARY = 2_000
# Why a steward turned a request down, in their own words. Sized against the
# notification it travels in rather than against prose: the whole notification
# payload is capped at 2,000 characters (notifications.py), and the office names
# and request metadata sharing that budget are themselves bounded -- see
# _notify_submitter in routers/change_requests.py, which does the arithmetic.
# 500 is several sentences, which is more than any real "no, because" needs.
MAX_REJECTION_REASON = 500
# Support tickets. The subject is a one-line summary that has to fit a queue
# row, so it is tight on purpose; the body matches MAX_OFFICE_NOTES, the
# existing ceiling on every other free-text field a client can write.
MAX_TICKET_SUBJECT = 200
MAX_TICKET_BODY = 4_000

# The change-request payload is free-form JSON by design -- its shape varies per
# change_type -- so it gets a total size bound rather than per-field ones.
# Measured the same way as the saved-filter and analytics-detail caps that
# already exist: after serialization, because that is what reaches the column.
# The largest legitimate payload is a 50-office bulk edit, which is far under.
MAX_PAYLOAD_CHARS = 100_000

# The operator accounts' sign-in identities, and the clinic's one support
# identity, each live in a reserved namespace no clinic account may enter.
# Kept as constants here, the one place both `app/routers/users.py`
# (route-level refusals) and the validators below read them from, so the
# two can never drift.
#
# Matches the database check `ck_operators_auth_email_domain` byte for byte
# -- this is a courtesy check on the client's behalf (Supabase's own auth
# API would accept any email with the anon key regardless), so it has to
# name the exact domain the database itself enforces.
OPERATOR_EMAIL_DOMAIN = "operators.referralfinderx.internal"
# `support_identity.get_or_create` names every support identity
# `rfx-support-<12 hex chars>`. Reserving the whole prefix, not just names
# it has already used, means nobody can squat a future clinic's support
# username before that clinic's first maintenance visit creates it.
SUPPORT_USERNAME_PREFIX = "rfx-support-"
# `demo-<random>` is the synthetic namespace of demo accounts, whose sign-in
# identity `demo-...@users.referralfinderx.internal` the email block holds
# to "no mail, no email change". A clinic account named into the prefix
# would fall under that block, so the prefix is reserved here the same way
# the support one is. Neither demo path goes through this schema.
DEMO_USERNAME_PREFIX = "demo-"


class InsuranceVerified(BaseModel):
    """Who verified the office's insurance answers, and when.

    The method is a fixed label, never a value from the citation table; the
    date is the latest `verified_at` across the office's statuses. Null on
    the office when no status carries a date (or the database predates the
    engine migration). The quote, the page URL, the source class,
    `fetched_at` and `batch_id` never appear here, at any access level.
    """
    model_config = ConfigDict(from_attributes=True)
    method: str
    verified_at: date
    # The office's plans the line does not cover (no date). Left out of the JSON
    # when there are none, so older responses keep their exact shape.
    unconfirmed: Optional[list[str]] = None

    @model_serializer(mode="wrap")
    def _drop_empty_unconfirmed(self, handler):
        data = handler(self)
        if not data.get("unconfirmed"):
            data.pop("unconfirmed", None)
        return data


class TownCenterOut(BaseModel):
    """Where the map measures an office's town from (app/town_centers.py), in WGS 84 degrees."""
    lat: float
    lon: float


class OfficePointOut(BaseModel):
    """One pin of GET /offices/points: the office's id and its map point, its street line with its unit
    (`address`, left out when the office has none) and its town's center (`townCenter`, left out when its town
    has none). The key names are the web app's `OfficePoint` type."""
    id: int
    lat: float
    lon: float
    address: Optional[str] = None
    townCenter: Optional[TownCenterOut] = None

    @model_serializer(mode="wrap")
    def _drop_absent(self, handler):
        data = handler(self)
        for key in ("address", "townCenter"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class OfficeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    provider_name: str
    specialty: str
    subspecialty: str
    location: str
    # The office's own filing, as the writers send it -- 'town:<geoid>' when its town row is placed
    # on the reference, 'place:<geoid>:<key>' when it is known by another name of that town; null otherwise. The
    # app compares a pick against these to tell "the same town re-picked" from a real change.
    town: Optional[str] = None
    place: Optional[str] = None
    region: str
    phone: str
    fax: str
    new_patients: StatusOut
    pedi: StatusOut
    spanish: StatusOut
    booking_delay: str
    notes: str
    website: str = ""
    is_closed: bool
    # Populated only when the office is closed, so the client can show why and
    # since when rather than a bare flag.
    closure: Optional["ClosureOut"] = None
    # "YYYY-MM-DD", the day an approved closure takes effect (Eastern), while the office is
    # still open; null when it has none.
    closing_on: Optional[date] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    verified_at: Optional[datetime] = None
    verified_by: Optional[str] = None
    insurance: dict[str, StatusOut] = {}
    # Insurance attribution: one object for the whole office, or
    # null. Never the office's own `verified_at` above, which is a person's
    # timestamp claim about the record, not the engine's date on the plans.
    insurance_verified: Optional[InsuranceVerified] = None
    custom: dict[str, str] = {}
    # Filled after the page query by directory_search.office_extras_for, not
    # stored. Null without a specialty query, or
    # for an office with no place link, respectively.
    specialty_match: Optional[SpecialtyMatch] = None
    derived: Optional[DerivedValues] = None
    # `GET /offices` only: the names of
    # the office's group and practice in this organization, read once per
    # page. Null for an office with no group (independent) or no practice,
    # and on every other route.
    group_name: Optional[str] = None
    practice_name: Optional[str] = None
    # Ages seen: every string built by the server through app/ages.py.
    # `age_match` and `age_match_text` are null without an age query.
    age_ranges: list["AgeRangeOut"] = []
    clinician_age_ranges: list["ClinicianAges"] = []
    ages_text: str = "Ages not recorded"
    ages_note: Optional[str] = None
    # Always null: kept so the field the app reads stays in the response.
    ages_confirmed_by: Optional[str] = None
    age_match: Optional[str] = None
    age_match_text: Optional[str] = None
    # The office's specialties
    # (main first), filled in `_with_ages` for ids lacking it and read by
    # `serialize_office`. Left out of the JSON when null.
    # `specialty` above is unchanged (the main).
    specialties: Optional[list[SpecialtyName]] = None
    # The plans whose line a network or product answer below it makes partial (they read
    # accepted in `insurance`). Left out of the JSON when empty, so every office without one keeps its exact shape.
    insurance_partial: Optional[list[str]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("specialties") is None:
            data.pop("specialties", None)
        if isinstance(data, dict) and not data.get("insurance_partial"):
            data.pop("insurance_partial", None)
        return data


class OfficeUpdate(BaseModel):
    website: Optional[str] = Field(default=None, max_length=MAX_WEBSITE)
    provider_name: Optional[str] = Field(default=None, max_length=MAX_PROVIDER_NAME)
    specialty: Optional[str] = Field(default=None, max_length=MAX_SPECIALTY)
    # The whole specialty list,
    # first = main. Cleaned here (trimmed; duplicates after normalizing
    # dropped); refused past the shape (pydantic's 422, the same shape every
    # other field ceiling on this model already has). The cross-field
    # main-first rule answers 400 in the routes, and the change-request door
    # validates the payload key the same way in plain 400s.
    specialties: Optional[list[str]] = None
    subspecialty: Optional[str] = Field(default=None, max_length=MAX_SUBSPECIALTY)
    location: Optional[str] = Field(default=None, max_length=MAX_LOCATION)
    region: Optional[str] = Field(default=None, max_length=MAX_REGION)
    phone: Optional[str] = Field(default=None, max_length=MAX_PHONE)
    fax: Optional[str] = Field(default=None, max_length=MAX_FAX)
    new_patients: Optional[Status] = None
    pedi: Optional[Status] = None
    spanish: Optional[Status] = None
    booking_delay: Optional[str] = Field(default=None, max_length=MAX_BOOKING_DELAY)
    notes: Optional[str] = Field(default=None, max_length=MAX_OFFICE_NOTES)
    insurance: Optional[dict[str, Status]] = None
    # Each value gets
    # its own ceiling, the same way every other free-text field on this
    # model already does with `Field(max_length=...)` -- pydantic applies a
    # dict value's own `Annotated` constraint per entry, so a value over
    # MAX_CUSTOM_VALUE refuses with the same shape (and the same stripped
    # `input`, via main.py's validation handler) as an over-length `notes`
    # does, at both PATCH and POST. This is the one place the ceiling is
    # declared; `_reject_oversized_custom` (routers/offices.py) still bounds
    # how many entries the dict may hold, a different axis entirely.
    custom: Optional[dict[str, Annotated[str, Field(max_length=MAX_CUSTOM_VALUE)]]] = None
    # Typed loosely on
    # purpose. Each item is checked by `ages.validate_ranges` inside
    # `age_filter.set_age_ranges`, and the flag by `check_age_payload`, so a
    # bad value is a 400 in plain words, never a 422 in pydantic's. A body
    # whose `age_ranges` is not a list at all still gets pydantic's 422, with
    # `input` stripped by app/main.py's handler.
    age_ranges: Optional[list[Any]] = None
    age_ranges_cleared: Optional[Any] = None

    @field_validator("specialties")
    @classmethod
    def _clean_specialties(cls, v: Optional[list]) -> Optional[list]:
        """Trimmed, duplicates after normalizing dropped; past the shape is
        refused (see the field comment). The one cleaning rule, shared with
        `normalize_office.validate_specialties` for the free-form
        change-request payload."""
        return clean_specialties(v)


def clean_specialties(v: Optional[list]) -> Optional[list]:
    """The cleaned `specialties` list (trimmed; duplicates after normalizing
    dropped), or None when absent (None stays None: an explicit null is a
    no-op, not a clear). Raises ValueError in plain words -- the callers
    answer 400, never 422."""
    from .vocabulary import normalise as _normalise

    if v is None:
        return None
    if not isinstance(v, list):
        raise ValueError("specialties must be a list of names")
    if len(v) > MAX_SPECIALTIES:
        raise ValueError("specialties holds more than 10 names")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in v:
        if not isinstance(item, str):
            raise ValueError("specialties must be a list of names")
        text = item.strip()
        if not text:
            raise ValueError("specialties cannot hold a blank name")
        if len(text) > MAX_SPECIALTY:
            raise ValueError("specialties holds a name that is too long")
        norm = _normalise(text)
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(text)
    return cleaned


class OfficeCreate(OfficeUpdate):
    provider_name: str = Field(max_length=MAX_PROVIDER_NAME)


class GroupStatus(str, enum.Enum):
    """A status for a row that stands for several offices.

    The three Status values plus `varies`. The rule that produces it is strict
    and has no exceptions: exactly one distinct value across the matching sites
    gives that value, and more than one gives `varies`. So {accepted, unknown}
    is `varies`, never `accepted`.

    Reporting a practice as taking new patients because 19 of its 20 sites do is
    the one thing a referral directory must not do -- the coordinator would call
    the twentieth.
    """

    accepted = "accepted"
    declined = "declined"
    unknown = "unknown"
    varies = "varies"


class OfficeGroupOut(BaseModel):
    """Every office sharing one provider name, as a single row.

    A view over offices, not a record: nothing here is stored, and the same
    filters that produce the ungrouped list produce this one. `sites` carries
    the offices the group was folded from -- always the ones matching the
    current filters, never the practice's full roster -- so the row's count,
    its drill-down and its CSV export are the same list and cannot disagree.
    """

    model_config = ConfigDict(from_attributes=True)
    # Explicit discriminator. OfficeOut deliberately does not gain a `kind`;
    # that would be a wire change to a contract clients already depend on.
    kind: Literal["group"] = "group"
    provider_name: str
    # Matching sites, which is not the same as the number of distinct towns:
    # some practices run two sites in one town.
    site_count: int
    # Distinct values across the matching sites, sorted, blanks dropped.
    specialties: list[str] = []
    regions: list[str] = []
    towns: list[str] = []
    # The agreed value, or "" where the sites disagree. An empty string means
    # "nothing recorded" unless the field is also named in `varies`.
    subspecialty: str = ""
    phone: str = ""
    fax: str = ""
    booking_delay: str = ""
    website: str = ""
    new_patients: GroupStatus = GroupStatus.unknown
    pedi: GroupStatus = GroupStatus.unknown
    spanish: GroupStatus = GroupStatus.unknown
    insurance: dict[str, GroupStatus] = {}
    # Every field above whose matching sites hold more than one value, named
    # once here rather than by a sentinel string in each field. Insurance plans
    # appear as "insurance:<plan>", matching the client's column keys.
    varies: list[str] = []
    # The oldest verification across the matching sites, and None if any of them
    # was never verified. A practice is only as fresh as its stalest office.
    verified_at: Optional[datetime] = None
    closed_count: int = 0
    sites: list[OfficeOut] = []
    # Ages seen: the sites' shared
    # text, or "Varies by location" (and "age_ranges" joins `varies`).
    ages_text: str = "Ages not recorded"


# A ceiling, not a page size. The largest real group in the directory is 20
# sites; anything far above that is a mis-click, and a bulk edit rewrites every
# office it touches. Enforced server-side -- the UI limit is a courtesy.
MAX_BULK_OFFICES = 50


class ClosureOut(BaseModel):
    """Why and when an office closed. Absent on an open office."""
    model_config = ConfigDict(from_attributes=True)
    closed_on: Optional[date] = None
    reason: str = ""
    notes: str = ""
    successor_office_id: Optional[int] = None
    recorded_by: Optional[str] = None
    recorded_at: Optional[datetime] = None


class ChangeRequestCreate(BaseModel):
    # "update" | "add_office" | "add_offices" | "bulk_update" | "close_office"
    # | "reopen_office"
    #
    # add_offices is one practice opening several sites: the shared fields sit
    # at the top of `payload` exactly as they do for add_office, and the towns
    # come in payload["locations"] as [{"location", "region"}, ...].
    change_type: str = Field(max_length=64)
    # An id past the column's range can name no office; refused by shape (422) rather than reaching the
    # database as a driver error (500).
    office_id: Optional[int] = Field(default=None, le=2_147_483_647)
    #  bulk_update only: every office the one request covers.
    office_ids: list[int] = []
    payload: dict
    changes_summary: str = Field(default="", max_length=MAX_CHANGES_SUMMARY)

    # Built by the app from typed values --
    # free text, so the text rule ("->" and "< 120" still save).
    _markup_summary = field_validator("changes_summary")(markup_guard.text_value)

    @field_validator("payload")
    @classmethod
    def _bounded_payload(cls, v: dict) -> dict:
        # Bounded as a whole rather than per key: the payload's shape depends on
        # change_type, so there is no fixed field list to constrain. Measured
        # after serialization because that is what is stored, and what every
        # later read of this request loads back into memory.
        if len(json.dumps(v, default=str)) > MAX_PAYLOAD_CHARS:
            raise ValueError("This change request is too large to submit")
        return v


class VerificationFieldOut(BaseModel):
    # One checked field, as the clinic sees it. The value
    # read from the public page only -- never the quote, the URL, the reason
    # code, the page title or the source.
    field: str
    status: str
    value: str
    # What the clinic typed for this field (the request's own value), so the
    # reviewer sees both side by side. Present only on a field whose result came with a source
    # class (a result stored earlier keeps the old shape). It reads the request's stored value, so after an
    # approve that took the checked value it equals `value`.
    typed: str = ""
    # `clinic_reported` only: the month another clinic reported it, "YYYY-MM", never a day.
    reported_month: Optional[str] = None


class VerificationOut(BaseModel):
    # The request's check, when it has a job. `state` is
    # the job state, `checked_at` the job's return, `fields` one entry per
    # stored result. Omitted entirely when the request has no job.
    state: str
    checked_at: Optional[datetime] = None
    # Past the window with no check back; the credit line's date
    # (`YYYY-MM-DD`, Eastern), never `checked_at`.
    late: bool = False
    # Sent (true) only for a `needs_person` job the engine posted with nothing to
    # compare (`late` is then false); absent for every other job. No reason code is ever sent.
    unchecked: bool = False
    credit_date: Optional[str] = None
    fields: list[VerificationFieldOut] = []
    # An `add_offices` request only: one entry per site job, in site order. Site 0 also
    # stays at this level. Absent for every other request.
    sites: Optional[list["VerificationSiteOut"]] = None


class VerificationSiteOut(BaseModel):
    site_index: int
    town: str = ""
    verification: VerificationOut


VerificationOut.model_rebuild()


class ChangeRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    # Computed per read rather than stored: the set of known values moves, so a
    # value that was new at submission may exist by the time it is reviewed.
    new_values: list["NewValue"] = []
    office_ids: list[int] = []
    # Per-office effect of a bulk edit, so a steward sees what actually changes
    # rather than only what was proposed.
    affected: list["AffectedOffice"] = []
    # The offices this request covers, named rather than numbered -- the same
    # shape as the history timeline's own office reference, reused rather than
    # redefined, so a bulk edit is identified by its practice everywhere it
    # appears: the review queue title, the location list beneath it, and the
    # directory-history row it becomes once decided. Present whether the
    # request is pending or already decided.
    offices: list["HistoryOfficeRef"] = []
    # The proposed age set for every target office of an add-office,
    # add-offices, update or bulk_update request that touches ages,
    # in app/ages.py's own formatted words -- never the
    # change note's free text -- so the review queue needs no payload
    # parsing. Empty when the request carries no age fields.
    proposed_ages: list["ProposedAgesOut"] = []
    change_type: str
    office_id: Optional[int]
    payload: dict
    changes_summary: str
    rejection_reason: str = ""
    status: str
    submitted_by: str
    processed_by: Optional[str]
    processed_at: Optional[datetime]
    created_at: datetime
    # Always null now: kept so the field the app reads stays in the response.
    changed_count: Optional[int] = None
    # Present only when the request has a verify job (the
    # routes below exclude unset, so a missing job omits the key rather
    # than sending null).
    verification: Optional[VerificationOut] = None
    # On `/change-requests/mine` only, for a request that has a check: one of
    # four fixed sentences. Omitted when there is no check.
    state_line: Optional[str] = None

    # Both moments to the second, zone kept. Microseconds put many random 6-digit runs on a full `?status=all`
    # page, and a scanner's template-injection check matched its expected product inside one (a false positive).
    # Truncated, never rounded, so a request's processed_at never reads earlier than its created_at; no client
    # reads below the second.
    @field_serializer("created_at", "processed_at", mode="wrap")
    def _to_the_second(self, value: Optional[datetime], handler):
        return handler(value.replace(microsecond=0) if isinstance(value, datetime) else value)


# --- Directory history -------------------------------------------------------
#
# Read models only. Nothing here is ever accepted as input, which is why none of
# them carry a length ceiling: every value is server-built from a row that was
# bounded when it was written.


class HistoryOfficeRef(BaseModel):
    """An office a history event touches, named rather than numbered."""
    id: int
    provider_name: str
    location: str = ""


class HistoryChange(BaseModel):
    """One field a decided request set, and what that field holds today.

    There is deliberately no `before`. Nothing records the value a field held at
    the moment a request was approved, and a steward's direct edit leaves no
    request behind at all -- so a reconstructed previous value would be
    plausible rather than true. `after` against `current` is honest at both
    ends: what the request carried, and what the record says now.

    `current` and `still_applies` are populated only on a single office's
    timeline. The org-wide changelog covers requests spanning up to fifty
    offices, where one "current value" would be arbitrary.
    """
    field: str
    # `ages`: an
    # `age_ranges` payload key, rendered through app/ages.py, never a plan.
    kind: Literal["field", "insurance", "ages"]
    after: str
    current: Optional[str] = None
    still_applies: Optional[bool] = None
    # "Checked by the ReferralFinderX data hygiene engine · {date}" on a field
    # the reviewer took as the engine's checked value; null on every other row. No source.
    checked_by: Optional[str] = None


class HistorySite(BaseModel):
    """One site of a multi-location practice an `add_offices` request created."""
    location: str
    region: str = ""


class HistoryClosureDetail(BaseModel):
    """The closure metadata a close/reopen request carried."""
    closed_on: Optional[str] = None
    reason: str = ""
    notes: str = ""
    successor_office_id: Optional[int] = None
    # On an approved close whose day was after its approval day, "YYYY-MM-DD"; null otherwise.
    takes_effect_on: Optional[str] = None
    # "Data hygiene engine" once the hourly pass has closed the office on that day; else null.
    applied_by: Optional[str] = None
    # "cancelled" (a steward) or "dropped" (the pass: the office was closed another way, or left
    # the clinic) when the closing day ended without closing the office; else null. `takes_effect_on` stays.
    schedule_ended: Optional[str] = None


class HistoryProvenanceSource(BaseModel):
    """Where one harvested value came from: the official page it was read
    off, and how the page was matched to the office."""
    field: str
    url: str
    title: str = ""
    method: str = ""


class HistoryProvenance(BaseModel):
    """Who collected, checked and applied a harvest fill, and its sources.

    Only a `harvest_apply` event carries one: the record has to be able to say
    where a pipeline-written value came from. Read from the payload's
    `_provenance`; the local check-file paths in it stay out, they are the
    pipeline's own bookkeeping. Served to the platform's own principals only:
    every clinic caller reads null here and the engine's name as the decider.
    """
    collector: list[str] = []
    checker: list[str] = []
    applied_by: str = ""
    applied_on: str = ""
    trial: str = ""
    sources: list[HistoryProvenanceSource] = []


class HistoryEvent(BaseModel):
    """One decided change request, as history rather than as a queue item.

    A bulk edit is one event covering many offices, not many events -- it was
    one decision, and splitting it would misreport how the directory is
    maintained.
    """
    id: str
    change_type: str
    outcome: Literal["approved", "rejected", "applied"]
    submitted_at: datetime
    decided_at: Optional[datetime] = None
    # Display names, matching the review queue. Never an email address.
    submitted_by: str
    decided_by: Optional[str] = None
    summary: str = ""
    # Why a steward turned the request down, if they said. Empty when approved
    # or when no reason was given.
    rejection_reason: str = ""
    offices: list[HistoryOfficeRef] = []
    # What the request covered, which can exceed len(offices) if an office has
    # been removed since.
    office_count: int = 0
    changes: list[HistoryChange] = []
    sites: list[HistorySite] = []
    closure: Optional[HistoryClosureDetail] = None
    # Set on a harvest fill, for the platform's own reads only; None on every
    # request a person made and on every clinic caller's read.
    provenance: Optional[HistoryProvenance] = None


class HistoryPage(BaseModel):
    total: int
    events: list[HistoryEvent] = []


class OfficeVerification(BaseModel):
    """The last time a human checked this record against the office."""
    verified_at: Optional[datetime] = None
    verified_by: Optional[str] = None


class ScheduledClosureOut(BaseModel):
    """An approved closure whose day is still ahead."""
    closing_on: date
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None


class OfficeHistory(HistoryPage):
    """One office's trail, plus the state that trail produced."""
    office: HistoryOfficeRef
    is_closed: bool = False
    verification: OfficeVerification
    closure: Optional[ClosureOut] = None
    # The office's closing day still ahead, or null.
    scheduled_closure: Optional[ScheduledClosureOut] = None


class InsurancePlanOut(BaseModel):
    """A plan and the reference line it is (all null for a plan typed before the lists)."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    sort_order: int
    insurer: Optional[str] = None
    line: Optional[str] = None
    ref_id: Optional[str] = None
    hidden: bool = False
    from_list: bool = False


# ---------------------------------------------------------------------------
# The short identifiers a user names and then reads back
# ---------------------------------------------------------------------------
#
# A catalog name, a town, a region, a saved filter's name: short labels this
# application stores as given and returns in a list. Each was already bounded
# for length; none bounded its characters, so `/custom-columns` and
# `<script>alert(1);</script>` would both be acceptable names.
#
# A scanner's path-traversal rule re-sends a request with the parameter
# replaced by the URL's own last path segment, and a create endpoint answers
# by echoing the name it stored, which the rule reads as the server returning
# the file it asked for. No file is ever touched -- catalog.py opens none --
# but a label that looks like a path has no legitimate use either, and
# neither does one carrying markup or control characters.
#
# Refused: anything that is empty once trimmed; ASCII control characters
# (including tab, newline and the C1 range); a backslash; a leading slash; a
# `..` anywhere; and the angle brackets that make stored text look like
# markup. A slash inside the value still passes, because real names use one --
# "Medicare A/B", "OB/GYN".
_IDENTIFIER_RULES = (
    ("\\", "A name cannot contain a backslash"),
    ("..", "A name cannot contain '..'"),
    ("<", "A name cannot contain '<' or '>'"),
    (">", "A name cannot contain '<' or '>'"),
)


def _identifier_characters(value: str) -> str:
    """The character rules alone, on an already-trimmed value."""
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value):
        raise ValueError("A name cannot contain control characters")
    if value.startswith("/"):
        raise ValueError("A name cannot start with '/'")
    for needle, message in _IDENTIFIER_RULES:
        if needle in value:
            raise ValueError(message)
    return value


def _clean_identifier(value: Optional[str]) -> Optional[str]:
    """Trim and refuse a label that reads as a path, markup or control bytes.

    A blank is refused here too: a catalog row named "" has no use, and no
    route downstream would have anything to say about it."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("This field is required")
    return _identifier_characters(value)


def _clean_identifier_keep_blank(value: Optional[str]) -> Optional[str]:
    """The same character rules, leaving an empty value to the route.

    Saved filters answer a blank name with their own 400 and their own words
    ("Enter a name for this filter combination"), which the app's screens
    expect; this bound has no business replacing that with a 422."""
    if value is None:
        return None
    return _identifier_characters(value.strip())


# A plan is added from the reference by its id; a typed `name` (the old tab) is
# accepted only to answer it (a reference name adds from the list, any other new name is refused by the route).
INSURER_LINE_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,79}$"


class InsurancePlanCreate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=MAX_CATALOG_NAME)
    ref_id: Optional[str] = Field(default=None, max_length=80, pattern=INSURER_LINE_ID_PATTERN)

    _clean_name = field_validator("name")(_clean_identifier)
    _phi_name = field_validator("name")(phi_guard.name_value)

    @model_validator(mode="after")
    def _one_of(self):
        if (self.name is None) == (self.ref_id is None):
            raise ValueError("Pick one insurer from the list.")
        return self


class InsurancePlanRename(BaseModel):
    """PATCH /catalog/insurance-plans/{id}: `hidden` hides or shows the plan; `new_name` (the old tab) is answered
    410 by the route -- a plan's name is the reference's."""
    new_name: Optional[str] = Field(default=None, max_length=MAX_CATALOG_NAME)
    hidden: Optional[bool] = None

    _clean_name = field_validator("new_name")(_clean_identifier)
    _phi_name = field_validator("new_name")(phi_guard.name_value)

    @model_validator(mode="after")
    def _one_of(self):
        if (self.new_name is None) == (self.hidden is None):
            raise ValueError("Send hidden: true or false.")
        return self


class InsurerOptionOut(BaseModel):
    """GET /catalog/insurers: one insurer x line of the reference."""
    ref_id: str
    insurer: str
    line: Optional[str] = None
    name: str
    states: list[str]


class CustomColumnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str


class CustomColumnCreate(BaseModel):
    name: str = Field(max_length=MAX_CATALOG_NAME)

    _clean_name = field_validator("name")(_clean_identifier)
    _phi_name = field_validator("name")(phi_guard.name_value)


class LocationMappingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    town: str
    region: str


class LocationOptionOut(LocationMappingOut):
    """GET /catalog/locations' row: a mapping plus the id of the one active
    town of that name in the org, when exactly one exists, so
    the search page can log `town_ids` for GET /analytics/demand. Null when
    no town row, or more than one (Bristol, RI and Bristol, CT), carries it."""
    town_id: int | None = None


class PlaceOption(BaseModel):
    """GET /catalog/places' option. `id` is the typed value the `locations` filter takes (town:,
    county:, place:, area:); `count` is the offices picking it alone opens on the empty search (app/geo_filter.py,
    the filter's own relation). `county_id` on a town, `parent` (its town's id) on a place. `town_id` on a town is
    the org's own towns.id, which the app logs for GET /analytics/demand; null on every other kind."""
    id: str
    kind: Literal["town", "county", "place", "area"]
    label: str
    state: str | None = None
    county_id: str | None = None
    parent: str | None = None
    town_id: int | None = None
    count: int


class PlacesOut(BaseModel):
    """GET /catalog/places: the org's options and, for each `legacy` text asked, the typed ids it maps to."""
    options: list[PlaceOption]
    legacy: dict[str, list[str]] = {}


class WorklistItem(BaseModel):
    office_id: int
    provider_name: str
    location: str
    specialty: str
    updated_at: datetime


class WorklistSection(BaseModel):
    total: int
    items: list[WorklistItem]


class QualityWorklistsOut(BaseModel):
    # Open offices with no town_id, split by their location text -- `no_town` blank,
    # `town_unmatched` text only (not yet filed under a town). Together: /quality-report `offices_without_town`.
    no_town: WorklistSection
    town_unmatched: WorklistSection
    no_insurance: WorklistSection
    # The ages worklist.
    ages_to_confirm: "AgesWorklistSection"
    # Open specialty_label_left nudges.
    labels_to_decide: "LabelDecideSection"


class SavedFilterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    filters: dict
    created_at: datetime


# A real filter payload is a few hundred characters. The column took arbitrary
# JSON, so the per-user cap of 10 filters bounded the row count and nothing
# else -- ten rows of any size each.
MAX_SAVED_FILTER_CHARS = 4_000
MAX_SAVED_FILTER_NAME_CHARS = 100

# Same shape of limit as MAX_SAVED_FILTER_CHARS: measured after serialization,
# because that is what reaches the column. A real payload is a short list of
# column keys (e.g. {"search_columns": ["phone", "website", "last_verified"]}),
# so 4000 bounds abuse without ever rejecting a legitimate picker state.
MAX_UI_PREFS_CHARS = 4_000


def _bounded_filters(v: Optional[dict]) -> Optional[dict]:
    if v is not None and len(json.dumps(v, default=str)) > MAX_SAVED_FILTER_CHARS:
        raise ValueError("That filter combination is too large to save")
    return v


class SavedFilterCreate(BaseModel):
    name: str = Field(max_length=MAX_SAVED_FILTER_NAME_CHARS)
    filters: dict

    _clean_name = field_validator("name")(_clean_identifier_keep_blank)
    _check_filters = field_validator("filters")(_bounded_filters)
    _phi_name = field_validator("name")(phi_guard.name_value)
    _phi_filters = field_validator("filters")(phi_guard.name_tree_value)


class SavedFilterUpdate(BaseModel):
    """Rename, redefine, or both. Both optional and distinguished by
    `model_fields_set`, so renaming a filter can't silently overwrite what it
    matches -- which is exactly what the old "save over the same name" flow did,
    and the reason there was no way to fix a typo in a name."""
    name: Optional[str] = Field(default=None, max_length=MAX_SAVED_FILTER_NAME_CHARS)
    filters: Optional[dict] = None

    _clean_name = field_validator("name")(_clean_identifier_keep_blank)
    _check_filters = field_validator("filters")(_bounded_filters)
    _phi_name = field_validator("name")(phi_guard.name_value)
    _phi_filters = field_validator("filters")(phi_guard.name_tree_value)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    username: str
    email: Optional[str] = None
    display_name: str
    role: Role
    # Hidden from the Analytics tab, not from logging: the analytics read applies it.
    analytics_excluded: bool = False
    # Null until the first-run walkthrough is dismissed; the client shows the
    # tour on exactly that condition.
    tutorial_dismissed_at: Optional[datetime] = None
    # Set while the account is suspended. Null is active, which is every account
    # until a Master disables one.
    disabled_at: Optional[datetime] = None
    created_at: datetime


class MeTeamOut(BaseModel):
    """One of the signed-in person's teams:
    its ceiling, the level they work at there, whether they lead it, and
    whether it has a ticket queue."""
    id: str
    name: str
    ceiling: Optional[str] = None
    team_role: Optional[str] = None
    is_lead: bool = False
    has_queue: bool = False


class MeOrgOut(BaseModel):
    """The signed-in organization's own routing label, name
    and purpose. `code` is null until the organization is given one; the code
    page never calls `/me`, so this is only ever the account's own org.
    `purpose` is always "clinic": every organization is a clinic, and
    the field stays for clients that read it."""
    code: Optional[str] = None
    name: Optional[str] = None
    purpose: str = "clinic"


class MeOut(UserOut):
    """The signed-in account, plus the one piece of server configuration the
    client cannot work out for itself.

    `mfa_required` is deliberately here and not on UserOut: it describes the
    deployment, not the person, and putting it on every row of the user list
    would imply it varies per account. GET /me is reachable before the second
    factor precisely so the client can read this and know to show the enrolment
    screen -- which means enforcement can be switched on server-side, with no
    deploy of the frontend and nothing for the two to disagree about.
    """
    mfa_required: bool = False
    # The minutes without a request after which the server ends THIS session (240 for
    # a Microsoft sign-in with Microsoft's second step, else the standard 60); the app's idle timer never ends
    # such a session sooner than this.
    session_idle_minutes: Optional[int] = None
    # The signed-in organization and the invite expiry (UTC
    # with an offset, or null for every account that is not a demo invite).
    org: Optional[MeOrgOut] = None
    expires_at: Optional[datetime] = None
    # The server's own now is not a body field here -- it is the standard
    # `Date` header (exposed through CORS in app/main.py).
    # Free-form, feature-namespaced client preferences (column picker, etc).
    # Null means "nothing saved" -- the client's own default applies. Kept off
    # UserOut deliberately: nobody but the account itself needs to read it, and
    # UserOut also backs the Master-only /users list.
    ui_prefs: Optional[dict] = None
    # `role` stays the granted role; these
    # two are derived on every request and never stored. The client's
    # hasRole reads `acting_role`, falling back to `role` when absent.
    acting_role: Optional[Role] = None
    teams: list[MeTeamOut] = []
    # True when the organization has specialty links on, left out of the JSON
    # otherwise.
    release1: Optional[bool] = None
    # True only when specialty links are off and the typed-tags switch is on,
    # left out of the JSON otherwise.
    tag_types: Optional[bool] = None
    # True exactly when this organization's check jobs would be `lead_ok` (a clinic in `on`), so the app offers "Part of a group" only where the engine reads it.
    leads_on: bool = False
    # The organization's map switch (`organizations.map_view`). The app shows the map only when it
    # is true (the pins route answers 404 while it is false).
    map_view: bool = False

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("release1") is None:
            data.pop("release1", None)
        if isinstance(data, dict) and data.get("tag_types") is None:
            data.pop("tag_types", None)
        return data


class UserCreateOut(UserOut):
    # Only ever populated on the create response itself -- neither is
    # retrievable afterward (Supabase doesn't return a set password, and
    # generating another link later means a fresh one via reset-password).
    temporary_password: Optional[str] = None
    setup_link: Optional[str] = None
    # Email delivery only: True when the invite went out, False when sending
    # failed and the caller should hand over `setup_link` manually. None for
    # the password and link modes, which involve no email at all.
    email_sent: Optional[bool] = None


class UserUpdateOut(UserOut):
    """The updated account, plus the one consequence the client cannot work out
    from the row alone.

    `sign_in_name_changed` is true only when the change actually moved the
    account's sign-in identity -- a username change on an account that signs in
    under the synthetic {username}@AUTH_EMAIL_DOMAIN address. An account that
    signs in with a real mailbox goes on signing in with it, so renaming one
    leaves this false and the client says nothing about sign-in. It matters most
    for a Master renaming their own account, who is about to need the new name.
    """
    sign_in_name_changed: bool = False


def _normalized_username(v: str) -> str:
    """One rule for naming an account, whether it is being created or renamed.

    Shared deliberately: a username that would be refused at creation must not
    become reachable by creating an account under an acceptable name and then
    renaming it. Whitespace and case are normalized rather than rejected because
    they are typing artefacts, not decisions -- but a value that normalizes to
    nothing is a rejection, since it would leave the account with no name to
    sign in under.
    """
    v = v.strip().lower()
    if not v or "@" in v or not _USERNAME_RE.match(v):
        raise ValueError("Username must be lowercase letters, numbers, dots, underscores, or hyphens only")
    if v.startswith(SUPPORT_USERNAME_PREFIX):
        # Reserved for the clinic's own support identity.
        # Refused here, not just at the identity's own creation,
        # because that check would run too late: this is the one place a
        # clinic-supplied name is normalized before it can collide, whether the
        # account is being created now or renamed into the prefix later.
        raise ValueError(f'Username may not start with "{SUPPORT_USERNAME_PREFIX}" -- that prefix is reserved')
    if v.startswith(DEMO_USERNAME_PREFIX):
        raise ValueError(f'Username may not start with "{DEMO_USERNAME_PREFIX}" -- that prefix is reserved')
    if is_engine_username(v):
        # The data hygiene engine's own account (app/engine_user.py).
        raise ValueError(f'Username may not start with "{ENGINE_USERNAME_PREFIX}" -- that prefix is reserved')
    return v


def _optional_normalized_username(v: Optional[str]) -> Optional[str]:
    """None means "not being changed" and passes straight through -- only an
    actual value is held to the rule above."""
    return None if v is None else _normalized_username(v)


def _normalized_contact_email(v: Optional[str]) -> Optional[str]:
    """The one rule for a clinic account's contact email, on creation or on
    `/me`. Shared for the same reason `_normalized_username` is: a value the
    server would refuse must be refused everywhere it can arrive, not just at
    the call site someone happened to think of first.

    Refusing the operators domain here is a courtesy on the client's behalf --
    Supabase's own public auth API accepts any email shape with the anon key
    regardless -- but it is
    also the only check standing between a clinic Master and typing a
    reserved operator sign-in identifier into a plain contact-info field.
    """
    v = (v or "").strip().lower() or None
    phi_guard.check_text("email", v, rules=phi_guard.NAME_RULES)
    if v is not None and v.endswith(f"@{OPERATOR_EMAIL_DOMAIN}"):
        raise ValueError("That address is reserved and cannot be used here")
    return v


class UserCreate(BaseModel):
    username: str = Field(max_length=MAX_USERNAME)
    email: Optional[str] = Field(default=None, max_length=MAX_EMAIL)
    display_name: str = Field(default="", max_length=MAX_DISPLAY_NAME)
    role: Role = Role.staff
    # "email" provisions exactly like "link" -- same synthetic sign-in
    # identity, same one-time setup link -- and then emails the link to the
    # (required, delivery-only) contact address instead of handing it to the
    # Master to paste. The identity model never changes with the mode.
    provisioning: Literal["password", "link", "email"] = "password"
    # Required below Master once the clinic is
    # on teams -- every non-Master is on at least one active team.
    team_ids: Optional[list[str]] = Field(default=None, max_length=10)

    @field_validator("username")
    @classmethod
    def _normalize_username(cls, v: str) -> str:
        return _normalized_username(v)

    # A new account's name, the name rule;
    # and never the engine's signature (markup_guard.check_person_name).
    _markup_display_name = field_validator("display_name")(markup_guard.person_name_value)
    _phi_username = field_validator("username")(phi_guard.name_value)
    _phi_display_name = field_validator("display_name")(phi_guard.prose_value)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: Optional[str]) -> Optional[str]:
        return _normalized_contact_email(v)


class UserUpdate(BaseModel):
    # Renaming an account. Master-only, like everything else on this model --
    # MeUpdate deliberately has no username field and must never grow one.
    #
    # For an account whose Supabase identity is the synthetic
    # {username}@AUTH_EMAIL_DOMAIN address, this also moves that identity, since
    # the username *is* how they sign in. See update_user in routers/users.py.
    username: Optional[str] = Field(default=None, max_length=MAX_USERNAME)
    display_name: Optional[str] = Field(default=None, max_length=MAX_DISPLAY_NAME)
    role: Optional[Role] = None
    analytics_excluded: Optional[bool] = None
    # True suspends the account, false restores it. Separate from deletion,
    # which is irreversible and also discards the username, role and history.
    disabled: Optional[bool] = None
    # The person's teams, as a whole set;
    # required when demoting a Master once the clinic is on teams.
    team_ids: Optional[list[str]] = Field(default=None, max_length=10)

    _normalize_username = field_validator("username")(_optional_normalized_username)
    _phi_username = field_validator("username")(phi_guard.name_value)
    _phi_display_name = field_validator("display_name")(phi_guard.prose_value)


class MeUpdate(BaseModel):
    # Deliberately just these four fields. Username, role and org aren't here
    # and must never be added -- those stay Master-controlled via /users/{id};
    # see the "role/org untouchable" tests in tests/test_me.py, which exist
    # specifically to catch this file quietly growing a field that reopens
    # that door.
    display_name: Optional[str] = Field(default=None, max_length=MAX_DISPLAY_NAME)
    email: Optional[str] = Field(default=None, max_length=MAX_EMAIL)
    # True stamps "dismissed, now"; False clears it so the walkthrough runs
    # again on the next sign-in. Replaying it from Settings does neither -- that
    # is a local action and must not re-arm the prompt for a user who already
    # said they were done with it.
    tutorial_dismissed: Optional[bool] = None
    # The column picker's saved state (and any future per-user UI prefs),
    # e.g. {"search_columns": ["phone", "website"]}. Distinguished from
    # "omitted" via model_fields_set in the route, same as `email`, so a
    # display-name-only save can't accidentally wipe it.
    ui_prefs: Optional[dict] = None

    _phi_display_name = field_validator("display_name")(phi_guard.prose_value)
    _phi_ui_prefs = field_validator("ui_prefs")(phi_guard.prose_value)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: Optional[str]) -> Optional[str]:
        return _normalized_contact_email(v)

    @field_validator("ui_prefs")
    @classmethod
    def _bounded_ui_prefs(cls, v: Optional[dict]) -> Optional[dict]:
        if v is not None and len(json.dumps(v, default=str)) > MAX_UI_PREFS_CHARS:
            raise ValueError("That preference set is too large to save")
        return v


class SignInAddressIn(BaseModel):
    # What the person typed into the sign-in form: a username or an email
    # address. Bounded like every other string a client sends.
    identifier: str = Field(max_length=MAX_EMAIL)


class SignInAddressOut(BaseModel):
    # One fixed shape whatever was asked: an
    # account's stored sign-in address, or null when there is no mapping to
    # offer. Never any of the input -- see the route's docstring.
    sign_in: Optional[str] = None


class ForgotPasswordIn(BaseModel):
    # Self-service reset (app/routers/forgot_password.py): what the person
    # typed -- a username or an email -- and the Turnstile token from the
    # widget. Neither is ever stored or echoed.
    identifier: str = Field(max_length=MAX_EMAIL)
    captcha_token: str = Field(default="", max_length=2048)


class ForgotPasswordOut(BaseModel):
    # One fixed sentence, whatever happened to the request -- see the route.
    message: str


class ResetPasswordIn(BaseModel):
    provisioning: Literal["password", "link", "email"] = "password"
    # AUTH_PROVIDER=oidc only: the person's work address, replacing the account's sign-in address before the new
    # setup link is issued (an account from a Supabase installation may hold a made-up one). Checked by
    # app/sign_in_links.py `check_address`.
    email: Optional[str] = Field(default=None, max_length=254)


class ResetPasswordOut(BaseModel):
    temporary_password: Optional[str] = None
    setup_link: Optional[str] = None
    # Same contract as UserCreateOut.email_sent.
    email_sent: Optional[bool] = None


class SimilarOffice(BaseModel):
    """A possible duplicate surfaced while someone types a new office name."""
    id: int
    provider_name: str
    location: str
    specialty: str
    is_closed: bool
    similarity: float
    # A plain reason instead of a
    # percentage for the add-office screen, and the row's street.
    reason: str
    address_line: str


class ValueSuggestion(BaseModel):
    value: str
    similarity: float


class NewValue(BaseModel):
    """A value in a pending request that the directory doesn't have yet."""
    field: str
    value: str
    kind: Literal["specialty", "subspecialty", "location", "region", "insurance"]
    suggestions: list[ValueSuggestion] = []
    # Other pending requests proposing the same value. A steward resolving one
    # of a pair should know the second exists.
    also_pending: int = 0


class ApproveIn(BaseModel):
    """Optional corrections applied to the payload before approval.

    Keys are payload fields; for subspecialty the value replaces the whole
    comma-joined string. Rejecting one bad value should not cost the submitter
    the entire form, so the steward fixes it in place.
    """
    remap: dict[str, str] = {}


class RejectIn(BaseModel):
    """Why the request is being turned down, if the steward says.

    Optional with an empty default, and the route declares `RejectIn()` as its
    own default, so a reject sent with no body at all still works -- the same
    shape ApproveIn uses.

    The reason is stored on the change request's `rejection_reason` column, in
    addition to the notification the submitter receives and the audit record of
    the decision."""
    reason: str = Field(default="", max_length=MAX_REJECTION_REASON)

    # The steward's words, the text rule.
    _markup_reason = field_validator("reason")(markup_guard.text_value)


class NotificationOut(BaseModel):
    """One notification, as its owner reads it.

    No ceilings here: every field is server-built (notifications.py refuses an
    over-size payload at write time), and nothing on this model is ever accepted
    from a client -- notifications are created by the server or not at all.
    """
    model_config = ConfigDict(from_attributes=True)
    id: int
    type: str
    payload: dict
    created_at: datetime
    dismissed_at: Optional[datetime] = None


class AffectedOfficeChange(BaseModel):
    field: str
    before: str
    after: str


class AffectedOffice(BaseModel):
    """One office a request touches, and what would actually change for it."""
    id: int
    provider_name: str
    location: str
    changes: list[AffectedOfficeChange] = []


# --- Support tickets -------------------------------------------------------
#
# `category` and `status` are typed as the enums rather than bounded strings:
# an allow-list is a stricter ceiling than any max_length, and it means an
# unknown value is refused by the schema layer instead of reaching a router
# that has to remember to check. Every free-text field below carries an
# explicit ceiling, per the rule that nothing a client can write reaches a
# column unbounded.


class TicketStatusUpdate(BaseModel):
    """Status is the only field this update can change.

    Deliberately not a general-purpose patch: the subject and category are the
    submitter's words about their own problem, and an admin screen that could
    quietly rewrite them would make the thread an unreliable record of what was
    actually reported.
    """
    status: TicketStatus


class TicketMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    # None once the author's account has been deleted (the column is nulled).
    author_id: Optional[str] = None
    # Resolved per read rather than stored, so a display-name change is
    # reflected in old threads instead of freezing whatever it was that day.
    # For a deleted author it falls back to the name frozen at deletion time.
    author_name: str = ""
    # True when the author is the person who filed the ticket, which is what
    # lets the client tell a reply from the submitter's own follow-up without
    # knowing anyone's id.
    from_submitter: bool = False
    body: str
    created_at: datetime


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    category: TicketCategory
    subject: str
    status: TicketStatus
    # None once the submitter's account has been deleted (the column is nulled).
    user_id: Optional[str] = None
    # Who filed it, for the Master's queue. Empty on a row the caller filed
    # themselves is still correct -- they know who they are. For a deleted
    # submitter it falls back to the name frozen at deletion time.
    submitted_by: str = ""
    message_count: int = 0
    created_at: datetime
    updated_at: Optional[datetime] = None
    # When a Basic or Advanced reviewer flagged this for Master review, and who
    # did. Null on the overwhelming majority of rows; present is what the queue
    # badge and the `escalated` filter read.
    escalated_at: Optional[datetime] = None
    # Resolved per read like `submitted_by`, so a renamed account is reflected
    # rather than frozen at whatever it was on the day.
    escalated_by: str = ""


class TicketDetailOut(TicketOut):
    messages: list[TicketMessageOut] = []

# --- Ages seen ------------------------------------------------------------------


class AgeRangeOut(BaseModel):
    """One stored range as the API returns it. `text` is the formatter's
    words for this one range; `program` is the tag's name for a program row,
    null for an office-wide one (or a person's own). `tag_id` and `tag_type`
    name the exact tag a program row came from, so a client editing that row
    can send it back by id instead of matching it
    to a tag by name -- both null for an office-wide row."""
    min_age_months: int
    under_age_months: Optional[int] = None
    program: Optional[str] = None
    tag_id: Optional[int] = None
    tag_type: Optional[str] = None
    origin: str = ""
    text: str


class ProposedAgesOut(BaseModel):
    """One target office's proposed age set for an add-office, add-offices,
    update or bulk_update request: `before` and
    `after` in the formatter's own words (app/ages.py), never the change
    note's "Adds:"/"Removes:" free text, so the review queue needs no
    payload parsing. `office_id` is null for a site an add-office or
    add-offices request would create -- there is no office yet to load a
    `before` from."""
    office_id: Optional[int] = None
    provider_name: str = ""
    location: str = ""
    before: str = ""
    after: str = ""


class ClinicianAges(BaseModel):
    """A counted clinician's own ranges on an office: a lead, never the
    office's answer."""
    provider_id: int
    full_name: str
    ranges: list[AgeRangeOut] = []


class AgesWorklistItem(WorklistItem):
    """A row of "Ages to confirm": `WorklistItem` (not edited) plus the
    office's Ages text and the one-tap preset keys in the editor's specialty-aware order."""
    ages_text: str
    presets: list[str] = []


class AgesWorklistSection(BaseModel):
    """`total` counts the offices nobody has recorded ages for; `to_confirm` and
    `snoozed` are kept at 0 so the shape the app reads stays the same."""
    total: int
    to_confirm: int
    snoozed: int
    items: list[AgesWorklistItem]


class LabelDecideSection(BaseModel):
    """Always empty: kept so the section the app reads stays in the response."""
    total: int
    snoozed: int
    items: list[WorklistItem]


OfficeOut.model_rebuild()
OfficeGroupOut.model_rebuild()
QualityWorklistsOut.model_rebuild()


# ─── Typed town writes and the clinic's own areas ───────────────────────────
# (app/geo_write.py, app/routers/areas.py).

MAX_TYPED_LOCATION = 120   # 'place:<10 digits>:<key up to 80>' fits with room
MAX_AREA_NAME = 60
MAX_AREA_TOWNS = 500


class _TypedTownBody(BaseModel):
    """`town: 'town:<geoid>'` and optional `place: 'place:<geoid>:<key>'` beside an office's text fields
    Excluded from model_dump, so the routes' field loops never see them; app/geo_write.py reads them
    from the body and answers a plain 400 for a value the reference does not hold."""
    town: Optional[str] = Field(default=None, max_length=MAX_TYPED_LOCATION, exclude=True)
    place: Optional[str] = Field(default=None, max_length=MAX_TYPED_LOCATION, exclude=True)


class OfficeUpdateGeo(OfficeUpdate, _TypedTownBody):
    """PATCH /offices/{id}'s body: OfficeUpdate plus the typed town."""


class OfficeCreateGeo(OfficeCreate, _TypedTownBody):
    """POST /offices' body: OfficeCreate plus the typed town."""


def _clean_area_name(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = _clean_identifier(value)
    if len(value) > MAX_AREA_NAME:
        raise ValueError(f"An area name is at most {MAX_AREA_NAME} characters")
    return value


class AreaCreate(BaseModel):
    """POST /catalog/areas: a name (trimmed, at most 60 characters, unique in the clinic ignoring case) and the
    towns in it as typed ids ('town:<geoid>')."""
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=MAX_AREA_NAME + 40)
    towns: list[Annotated[str, Field(max_length=MAX_TYPED_LOCATION)]] = Field(default=[], max_length=MAX_AREA_TOWNS)

    _clean_name = field_validator("name")(_clean_area_name)
    _phi_name = field_validator("name")(phi_guard.name_value)


class AreaUpdate(BaseModel):
    """PATCH /catalog/areas/{id}: a new name, a new town list (replaces the old one), or both."""
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, max_length=MAX_AREA_NAME + 40)
    towns: Optional[list[Annotated[str, Field(max_length=MAX_TYPED_LOCATION)]]] = Field(
        default=None, max_length=MAX_AREA_TOWNS)

    _clean_name = field_validator("name")(_clean_area_name)
    _phi_name = field_validator("name")(phi_guard.name_value)


class AreaTownOut(BaseModel):
    """One town of an area: its typed id, the reference label, state and county id."""
    id: str
    label: str
    state: str
    county_id: str


class AreaOut(BaseModel):
    """GET/POST/PATCH /catalog/areas: `id` is the typed filter value ('area:<n>'), `area_id` the number the
    PATCH/DELETE path takes; `towns` sorted by label."""
    id: str
    area_id: int
    name: str
    towns: list[AreaTownOut]


# The Standard list read and the batch add (`routers/vocabulary.py`).
MAX_LIBRARY_ADD = 50
MAX_LIBRARY_KEY = 120


class LibraryEntryOut(BaseModel):
    """One standard name: its key, the standard spelling, its kind, its short form, its other standard spellings
    (`also`, for search), and whether the clinic's own list already holds it."""
    key: str
    name: str
    kind: str
    abbreviation: str
    also: list[str] = []
    on_list: bool


class LibraryOut(BaseModel):
    """GET /vocabulary/library: every offerable standard name, by kind, then sort order, then name."""
    entries: list[LibraryEntryOut]


class LibraryAddIn(BaseModel):
    """POST /vocabulary/library/add: 1 to 50 distinct keys from the standard list."""
    model_config = ConfigDict(extra="forbid")
    keys: list[Annotated[str, Field(min_length=1, max_length=MAX_LIBRARY_KEY)]] = Field(
        min_length=1, max_length=MAX_LIBRARY_ADD)

    @field_validator("keys")
    @classmethod
    def _distinct(cls, keys: list[str]) -> list[str]:
        if len(set(keys)) != len(keys):
            raise ValueError("Each name may be sent once.")
        return keys


class LibraryAddOut(BaseModel):
    """The batch add's answer: standard names only (never typed text), and the Undo history entry's id (null
    when every name was already on the list, so nothing was written)."""
    added: list[str]
    already: list[str]
    change_id: Optional[str] = None
