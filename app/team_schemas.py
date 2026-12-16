"""Request and response shapes for the teams router.

A team member list carries names only, never a mark.
Every request schema takes only its named fields: an `org_id`, a `kind` or an
`updated_at` from a client is never read.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from . import markup_guard

Ceiling = Literal["lite", "staff", "steward"]

MAX_TEAM_NAME = 60
MAX_TEAM_DESCRIPTION = 200
MAX_ID = 64


def _trimmed_name(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("Give the team a name")
    return value


class TeamCreateIn(BaseModel):
    name: str = Field(max_length=MAX_TEAM_NAME)
    description: str = Field(default="", max_length=MAX_TEAM_DESCRIPTION)
    ceiling: Ceiling

    _name = field_validator("name")(_trimmed_name)
    # A team's name is a
    # name, its description free text. A new team only; an edit is checked
    # when the value changes (routers/teams.py update_team).
    _markup_name = field_validator("name")(markup_guard.name_value)
    _markup_description = field_validator("description")(markup_guard.text_value)


class TeamUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=MAX_TEAM_NAME)
    description: Optional[str] = Field(default=None, max_length=MAX_TEAM_DESCRIPTION)
    ceiling: Optional[Ceiling] = None
    preview_token: Optional[str] = Field(default=None, max_length=80)
    destination_team_id: Optional[str] = Field(default=None, max_length=MAX_ID)

    _name = field_validator("name")(_trimmed_name)


class TeamArchiveIn(BaseModel):
    destination_team_id: Optional[str] = Field(default=None, max_length=MAX_ID)


class MembershipIn(BaseModel):
    is_lead: bool = False


class MemberOut(BaseModel):
    user_id: str
    name: str
    granted_role: str
    team_role: Optional[str] = None
    is_lead: bool = False
    can_work: bool = False
    disabled: bool = False


class TeamOut(BaseModel):
    """Everyone gets the first four fields (for filing). Masters also get the
    rest."""
    id: str
    name: str
    kind: str
    takes_tickets: bool
    ceiling: Optional[str] = None
    description: Optional[str] = None
    archived: Optional[bool] = None
    members: Optional[list[MemberOut]] = None
    acting_counts: Optional[dict[str, int]] = None
    open_tickets: Optional[int] = None
    receives: Optional[list[str]] = None
    has_lead: Optional[bool] = None
    updated_at: Optional[datetime] = None


class PreviewPerson(BaseModel):
    user_id: str
    name: str
    team_role_before: Optional[str] = None
    team_role_after: Optional[str] = None
    acting_before: str
    acting_after: str
    loses: list[str] = []
    gains: list[str] = []


class PreviewTicket(BaseModel):
    ticket_id: str
    number: Optional[int] = None
    holder_name: str = ""


class CeilingPreviewOut(BaseModel):
    team_id: str
    team_name: str
    from_ceiling: Optional[str] = None
    to_ceiling: str
    people: list[PreviewPerson] = []
    leads_lost: list[PreviewPerson] = []
    held_tickets: list[PreviewTicket] = []
    open_tickets: int = 0
    routes: list[str] = []
    needs_destination: bool = False
    preview_token: str


class RouteOut(BaseModel):
    category: str
    team_id: Optional[str] = None
    team_name: str = ""
    locked: bool = False
    to_masters: bool = False
