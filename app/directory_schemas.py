"""Response models for the `/directory/*` routes.

Kept separate from `app/schemas.py` on purpose, so schemas.py does not
grow, except `SpecialtyMatch` and `DerivedValues`, which `OfficeOut` also
needs; it imports them from here rather than this module duplicating them.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, BeforeValidator, model_serializer, model_validator

from . import specialist_referred
from .models import Status


def blank_reads_unknown(value):
    """A blank yes/no/unknown answer (a database NULL) reads as "unknown" --
    accurate, and it keeps one NULL row from failing a whole response. The one
    shared rule for every response model that holds a `Status`; request models
    never use it (a client's `null` there still means "leave as is")."""
    return Status.unknown if value is None else value


# A response field that always holds a Status (`OfficeOut.new_patients`,
# `insurance` values): NULL in, "unknown" out.
StatusOut = Annotated[Status, BeforeValidator(blank_reads_unknown)]
# The optional response nodes keep their `= None` default (an absent key
# still answers null); a supplied NULL reads "unknown".
StatusOutOrNull = Annotated[Optional[Status], BeforeValidator(blank_reads_unknown)]


def _leave_out_sealed(data, *keys):
    """Drop each of `keys` whose value is None: a source that
    `directory_search.seal_sources` took out of a clinic caller's answer.
    Absent, not blank, so a clinic answer never carries the key at all. The
    platform's own reads keep the value, so keep the key."""
    if isinstance(data, dict):
        for key in keys:
            if key in data and data[key] is None:
                data.pop(key)
    return data


class TagChip(BaseModel):
    id: int
    type: str
    name: str
    abbreviation: str = ""
    display: str


class TagOrigin(BaseModel):
    level: Literal["person", "office", "place", "practice", "group"]
    people: int = 0
    names: list[str] = []
    # Left out of a clinic caller's answer: None there, the stored address (""
    # for a clinic-made link) in the platform's own reads.
    source_url: Optional[str] = ""

    @model_serializer(mode="wrap")
    def _leave_out_sealed_source(self, handler):
        return _leave_out_sealed(handler(self), "source_url")


class InheritedTagOut(BaseModel):
    tag: TagChip
    origins: list[TagOrigin] = []


class SpecialistReferred(BaseModel):
    """A specialty usually reached through another specialist's referral.
    `note` is exactly "Usually referred by a specialist ({referred_by})"
    (app/specialist_referred.py)."""
    referred_by: str
    note: str


def fill_specialist_referred(data, name_field: str):
    """A `before` validator body: a dict without `specialist_referred` gains
    it from its name (`name_field`) and, when the caller passed one, its
    catalog row's `vocab_key` (read here, never sent: not a field). A value
    the caller set, even None, is kept."""
    if isinstance(data, dict) and "specialist_referred" not in data:
        data = {**data, "specialist_referred": specialist_referred.for_name(
            data.get(name_field), data.get("vocab_key"))}
    return data


class SpecialtyName(BaseModel):
    """One specialty a row offers: the catalog name and whether it is the
    row's main one, plus `specialist_referred` (null when the specialty is not
    on the engine's list), filled from the name when built."""
    name: str
    main: bool = False
    specialist_referred: Optional[SpecialistReferred] = None

    @model_validator(mode="before")
    @classmethod
    def _specialist_referred(cls, data):
        return fill_specialist_referred(data, "name")


class PersonRef(BaseModel):
    id: int
    display: str
    credentials: str = ""
    specialty: str = ""
    carries_match: bool = False
    # The stored NPI ("" when none) and the person's specialties, filled only
    # for an organization with `specialty_links` on. Left out of the JSON when
    # null, so the others answer without them.
    npi: Optional[str] = None
    specialties: Optional[list[SpecialtyName]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            if data.get("npi") is None:
                data.pop("npi", None)
            if data.get("specialties") is None:
                data.pop("specialties", None)
        return data


class SpecialtyMatch(BaseModel):
    tier: int
    reason: str
    label: str
    people: list[str] = []
    people_count: int = 0


class DerivedValues(BaseModel):
    specialty: str = ""
    town: str = ""
    region: str = ""


class RefIdName(BaseModel):
    id: int
    name: str


class OfficeNode(BaseModel):
    id: int
    name: str
    practice: Optional[RefIdName] = None
    specialty: str = ""
    phone: str = ""
    fax: str = ""
    website: str = ""
    new_patients: StatusOutOrNull = None
    is_closed: bool = False
    verified_at: Optional[datetime] = None
    match: Optional[SpecialtyMatch] = None
    context: bool = False
    location: str = ""
    address_line: str = ""
    own_address: bool = False
    people: list[PersonRef] = []
    people_count: int = 0
    # The office alias a name search matched through, for "Formerly <alias>".
    # Optional and left OUT of the JSON when null, so an office with no alias
    # answers without the key.
    matched_alias: Optional[str] = None
    # The office's specialties, filled only for an organization with
    # `specialty_links` on; left out when null like the alias.
    specialties: Optional[list[SpecialtyName]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_alias(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            if data.get("matched_alias") is None:
                data.pop("matched_alias", None)
            if data.get("specialties") is None:
                data.pop("specialties", None)
        return data


class PlaceNode(BaseModel):
    id: int
    name: str
    kind: str = "site"
    address_line: str = ""
    town: str = ""
    state: str = ""
    postal_code: str = ""
    website: str = ""
    match: Optional[SpecialtyMatch] = None
    context_total: int = 0
    offices: list[OfficeNode] = []


class GroupRef(BaseModel):
    id: int
    name: str
    kind: str = "independent"
    website: str = ""
    matched_alias: Optional[str] = None
    match: Optional[SpecialtyMatch] = None
    context_total: int = 0


class PracticeMatchRef(BaseModel):
    id: int
    name: str
    match: Optional[SpecialtyMatch] = None
    context_total: int = 0


class DirectoryEntry(BaseModel):
    kind: Literal["group", "office"]
    best_tier: int
    office_matches: int = 0
    group: Optional[GroupRef] = None
    practice_matches: list[PracticeMatchRef] = []
    places: list[PlaceNode] = []
    # kind "group": the group's offices with no place, as direct children of
    # the group, so every office counted in `office_matches` is a node of the
    # tree.
    offices: list[OfficeNode] = []
    office: Optional[OfficeNode] = None


class LayerGroupRef(BaseModel):
    id: int
    name: str


class LayerPlaceRef(BaseModel):
    address_line: str = ""
    town: str = ""


class LayerMatch(BaseModel):
    layer: Literal["place", "practice", "group"]
    id: int
    name: str
    kind: str = ""
    group: Optional[LayerGroupRef] = None
    place: Optional[LayerPlaceRef] = None
    match: SpecialtyMatch
    offices: list[OfficeNode] = []
    offices_total: int = 0
    offices_in_results: int = 0


class GroupAliasOut(BaseModel):
    alias: str
    kind: str = "former_name"
    in_use_until: Optional[date] = None


class ContactLineOut(BaseModel):
    label: str
    phone: str = ""
    fax: str = ""


class GroupPracticeOut(BaseModel):
    id: int
    name: str
    specialty: str = ""
    website: str = ""
    office_count: int = 0
    contact_lines: list[ContactLineOut] = []
    tags: list[InheritedTagOut] = []
    # The practice's specialties, filled only for an organization with
    # `specialty_links` on; left out when null.
    specialties: Optional[list[SpecialtyName]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("specialties") is None:
            data.pop("specialties", None)
        return data


class GroupPlaceOut(BaseModel):
    id: int
    name: str
    kind: str = "site"
    address_line: str = ""
    town: str = ""
    state: str = ""
    postal_code: str = ""
    office_count: int = 0


class GroupRecord(BaseModel):
    id: int
    name: str
    kind: str = "independent"
    website: str = ""
    verified_at: Optional[datetime] = None
    aliases: list[GroupAliasOut] = []
    practices: list[GroupPracticeOut] = []
    places: list[GroupPlaceOut] = []
    places_total: int = 0
    tags: list[InheritedTagOut] = []


class PlaceOfficeOut(BaseModel):
    id: int
    name: str
    practice: Optional[RefIdName] = None
    specialty: str = ""
    phone: str = ""
    fax: str = ""
    website: str = ""
    new_patients: StatusOutOrNull = None
    is_closed: bool = False
    verified_at: Optional[datetime] = None
    contact_lines: list[ContactLineOut] = []
    people: list[PersonRef] = []
    people_count: int = 0
    tags: list[InheritedTagOut] = []
    # The office's specialties, filled only for an organization with
    # `specialty_links` on; left out when null.
    specialties: Optional[list[SpecialtyName]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("specialties") is None:
            data.pop("specialties", None)
        return data


class PlaceRecord(BaseModel):
    id: int
    name: str
    kind: str = "site"
    address_line: str = ""
    town: str = ""
    state: str = ""
    postal_code: str = ""
    website: str = ""
    verified_at: Optional[datetime] = None
    group: RefIdName
    offices: list[PlaceOfficeOut] = []
    tags: list[InheritedTagOut] = []


class NpiCitationOut(BaseModel):
    # Left out of a clinic caller's answer: the person's NPI still reads
    # "matched in the national NPI registry" with its date there.
    host: Optional[str] = None
    retrieved_at: Optional[datetime] = None
    registry: bool = False

    @model_serializer(mode="wrap")
    def _leave_out_sealed_host(self, handler):
        return _leave_out_sealed(handler(self), "host")


class LicenseOut(BaseModel):
    state: str
    number: str
    status: str = ""
    checked_at: Optional[datetime] = None


class AffiliationOut(BaseModel):
    kind: str
    name: str = ""
    group_id: Optional[int] = None
    facility_id: Optional[int] = None


class WorksAtPlaceRef(BaseModel):
    id: int
    name: str
    town: str = ""


class WorksAtOut(BaseModel):
    office_id: int
    office_name: str
    is_closed: bool = False
    place: Optional[WorksAtPlaceRef] = None
    group: Optional[RefIdName] = None


class PersonTagOut(BaseModel):
    tag: TagChip
    # Left out of a clinic caller's answer, as TagOrigin's.
    source_url: Optional[str] = ""

    @model_serializer(mode="wrap")
    def _leave_out_sealed_source(self, handler):
        return _leave_out_sealed(handler(self), "source_url")


class PersonRecord(BaseModel):
    id: int
    full_name: str
    first_name: str = ""
    last_name: str = ""
    credentials: str = ""
    display: str
    specialty: str = ""
    bio_url: str = ""
    npi: str = ""
    npi_citation: Optional[NpiCitationOut] = None
    verified_at: Optional[datetime] = None
    licenses: list[LicenseOut] = []
    affiliations: list[AffiliationOut] = []
    works_at: list[WorksAtOut] = []
    tags: list[PersonTagOut] = []
    # The person's specialties, filled only for an organization with
    # `specialty_links` on; left out when null.
    specialties: Optional[list[SpecialtyName]] = None

    @model_serializer(mode="wrap")
    def _leave_out_absent_reader_keys(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("specialties") is None:
            data.pop("specialties", None)
        return data


class OfficeDirectory(BaseModel):
    office_id: int
    group: Optional[RefIdName] = None
    practice: Optional[RefIdName] = None
    place: Optional[WorksAtPlaceRef] = None
    people: list[PersonRef] = []
    people_count: int = 0
    contact_lines: list[ContactLineOut] = []
    tags: list[InheritedTagOut] = []
