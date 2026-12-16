"""Request and response shapes for the tickets router.

Each request schema takes only its named fields (never more): `org_id`,
`number` and `status` are never accepted from a client, and an unknown field
is ignored, never applied.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import markup_guard

from .models import TicketCategory

TicketState = Literal["open", "in_progress", "waiting", "resolved"]
TriageReason = Literal["belongs_to_other_team", "needs_master_decision", "might_be_app_problem"]

MAX_SUBJECT = 200
MAX_BODY = 4000
MAX_NOTE = 2000
MAX_ID = 64


# --- requests -------------------------------------------------------------------


class AboutIn(BaseModel):
    kind: Literal["office", "change_request"]
    id: str = Field(max_length=MAX_ID)
    version: Optional[int] = Field(default=None, ge=0)


class TicketCreateIn(BaseModel):
    category: TicketCategory
    # Optional: a structured subject is built by the client from an office
    # ("Wrong phone or fax: ..."); left blank, the server uses the category's
    # plain label.
    subject: str = Field(default="", max_length=MAX_SUBJECT)
    body: str = Field(max_length=MAX_BODY)
    team_id: Optional[str] = Field(default=None, max_length=MAX_ID)
    about: Optional[AboutIn] = None
    # A page pattern such as "/offices/:id"; anything off the allow-list is
    # stored as ''.
    context_route: str = Field(default="", max_length=64)
    # The browser's technical details note, shown in the
    # form before send. Any shape is accepted here; app/ticket_tech.py keeps
    # only the allowlisted keys and values, so a bad value never refuses the
    # ticket.
    tech_details: Any = None

    # No tag-shaped text, before any database
    # work (app/ticket_flow.py `_clean` checks every ticket text again).
    _markup = field_validator("subject", "body")(markup_guard.text_value)


class TicketMessageIn(BaseModel):
    body: str = Field(max_length=MAX_BODY)
    kind: Literal["reply", "note"] = "reply"
    ask_raiser: bool = False

    _markup = field_validator("body")(markup_guard.text_value)


class AssignIn(BaseModel):
    user_id: str = Field(max_length=MAX_ID)


class MoveIn(BaseModel):
    team_id: str = Field(max_length=MAX_ID)
    note: str = Field(default="", max_length=MAX_NOTE)

    _markup = field_validator("note")(markup_guard.text_value)


class SendToTriageIn(BaseModel):
    reason: TriageReason
    suggested_team_id: Optional[str] = Field(default=None, max_length=MAX_ID)
    note: str = Field(default="", max_length=MAX_NOTE)

    _markup = field_validator("note")(markup_guard.text_value)


class ResolveIn(BaseModel):
    reply: str = Field(max_length=MAX_BODY)

    _markup = field_validator("reply")(markup_guard.text_value)


class CategoryIn(BaseModel):
    category: TicketCategory


# --- responses ------------------------------------------------------------------


class AboutOut(BaseModel):
    kind: str
    id: Optional[str] = None
    label: str
    can_open: bool


class TicketMessageOut(BaseModel):
    id: int
    kind: Literal["reply", "note"] = "reply"
    author_id: Optional[str] = None
    author_name: str = ""
    # True when the author is the person who filed the ticket (the name the
    # current client already reads).
    from_submitter: bool = False
    # '' once the daily check cleared it; the client reads "Removed by the
    # daily check".
    body: str
    removed: bool = False
    created_at: Optional[datetime] = None


class TicketEventOut(BaseModel):
    id: int
    type: str
    actor_kind: str
    actor_id: Optional[str] = None
    actor_name: str = ""
    from_team_id: Optional[str] = None
    from_team_name: Optional[str] = None
    to_team_id: Optional[str] = None
    to_team_name: Optional[str] = None
    subject_user_id: Optional[str] = None
    subject_user_name: str = ""
    from_value: Optional[str] = None
    to_value: Optional[str] = None
    created_at: Optional[datetime] = None


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    number: Optional[int] = None
    category: str
    category_label: str = ""
    subject: str
    status: TicketState
    team_id: Optional[str] = None
    team_name: str = ""
    team_kind: Optional[str] = None
    team_archived: bool = False
    user_id: Optional[str] = None
    submitted_by: str = ""
    raised_by_app: bool = False
    holder_id: Optional[str] = None
    holder_name: str = ""
    escalated_at: Optional[datetime] = None
    escalated_by: str = ""
    message_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    about: Optional[AboutOut] = None
    context_route: str = ""
    overdue_reason: Optional[str] = None
    rfx_status: Optional[str] = None


class TicketDetailOut(TicketOut):
    messages: list[TicketMessageOut] = []
    # The note sent with the ticket, for its sender and
    # the clinic's Masters only (routers/tickets.py `_tech_for`); null else.
    tech_details: Optional[dict[str, Any]] = None
    events: list[TicketEventOut] = []
    vendor: None = None   # kept null for the web's ticket shape; the vendor strip is gone
    # The actions this caller may take now so the action bar
    # shows only the permitted ones.
    actions: list[str] = []
    # Set on a move out of the caller's queue: "Moved to Prior auth. It
    # leaves your queue."
    notice: str = ""


class QueueCount(BaseModel):
    team_id: str
    name: str
    new: int


class RfxUpdate(BaseModel):
    ticket_id: str
    number: Optional[int] = None
    vendor_status: str
    answered_at: Optional[datetime] = None


class TicketSummaryOut(BaseModel):
    for_me: int
    queues: list[QueueCount] = []
    triage_new: Optional[int] = None
    overdue: Optional[int] = None
    rfx_updates: list[RfxUpdate] = []


class VendorRequestOut(BaseModel):
    id: str
    ticket_id: str
    status: str
    sent_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
