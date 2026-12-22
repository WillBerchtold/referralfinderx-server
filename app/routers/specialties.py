"""
Specialty (single value per office) and subspecialty (comma-separated
tokens per office) catalog admin -- rename/delete/merge with propagation
across every affected office. Every mutating action here snapshots the
org's catalog state first, so it's covered by History/Undo.

A catalog row can be pointed at from several places: an office's
specialty_id, a practice's and a provider's specialty, a subspecialty's
parent specialty, a tag's subspecialty and an office's subspecialty links.
Before a row is deleted, every one of those moves to the row that survives
(a merge, a rename onto an existing name, a delete with a replacement that is
in the catalog) or is cleared (a plain delete), inside the route's one
transaction -- so deleting a value in use never trips a foreign key.
"""
import difflib
import heapq
from collections import Counter
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)
from sqlalchemy import and_, case, exists, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import (
    add_result,
    age_filter,
    clinic_tags,
    directory_search,
    label_follow,
    phi_guard,
    reserved_read,
    snapshots,
    specialist_referred,
    specialty_links,
    tag_search,
    teams_access,
    touch,
    vocabulary,
)
from ..auth import require_role
from ..db import get_db
from ..directory_schemas import SpecialistReferred, fill_specialist_referred
from ..label_follow import AffectedOffices, SpecialtyAffectedOut
from ..models import (
    TAG_TYPES,
    AgeRange,
    FacilityTag,
    GroupTag,
    Office,
    OfficeInsuranceStatus,
    OfficeProvider,
    OfficeSpecialty,
    OfficeSubspecialty,
    OfficeTag,
    Practice,
    PracticeSpecialty,
    PracticeTag,
    Provider,
    ProviderTag,
    Role,
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
    Tag,
    User,
)
from ..schemas import (
    MAX_SPECIALTY,
    AgesWorklistItem,
    AgesWorklistSection,
    LabelDecideSection,
    QualityWorklistsOut,
    WorklistItem,
    WorklistSection,
    _clean_identifier_keep_blank,
)
from ..snapshots import create_snapshot
from ..unique_clash import is_unique_violation

router = APIRouter(tags=["specialties"])


class ValueCount(BaseModel):
    value: str
    # Offices currently carrying this value. Zero is legitimate: a steward can
    # add a value to the catalog before any office uses it, which is how a new
    # service line gets an agreed spelling before the first record needs it.
    count: int


class SpecialtyOption(ValueCount):
    # The catalog row's id when this org's catalog carries the name, so the
    # search page can log `specialty_id` for GET /analytics/demand. Null for a
    # value only office text carries.
    id: int | None = None
    # "Usually referred by a specialist (...)" when the engine's list names
    # this specialty (by the catalog row's vocab_key, its name or an
    # also_named), else null. Always sent.
    specialist_referred: Optional[SpecialistReferred] = None

    @model_validator(mode="before")
    @classmethod
    def _specialist_referred(cls, data):
        return fill_specialist_referred(data, "value")


class SearchTagOption(ValueCount):
    # The tag type when the option has one. Left OUT of the JSON when null,
    # so the default answer stays byte for byte the same.
    type: Optional[str] = None
    # The short form people also use, when the option has one (Physical
    # Therapy carries "PT", so typing "PT" finds it). Left OUT of the JSON
    # when absent, so answers without one stay byte for byte the same --
    # including the default answer and clinics without specialty links and with
    # tags off.
    abbreviation: Optional[str] = None

    # The specialist-referred note for a subspecialty or procedure option
    # the engine's list names (a condition, test or service tag of the same
    # name is not one). Left OUT of the JSON when null, like `type` and
    # `abbreviation`, so the default answer stays byte for byte the same for
    # every other option.
    specialist_referred: Optional[SpecialistReferred] = None

    @model_validator(mode="before")
    @classmethod
    def _specialist_referred(cls, data):
        if isinstance(data, dict) and data.get("type") not in (None, "subspecialty", "procedure"):
            return data
        return fill_specialist_referred(data, "value")

    @model_serializer(mode="wrap")
    def _leave_out_absent_type(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            if data.get("type") is None:
                data.pop("type", None)
            if not data.get("abbreviation"):
                data.pop("abbreviation", None)
            if data.get("specialist_referred") is None:
                data.pop("specialist_referred", None)
        return data


def _new_value_rules(value: Optional[str]) -> Optional[str]:
    """A value this module is about to store -- a created name, a rename's
    `new_value`, a merge's `target_value`, a delete's `replacement` -- passes
    the identifier rules (`schemas.py`): no `<`, `>`, backslash, `..`,
    control bytes or leading `/`; "OB/GYN" still passes. A refusal is a 422
    with one of the rules' fixed sentences, never the value itself. A blank
    is left to the route (a create's own 400; a blank rename or replacement
    clears). The value is returned as sent: each route trims where it does,
    so nothing it stores changes.

    Then the patient-information check under its name rules
    (`phi_guard.NAME_RULES`), the same as every other typed name."""
    _clean_identifier_keep_blank(value)
    phi_guard.check_text("value", value, rules=phi_guard.NAME_RULES)
    return value


class NewValue(BaseModel):
    value: str
    # Subspecialty only. Scopes the value to a parent so the entry form can
    # offer just the ones that belong under the chosen specialty.
    specialty_id: int | None = None

    _rules = field_validator("value")(_new_value_rules)


class CreatedValue(ValueCount):
    # The catalog row's id -- the new row's when created, the existing row's
    # on a duplicate, null when only office text carries the value. Additive:
    # `value` and `count` are unchanged.
    id: int | None = None
    # On a duplicate that only office text carries (`id` is null), the first
    # office (lowest id) carrying the value; null otherwise. Two different
    # names office text carries never answer the same body, even once a
    # scanner strips the value out of both.
    office_id: int | None = None


def _catalog_names(db: Session, model, org_id: str) -> dict[str, str]:
    """Canonical spelling by lowercase key, for the catalog table."""
    return {
        row.name.lower(): row.name
        for row in db.query(model).filter(model.org_id == org_id, model.is_active.is_(True))
    }


def _merged(counts: Counter, catalog: dict[str, str]) -> list[dict]:
    """In-use values and catalog values as one list.

    A value can be in either, both or neither -- the vocabulary is partly
    whatever the office rows contain, so the catalog table is not guaranteed
    to be a superset. Merging on the lowercase key keeps a value that exists
    in both from appearing twice under two spellings.
    """
    out: dict[str, dict] = {}
    for value, n in counts.items():
        out[value.lower()] = {"value": value, "count": n}
    for key, name in catalog.items():
        if key not in out:
            out[key] = {"value": name, "count": 0}
    return sorted(out.values(), key=lambda r: r["value"].lower())


class RenameValue(BaseModel):
    # The old value is a lookup and stays lenient, so an existing odd name can
    # still be renamed away; the new one is stored, so it passes the rules.
    old_value: str
    new_value: str

    _rules = field_validator("new_value")(_new_value_rules)


# A merge runs about 14 queries per source, so an unbounded list would let one steward request hold a pooled
# connection for minutes. 50 covers any merge a person makes in the dialog; each source is at most a stored
# name's length. Sources stay lenient lookups otherwise (no markup rule), so an odd name already stored can still
# be merged away -- only the target is a value this route stores.
MAX_MERGE_SOURCES = 50
MergeSource = Annotated[str, StringConstraints(min_length=1, max_length=MAX_SPECIALTY)]


class MergeValues(BaseModel):
    source_values: list[MergeSource] = Field(max_length=MAX_MERGE_SOURCES)
    target_value: str
    # Whether the target was named among the sources (it is then dropped from them, below).
    _target_named: bool = PrivateAttr(default=False)

    _rules = field_validator("target_value")(_new_value_rules)

    @model_validator(mode="after")
    def _distinct_sources_without_the_target(self):
        """Each source once (a repeated name would pass every 404 check and redo all the work), and never the
        target itself -- the merge dialog sends the target among the sources; it is dropped, not refused, so the
        dialog keeps working. Exact strings: office text matches a source exactly, so two spellings that differ only
        in case are two sources."""
        target = self.target_value.strip()
        self._target_named = any(v.strip() == target for v in self.source_values)
        self.source_values = [v for v in dict.fromkeys(self.source_values) if v.strip() != target]
        return self


# A delete's `replacement` query parameter, under the same rules.
Replacement = Annotated[str, AfterValidator(_new_value_rules)]

# A name already there answers 201 too, exactly as its first create did
# (a scanner compares a replay's status and body with the first's);
# `X-Add-Result: created | existing` tells them apart (app/add_result.py).
_CREATED_RESPONSES = add_result.RESPONSES


# ─── Specialty (single-value field) ──────────────────────────────────────

def _specialty_option_counts(db: Session, org_id: str) -> list[dict]:
    """Each specialty option's count as the number of offices a search for
    it would return under tiers 0-2, by the name rule. A fixed number of
    queries, never one per option: office text (with the practice id a
    blank-text office needs), the practices' seeded specialties, office
    labels, person labels, the subspecialty text through `_tokens`, the
    office specialty links (tier 0, counted under each), the organization
    read for the `release1` switch, and the practice specialty links of the
    blank-text offices' practices (tier 0 beside the seeded specialty). Every
    option is resolved in Python from `names_for`. Label names and listed
    names that are not specialty options (in the text or the catalog) create
    no option.
    """
    office_rows = (
        db.query(Office.id, Office.specialty, Office.practice_id)
        .filter(Office.org_id == org_id, reserved_read.shown(org_id))  # hidden categories (none by default)
        .all()
    )

    practice_ids = {pid for (_, specialty, pid) in office_rows if not specialty and pid is not None}
    practice_specialty_name: dict[int, str] = {}
    if practice_ids:
        rows = (
            db.query(Practice.id, Specialty.name)
            .outerjoin(Specialty, and_(Specialty.org_id == Practice.org_id, Specialty.id == Practice.specialty_id))
            .filter(Practice.org_id == org_id, Practice.id.in_(practice_ids))
            .all()
        )
        practice_specialty_name = {pid: name for pid, name in rows if name}

    office_label_rows = (
        db.query(OfficeTag.office_id, Tag.name)
        .join(Tag, and_(Tag.org_id == OfficeTag.org_id, Tag.id == OfficeTag.tag_id))
        .filter(OfficeTag.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    person_label_rows = (
        db.query(OfficeProvider.office_id, Tag.name)
        .join(Provider, and_(Provider.org_id == org_id, Provider.id == OfficeProvider.provider_id))
        .join(ProviderTag, and_(ProviderTag.org_id == org_id, ProviderTag.provider_id == Provider.id))
        .join(Tag, and_(Tag.org_id == org_id, Tag.id == ProviderTag.tag_id))
        .filter(OfficeProvider.org_id == org_id, Tag.is_active.is_(True))
        .all()
    )
    subspecialty_rows = (
        db.query(Office.id, Office.subspecialty)
        .filter(Office.org_id == org_id, Office.subspecialty != "", reserved_read.shown(org_id))
        .all()
    )
    # An office counts under each specialty it is linked to, as search finds
    # it there at tier 0. Link names are catalog names, already options; an
    # organization with no links reads nothing.
    link_rows = (
        db.query(OfficeSpecialty.office_id, Specialty.name)
        .join(Specialty, and_(Specialty.org_id == OfficeSpecialty.org_id,
                              Specialty.id == OfficeSpecialty.specialty_id))
        .join(Office, and_(Office.org_id == OfficeSpecialty.org_id, Office.id == OfficeSpecialty.office_id))
        .filter(OfficeSpecialty.org_id == org_id, Specialty.org_id == org_id, Office.org_id == org_id,
                OfficeSpecialty.ended_at.is_(None))
        .all()
    )

    # The option universe: the office text values (or, blank, the
    # practice's seeded specialty) plus the catalog -- the same union
    # `_merged` builds, widened by the practices' specialties so a
    # roster-shaped office's practice specialty is a real option even before
    # any office's own text names it.
    option_names: dict[str, str] = {}
    for _, specialty, pid in office_rows:
        value = specialty or practice_specialty_name.get(pid, "")
        if value:
            option_names.setdefault(value.lower(), value)
    # The catalog, read once for both its names and its ids --
    # `_catalog_names`' own query, widened, so the query count stays put.
    # Lowest id per lowercase name, should it ever hold two spellings.
    catalog_ids: dict[str, int] = {}
    for sid, sname in (
        db.query(Specialty.id, Specialty.name)
        .filter(Specialty.org_id == org_id, Specialty.is_active.is_(True))
        .order_by(Specialty.id)
    ):
        option_names.setdefault(sname.lower(), sname)
        catalog_ids.setdefault(sname.lower(), sid)
    # A reserved name (the switch file) is never a pick and has no count,
    # even when the clinic keeps it in its catalog.
    option_names = {k: v for k, v in option_names.items() if not reserved_read.is_reserved_name(v)}

    # The live practice links of the blank-text offices' practices (tier 0
    # beside the seeded specialty, as search finds them). One query, widen
    # only; each name goes through the existing `credit`, never a direct
    # bucket add, so a count matches its search.
    practice_link_rows: list = []

    # The widened names only where `release1_search_applies` -- a held
    # clinic's counts stay plain.
    widen = specialty_links.release1_search_applies(db, org_id)
    if widen and practice_ids:
        practice_link_rows = (
            db.query(PracticeSpecialty.practice_id, Specialty.name)
            .join(Specialty, and_(Specialty.org_id == PracticeSpecialty.org_id,
                                  Specialty.id == PracticeSpecialty.specialty_id))
            .filter(PracticeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    PracticeSpecialty.ended_at.is_(None),
                    PracticeSpecialty.practice_id.in_(practice_ids))
            .all()
        )
    norm_names_by_option = {
        key: {directory_search.normalise(n) for n in directory_search.names_for(name, widen=widen)}
        for key, name in option_names.items()
    }
    counted: dict[str, set[int]] = {key: set() for key in option_names}

    def credit(office_id: int, raw_text: str) -> None:
        if not raw_text:
            return
        norm = directory_search.normalise(raw_text)
        for key, norm_names in norm_names_by_option.items():
            if norm in norm_names:
                counted[key].add(office_id)

    for oid, specialty, pid in office_rows:
        credit(oid, specialty or practice_specialty_name.get(pid, ""))
    if practice_link_rows:
        blank_offices_by_practice: dict[int, list[int]] = {}
        for oid, specialty, pid in office_rows:
            if not specialty and pid is not None:
                blank_offices_by_practice.setdefault(pid, []).append(oid)
        for pid, name in practice_link_rows:
            for oid in blank_offices_by_practice.get(pid, []):
                credit(oid, name)
    for oid, name in office_label_rows:
        credit(oid, name)
    for oid, name in person_label_rows:
        credit(oid, name)
    for oid, name in link_rows:
        credit(oid, name)
    for oid, raw in subspecialty_rows:
        for token in _tokens(raw):
            credit(oid, token)

    return sorted(
        (
            {"value": name, "count": len(counted[key]), "id": catalog_ids.get(key)}
            for key, name in option_names.items()
        ),
        key=lambda r: r["value"].lower(),
    )


@router.get("/specialties", response_model=list[SpecialtyOption])
def list_specialties(
    include_reserved: bool = False,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.lite)),
):
    """The specialty options, each with its count. A hidden category (the
    deployment's list, empty by default) is never one. `include_reserved` (Advanced and up, catalog
    upkeep only) adds the reserved names this clinic keeps in its catalog or
    office text, each `count: 0` and `reserved: true`, so they can still be
    found and removed; the default answer is unchanged in shape."""
    rows = _specialty_option_counts(db, user.org_id)
    # Each option's catalog vocab_key, so the engine's list matches by
    # key as well as by name (one query; `SpecialtyOption` reads the key and
    # never sends it).
    keys = dict(db.query(Specialty.id, Specialty.vocab_key)
                .filter(Specialty.org_id == user.org_id, Specialty.vocab_key.isnot(None)).all())
    if not include_reserved:
        return [{**r, "vocab_key": keys.get(r["id"])} for r in rows]
    if not teams_access.role_at_least(db, user, Role.steward):
        raise HTTPException(403, "Only Advanced and Master see the reserved names.")
    kept: dict[str, dict] = {}
    for sid, name in (db.query(Specialty.id, Specialty.name)
                      .filter(Specialty.org_id == user.org_id, Specialty.is_active.is_(True))
                      .order_by(Specialty.id)):
        if reserved_read.is_reserved_name(name):
            kept.setdefault(name.lower(), {"value": name, "count": 0, "id": sid, "reserved": True})
    for (text,) in (db.query(Office.specialty).filter(Office.org_id == user.org_id, Office.specialty != "")
                    .distinct()):
        if reserved_read.is_reserved_name(text):
            kept.setdefault(text.lower(), {"value": text, "count": 0, "id": None, "reserved": True})
    out = [{**r, "reserved": False} for r in rows] + list(kept.values())
    for r in out:
        r["specialist_referred"] = specialist_referred.for_name(r["value"], keys.get(r["id"]))
    return JSONResponse(sorted(out, key=lambda r: r["value"].lower()))


# ─── Catalog writes take standard names only ─────────────────────────────
# A name new to the clinic's catalog (POST, a delete's survivor, a merge's
# target) must be a vocabulary name, else 409 with one fixed sentence (never
# the typed name). A name the clinic already holds answers as it does.

ASK_TO_ADD = "That name is not on the list. Pick one from the list, or ask for it to be added."
SAME_NAME = "Choose a different name to replace it with."
# A rename onto a standard name the clinic's list already carries under another key.
DIFFERENT_SPECIALTY = "That name is already on your list as a different specialty."
DIFFERENT_SUBSPECIALTY = "That name is already on your list as a different subspecialty."


def _vocab_specialty_entry(name: str):
    """The non-joint, non-reserved specialty entry `name` spells, or None."""
    from .. import vocabulary

    vocab = vocabulary.load()
    key = vocab.exact_key("specialty", name)
    found = vocab.entry(key) if key else None
    if found is None or found.reserved or found.rule == "joint":
        return None
    return found


def _vocab_token_entry(name: str):
    """The non-reserved token entry (any tag kind) `name` spells, or None."""
    from .. import vocabulary

    hits = vocabulary.lookup_token(name)
    if not hits or hits[0].reserved:
        return None
    return hits[0]


def _standard_entry_or_409(name: str, kind: str):
    found = _vocab_specialty_entry(name) if kind == "specialty" else _vocab_token_entry(name)
    if found is None:
        raise HTTPException(409, ASK_TO_ADD)
    return found


def _standard_specialty_row(db: Session, org_id: str, entry, avoid_ids=()) -> Specialty:
    """The clinic's row for `entry`: its keyed row (unless it is one of
    `avoid_ids`, a merge's sources), else the one keyless row of the
    standard name (then keyed), else a new row with the standard name. A
    new row takes the key only when no other row holds it."""
    keyed = db.query(Specialty).filter(
        Specialty.org_id == org_id, Specialty.vocab_key == entry.key).first()
    if keyed is not None and keyed.id not in avoid_ids:
        return keyed
    same = db.query(Specialty).filter(
        Specialty.org_id == org_id, func.lower(Specialty.name) == entry.canonical.lower(),
        Specialty.vocab_key.is_(None)).order_by(Specialty.id).all()
    same = [r for r in same if r.id not in avoid_ids]
    if len(same) == 1:
        if keyed is None:
            same[0].vocab_key = entry.key
        db.flush()
        return same[0]
    row = Specialty(org_id=org_id, name=entry.canonical, vocab_key=entry.key if keyed is None else None)
    db.add(row)
    db.flush()
    return row


def _lock_catalog(db: Session, org_id: str) -> None:
    """Every route that writes the clinic's specialty or subspecialty catalog takes the clinic's list lock first --
    `snapshots.lock_clinic_list`, the one a restore and the batch add take -- so an Undo never interleaves a create,
    rename, delete or merge. Without it, a plain delete landing mid-restore could remove a row the restore then
    updates, and the restore would answer 500 (StaleDataError). Taken before any read, as the restore does; the lock
    is not a write, so every 409 refusal still comes before anything is written."""
    snapshots.lock_clinic_list(db, org_id)


@router.post("/specialties", response_model=CreatedValue, status_code=201, responses=_CREATED_RESPONSES)
def create_specialty(
    body: NewValue, response: Response,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Add a specialty to the catalog without attaching it to an office.

    The vocabulary need not be implicit (a value existing only because some
    office carries it): a steward can agree the spelling first, and staff
    pick it from the list rather than typing a near-miss.

    A name already there answers with the existing value (its stored
    spelling, its office count and its catalog row's id, null when only
    office text carries it); a new name with the new row. Both are 201;
    `X-Add-Result` says `existing` or `created` (app/add_result.py).
    """
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    name = (body.value or "").strip()
    if not name:
        raise HTTPException(400, "Enter a name for the specialty")
    if len(name) > 80:
        raise HTTPException(400, "That name is too long")

    # Case-insensitive, and against both the catalog and what offices already
    # use -- otherwise "Cardiology" can be added a second time as "cardiology"
    # and the filter list shows both.
    existing = db.query(Specialty).filter(
        Specialty.org_id == user.org_id, func.lower(Specialty.name) == name.lower()
    ).order_by(Specialty.id).first()
    in_use = None
    if existing is None:
        in_use = db.query(Office.specialty, Office.id).filter(
            Office.org_id == user.org_id, func.lower(Office.specialty) == name.lower()
        ).order_by(Office.id).first()
    if existing is not None or in_use is not None:
        stored = existing.name if existing is not None else in_use[0]
        text_ids = {
            oid for (oid,) in db.query(Office.id).filter(
                Office.org_id == user.org_id, func.lower(Office.specialty) == stored.lower()
            ).all()
        }
        if existing is not None and specialty_links.release1_search_applies(db, user.org_id):
            # On a `release1` org the count is the number of distinct offices with
            # the text or a live link.
            text_ids |= specialty_links.linked_office_ids(db, user.org_id, [existing.id])
        count = len(text_ids)
        if existing is not None:
            return add_result.existing(response, {"value": stored, "count": count, "id": existing.id,
                                                  "office_id": None})
        return add_result.existing(response, {"value": stored, "count": count, "id": None,
                                              "office_id": in_use[1]})

    # A new name is a standard name or nothing.
    entry = _standard_entry_or_409(name, "specialty")
    before_ids = {i for (i,) in db.query(Specialty.id).filter(Specialty.org_id == user.org_id).all()}
    row = _standard_specialty_row(db, user.org_id, entry)
    if row.id in before_ids:
        # The clinic already holds this standard name (its keyed row, perhaps under its own spelling).
        db.commit()
        return add_result.existing(response, {"value": row.name, "count": len(
            {oid for (oid,) in db.query(Office.id).filter(
                Office.org_id == user.org_id, func.lower(Office.specialty) == row.name.lower()).all()}),
            "id": row.id, "office_id": None})
    name = row.name
    row_id = row.id
    db.commit()
    return add_result.created(response, {"value": name, "count": 0, "id": row_id, "office_id": None})


def _catalog_row(db: Session, model, org_id: str, value: str):
    """The catalog row spelling `value` (case-insensitively), or None."""
    if not (value or "").strip():
        return None
    return db.query(model).filter(
        model.org_id == org_id, func.lower(model.name) == value.strip().lower()).first()


# A history line (`Snapshot.description`) and a refusal name only what is
# stored -- the catalog row the lookup matched, or the exact office text
# it matched -- never the text as typed. A lookup that matches neither
# answers 404 before anything is written. The match rules are the ones
# each route uses to find what it changes: a catalog row
# case-insensitively (`_catalog_row`), a specialty's office text exactly,
# a subspecialty's office token case-insensitively (`_replace_token`).

def _stored_specialty(db: Session, org_id: str, value: str, row=False) -> Optional[str]:
    """The stored spelling `value` names, or None. `row` is the caller's
    `_catalog_row` result when it already has one."""
    if not (value or "").strip():
        return None
    if row is False:
        row = _catalog_row(db, Specialty, org_id, value)
    if row is not None:
        return row.name
    text = db.query(Office.specialty).filter(
        Office.org_id == org_id, Office.specialty == value
    ).order_by(Office.id).first()
    return text[0] if text is not None else None


def _stored_subspecialty(db: Session, org_id: str, value: str) -> Optional[str]:
    """The stored spelling `value` names -- its catalog row, else the first
    office token that `_replace_token` would rewrite -- or None."""
    if not (value or "").strip():
        return None
    row = _catalog_row(db, Subspecialty, org_id, value)
    if row is not None:
        return row.name
    key = value.lower()
    for (raw,) in db.query(Office.subspecialty).filter(
        Office.org_id == org_id, Office.subspecialty != ""
    ).order_by(Office.id).all():
        for token in _tokens(raw):
            if token.lower() == key:
                return token
    return None


# With that 404, a rename/delete/merge whose lookup is found answers 200
# and one that is not answers 404 -- the shape a boolean SQL-injection
# check looks for when "X" and "X AND 1=1" are both stored. So every
# successful body of those six routes carries `change_id`, the id of the
# history entry (Snapshot) the call wrote: no two successful answers are
# ever the same, so a scanner's "true" answer never matches its original.

def _same_name(replacement: str, value: str) -> bool:
    """True when a delete's `replacement` spells the value being deleted. The
    rule `_catalog_row` matches by (trimmed, `lower()` -- as `func.lower` in
    the query), so a case or padded variant is the same row."""
    return bool((replacement or "").strip()) and replacement.strip().lower() == (value or "").strip().lower()


def _same_through_list(entry, value: str, value_row, keyed=None) -> bool:
    """True when the standard entry a replacement spells (an alias such as
    "cardio"), held under no spelling of its own, is the value being deleted:
    the row keyed to the entry (`keyed`, when the clinic has one) is the
    value's row, or with no keyed row the value is the entry's standard name.
    A keyed row other than the value's is another row, and a variant spelled
    apart from its standard name ("Cardio" onto "Cardiology") still merges --
    a variant maps to its standard name."""
    if entry is None:
        return False
    if keyed is not None:
        return value_row is not None and keyed.id == value_row.id
    return _same_name(entry.canonical, value_row.name if value_row is not None else value)


def _held_subspecialty(db: Session, org_id: str, replacement: str):
    """The clinic's catalog row a subspecialty `replacement` names: its own
    spelling, else -- through the standard list, as an alias -- the row
    keyed to that entry, else the row of its standard name. None when the
    clinic holds neither."""
    if not (replacement or "").strip():
        return None
    row = _catalog_row(db, Subspecialty, org_id, replacement)
    if row is not None:
        return row
    entry = _vocab_token_entry(replacement)
    if entry is None:
        return None
    keyed = db.query(Subspecialty).filter(
        Subspecialty.org_id == org_id, Subspecialty.vocab_key == entry.key).order_by(Subspecialty.id).first()
    return keyed if keyed is not None else _catalog_row(db, Subspecialty, org_id, entry.canonical)


def _stored_or_404(found: Optional[str], kind: str) -> str:
    if found is None:
        raise HTTPException(404, f"That {kind} does not exist")
    return found


def _repoint(db: Session, model, org_id: str, old_ids: list[int], new_id: int | None) -> None:
    """Move everything that points at the catalog rows `old_ids` onto `new_id`,
    or clear it when `new_id` is None -- before those rows are deleted.

    Offices rewrite only their text column elsewhere in this module, so
    without this an office's specialty_id would still name the deleted row
    and the delete would fail on its foreign key. Practices, providers and
    tags reach the catalog through composite keys that Postgres sets null on
    delete, but a merge should carry them to the surviving row rather than
    lose them, and SQLite (the suite) does not set them null at all. Scoped
    to the caller's organization, like everything else here.
    """
    if not old_ids:
        return
    if model is Specialty:
        for ref in (Office, Practice, Provider, Subspecialty):
            db.query(ref).filter(ref.org_id == org_id, ref.specialty_id.in_(old_ids)).update(
                {ref.specialty_id: new_id}, synchronize_session=False)
        # Specialty links move with the row (a survivor already linked keeps
        # its one link) or, on a plain delete, are dropped and each row's main
        # moves to another specialty it offers. All four link tables. Explicit
        # here, so SQLite (no cascade) and Postgres (ON DELETE CASCADE) end the
        # same way.
        if new_id is None:
            specialty_links.drop_links_to(db, org_id, old_ids)
        else:
            specialty_links.move_links(db, org_id, old_ids, new_id)
        return

    db.query(Tag).filter(Tag.org_id == org_id, Tag.subspecialty_id.in_(old_ids)).update(
        {Tag.subspecialty_id: new_id}, synchronize_session=False)
    # A subspecialty's own specialty links
    # (`subspecialty_specialties`, keyed by subspecialty row) move or drop
    # with the subspecialty row, like `office_subspecialties` below. The
    # survivor never ends with two mains or an ended main: only a live link
    # holds the main slot, a moved main is demoted when the survivor already
    # has a live main, and a dropped live main promotes a live duplicate
    # only when no live main remains. When the survivor gains a live main,
    # its `Subspecialty.specialty_id` follows it, so the scoping column never
    # drifts from the links.
    sub_links = db.query(SubspecialtySpecialty).filter(SubspecialtySpecialty.org_id == org_id)
    if new_id is None:
        sub_links.filter(SubspecialtySpecialty.subspecialty_id.in_(old_ids)).delete(synchronize_session=False)
    else:
        for old_id in old_ids:
            olds = sub_links.filter(SubspecialtySpecialty.subspecialty_id == old_id).all()
            if not olds:
                continue
            have = {
                link.specialty_id: link
                for link in sub_links.filter(SubspecialtySpecialty.subspecialty_id == new_id).all()
            }
            survivor_has_main = any(
                link.is_main and link.ended_at is None for link in have.values())
            for link in olds:
                dupe = have.get(link.specialty_id)
                if dupe is not None:
                    if link.ended_at is None and dupe.ended_at is not None:
                        # Live onto ended: reopen the duplicate -- never
                        # delete a live offering onto an ended row. An ended
                        # old link drops silently; its duplicate stays as is.
                        dupe.ended_at = None
                    if (link.is_main and link.ended_at is None and not survivor_has_main
                            and not dupe.is_main and dupe.ended_at is None):
                        dupe.is_main = True
                        survivor_has_main = True
                    db.delete(link)
                else:
                    link.subspecialty_id = new_id
                    if link.is_main and (link.ended_at is not None or survivor_has_main):
                        link.is_main = False
                    elif link.is_main:
                        survivor_has_main = True
                    have[link.specialty_id] = link
            db.flush()
        mains = sub_links.filter(SubspecialtySpecialty.subspecialty_id == new_id,
                                 SubspecialtySpecialty.is_main.is_(True),
                                 SubspecialtySpecialty.ended_at.is_(None)).order_by(
            SubspecialtySpecialty.position, SubspecialtySpecialty.specialty_id).all()
        if mains:
            survivor = db.query(Subspecialty).filter(
                Subspecialty.org_id == org_id, Subspecialty.id == new_id).first()
            if survivor is not None and survivor.specialty_id != mains[0].specialty_id:
                survivor.specialty_id = mains[0].specialty_id
                db.flush()
    org_offices = select(Office.id).where(Office.org_id == org_id)
    links = db.query(OfficeSubspecialty).filter(OfficeSubspecialty.office_id.in_(org_offices))
    if new_id is None:
        links.filter(OfficeSubspecialty.subspecialty_id.in_(old_ids)).delete(synchronize_session=False)
        return
    survivor_offices = select(OfficeSubspecialty.office_id).where(OfficeSubspecialty.subspecialty_id == new_id)
    for old_id in old_ids:
        # An office already linked to the survivor keeps that one link: the
        # old one would become its duplicate.
        links.filter(OfficeSubspecialty.subspecialty_id == old_id,
                     OfficeSubspecialty.office_id.in_(survivor_offices)).delete(synchronize_session=False)
        links.filter(OfficeSubspecialty.subspecialty_id == old_id).update(
            {OfficeSubspecialty.subspecialty_id: new_id}, synchronize_session=False)


def _catalog_rename(db: Session, model, org_id: str, old: str, new: str) -> None:
    """Keep the catalog row in step with a rename applied to offices.

    Without this a rename moves every office onto the new spelling and leaves
    the old one sitting in the catalog, so the picker offers a value nothing
    uses -- which is exactly the near-duplicate the rename was undoing.
    """
    row = db.query(model).filter(
        model.org_id == org_id, func.lower(model.name) == old.strip().lower()).first()
    if row is None:
        return
    clash = db.query(model).filter(
        model.org_id == org_id, func.lower(model.name) == new.strip().lower(),
        model.id != row.id).first()
    if clash is not None:
        # The target already exists: renaming onto it is a merge, so the source
        # row goes rather than becoming a duplicate, and what pointed at it now
        # points at the target.
        _repoint(db, model, org_id, [row.id], clash.id)
        db.delete(row)
    else:
        row.name = new.strip()


def _catalog_remove(db: Session, model, org_id: str, value: str, survivor=None) -> None:
    """Delete the catalog rows spelling `value`. What pointed at them moves to
    `survivor` (a merge, or a delete with a replacement) or is cleared (a plain
    delete). The survivor itself is never deleted, even when it is one of the
    values named: merging "Cardiology" and "Cardio" into "Cardiology" keeps it."""
    q = db.query(model.id).filter(model.org_id == org_id, func.lower(model.name) == value.strip().lower())
    if survivor is not None:
        q = q.filter(model.id != survivor.id)
    ids = [row_id for (row_id,) in q.all()]
    if not ids:
        return
    _repoint(db, model, org_id, ids, survivor.id if survivor is not None else None)
    db.query(model).filter(model.id.in_(ids)).delete(synchronize_session=False)


@router.get("/specialties/{value}/affected", response_model=SpecialtyAffectedOut)
def specialty_affected(value: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    # A hidden (reserved) office is never named or counted here, as
    # everywhere a clinic reads.
    shown = reserved_read.shown(user.org_id)
    offices = db.query(Office).filter(Office.org_id == user.org_id, Office.specialty == value, shown).all()
    # An office linked to the catalog row without carrying its name as text
    # is affected too, so the preview counts what the delete touches.
    # Nothing changes for an organization with no links.
    row = _catalog_row(db, Specialty, user.org_id, value)
    if row is not None:
        seen = {o.id for o in offices}
        link_only = specialty_links.linked_office_ids(db, user.org_id, [row.id]) - seen
        if link_only:
            offices += (
                db.query(Office).filter(Office.org_id == user.org_id, Office.id.in_(link_only), shown)
                .order_by(Office.id).all()
            )
    same_named = label_follow.left_behind(db, user.org_id, [value])
    return {
        "count": len(offices),
        "offices": [{"id": o.id, "provider_name": o.provider_name} for o in offices],
        "same_named": same_named,
    }


def _specialty_office_ids(db: Session, org_id: str, value: str, row) -> set[int]:
    """Offices whose text names `value`, or whose `specialty_id` already
    points at its catalog row -- selected *before* the mutation, for
    `touch.stamp_rows` below."""
    q = db.query(Office.id).filter(Office.org_id == org_id, Office.specialty == value)
    ids = {oid for (oid,) in q.all()}
    if row is not None:
        ids |= {
            oid for (oid,) in db.query(Office.id).filter(
                Office.org_id == org_id, Office.specialty_id == row.id
            ).all()
        }
        # An office linked to the row changes too.
        ids |= specialty_links.linked_office_ids(db, org_id, [row.id])
    return ids


def _refuse_if_hidden_offices_carry(db: Session, org_id: str, value: str, row, stored: str) -> None:
    """A delete, rename or merge of a specialty name rewrites the text of
    every office carrying it, hidden ones included -- and an office left with
    no specialty is shown again. So while any hidden (reserved) office still
    carries the name, the change is refused (409), saying how many and that
    they are hidden, never which."""
    ids = _specialty_office_ids(db, org_id, value, row)
    if not ids:
        return
    n = (db.query(func.count(Office.id))
         .filter(Office.org_id == org_id, Office.id.in_(ids), ~reserved_read.shown(org_id)).scalar() or 0)
    if n:
        offices = "office still uses" if n == 1 else "offices still use"
        raise HTTPException(
            409,
            f"{n} {offices} {stored!r}, and they are hidden because it is a reserved category. "
            "The name stays as it is so they stay hidden.",
        )


def _specialty_linked_ids(db: Session, org_id: str, model, row_ids: list[int]) -> list[int]:
    """Rows of `model` (a practice or provider here) carrying one of
    `row_ids` -- through the main column OR any live link to it, so a row
    whose non-main link moved is stamped like a link-only office already is.
    Ended-only links do not count."""
    if not row_ids:
        return []
    ids = {
        rid for (rid,) in db.query(model.id).filter(
            model.org_id == org_id, model.specialty_id.in_(row_ids)
        ).all()
    }
    link_model, column = specialty_links.LINKS[model]
    ids |= {
        rid for (rid,) in db.query(model.id)
        .join(link_model, and_(getattr(link_model, column) == model.id,
                               link_model.org_id == model.org_id))
        .filter(model.org_id == org_id, link_model.specialty_id.in_(row_ids),
                link_model.ended_at.is_(None)).all()
    }
    return sorted(ids)


def _is_pure_rename(db: Session, org_id: str, old_value: str, new_value: str, old_row, clash_row) -> bool:
    """A pure rename: judged on everything that carries the name, catalog
    rows AND office text.

    - Something carries the old name: its catalog row, or an office whose
      specialty text is the old value (the rows this rename rewrites). A
      rename of office-only text therefore carries its labels along under
      the new name rather than orphaning them.
    - Nothing else carries the new name: no other catalog row, and no
      office's specialty text, compared lower-cased. A rename onto a name
      some office already carries as text is not pure, so it never rewrites
      an unrelated label onto that text. A case-only rename is still pure:
      the offices carrying the name in another case are the same name.
    - A rename to a blank name carries nothing (it clears, like a delete)."""
    old_key = (old_value or "").strip().lower()
    new_key = (new_value or "").strip().lower()
    if not new_key:
        return False
    carried = old_row is not None or db.query(
        exists().where(Office.org_id == org_id, Office.specialty == old_value)
    ).scalar()
    if not carried:
        return False
    if clash_row is not None and (old_row is None or clash_row.id != old_row.id):
        return False
    if new_key != old_key:
        taken_by_text = db.query(exists().where(
            Office.org_id == org_id,
            func.lower(func.trim(func.coalesce(Office.specialty, ""))) == new_key,
        )).scalar()
        if taken_by_text:
            return False
    return True


@router.patch("/specialties/rename")
def rename_specialty(
    body: RenameValue, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    try:
        return _rename_specialty(body, db, user)
    except IntegrityError as exc:
        # Two renames onto one label at once can both pass
        # `check_rename_collision`; the tag's name key then refuses the second.
        # Roll back and run once more, so it answers the same 409 a single
        # rename gets.
        db.rollback()
        if not is_unique_violation(exc, "uq_tags_org_type_name"):
            raise
    return _rename_specialty(body, db, user)


def _rename_specialty(body: RenameValue, db: Session, user: User):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    old_row = _catalog_row(db, Specialty, user.org_id, body.old_value)
    stored_old = _stored_or_404(_stored_specialty(db, user.org_id, body.old_value, old_row), "specialty")
    _refuse_if_hidden_offices_carry(db, user.org_id, body.old_value, old_row, stored_old)
    clash_row = _catalog_row(db, Specialty, user.org_id, body.new_value)
    # A rename never mints a name -- a new name the clinic does not hold yet
    # is a standard name, checked before anything is written.
    if ((body.new_value or "").strip() and body.new_value.strip().lower() != stored_old.strip().lower()
            and _vocab_specialty_entry(body.new_value) is None and clash_row is None):
        raise HTTPException(409, ASK_TO_ADD)
    # A rename never mints a variant spelling, and a keyed row never ends up under another specialty's
    # name. Onto a row the list already holds (the typed text, the entry's key or its standard spelling) it merges
    # into that row as it is -- refused when the moving row is keyed to another entry (no merge in a rename);
    # otherwise the standard spelling is written, and a keyed row takes the entry's key.
    rekey = None
    entry = _vocab_specialty_entry(body.new_value) if (body.new_value or "").strip() else None
    if entry is not None:
        target = clash_row if clash_row is not None and (old_row is None or clash_row.id != old_row.id) else None
        if target is None:   # one statement: the entry's keyed row first, else its standard spelling
            found = [r for r in db.query(Specialty).filter(
                Specialty.org_id == user.org_id,
                or_(Specialty.vocab_key == entry.key,
                    func.lower(Specialty.name) == entry.canonical.lower())).order_by(Specialty.id).all()
                if old_row is None or r.id != old_row.id]
            target = next((r for r in found if r.vocab_key == entry.key), found[0] if found else None)
        if old_row is not None and old_row.vocab_key not in (None, entry.key):
            if target is not None:
                raise HTTPException(409, DIFFERENT_SPECIALTY)
            rekey = entry.key
        written = target.name if target is not None else entry.canonical
        if body.new_value != written:
            body = RenameValue(old_value=body.old_value, new_value=written)
            clash_row = _catalog_row(db, Specialty, user.org_id, body.new_value)
    is_pure_rename = _is_pure_rename(db, user.org_id, body.old_value, body.new_value, old_row, clash_row)
    if is_pure_rename:
        # Checked before anything is written -- the snapshot itself writes.
        # Given the stored spelling, so a refusal names that, never the typed
        # text; the check matches case-insensitively, so it finds the same rows.
        label_follow.check_rename_collision(db, user.org_id, stored_old, body.new_value)

    clinic_tags.org_row(db, user.org_id)
    snap = create_snapshot(db, user.org_id, "rename_specialty", f"{stored_old!r} -> {body.new_value!r}", user.id)
    at = datetime.now(timezone.utc)

    office_ids = _specialty_office_ids(db, user.org_id, body.old_value, old_row)
    practice_ids = _specialty_linked_ids(db, user.org_id, Practice, [old_row.id] if old_row else [])
    provider_ids = _specialty_linked_ids(db, user.org_id, Provider, [old_row.id] if old_row else [])

    n = db.query(Office).filter(
        Office.org_id == user.org_id, Office.specialty == body.old_value
    ).update({Office.specialty: body.new_value}, synchronize_session=False)
    _catalog_rename(db, Specialty, user.org_id, body.old_value, body.new_value)
    if rekey is not None:   # nothing else on the list spells it, so the row was renamed, not merged away
        old_row.vocab_key = rekey

    carried = None
    kind = "rename"
    if is_pure_rename:
        carried = label_follow.follow_rename(db, user.org_id, body.old_value, body.new_value, user, at=at)
    else:
        kind = "rename_onto"

    touch.stamp_rows(db, Office, user.org_id, office_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Practice, user.org_id, practice_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Provider, user.org_id, provider_ids, "specialty", user, at=at)

    left_as_is = None if is_pure_rename else label_follow.left_behind(db, user.org_id, [body.old_value])
    db.commit()
    return {"affected": n, "kind": kind, "carried": carried, "left_as_is": left_as_is, "change_id": snap.id}


@router.delete("/specialties/{value}")
def delete_specialty(
    value: str, replacement: Replacement = "",
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    value_row = _catalog_row(db, Specialty, user.org_id, value)
    stored = _stored_or_404(_stored_specialty(db, user.org_id, value, value_row), "specialty")
    _refuse_if_hidden_offices_carry(db, user.org_id, value, value_row, stored)
    # A survivor new to the catalog is a standard name, checked before anything is written.
    survivor_entry = _vocab_specialty_entry(replacement) if replacement else None
    # A replacement naming the value itself -- its spelling, or through the
    # standard list an alias of it ("cardio" for Cardiology) -- is no
    # survivor: refused before any history entry or stamp is written. A replacement the clinic holds as its own row is that row.
    if _same_name(replacement, value) or (
            survivor_entry is not None and _catalog_row(db, Specialty, user.org_id, replacement) is None
            and _same_through_list(survivor_entry, value, value_row, keyed=db.query(Specialty).filter(
                Specialty.org_id == user.org_id, Specialty.vocab_key == survivor_entry.key).first())):
        raise HTTPException(409, SAME_NAME)
    if replacement and survivor_entry is None and _catalog_row(db, Specialty, user.org_id, replacement) is None:
        raise HTTPException(409, ASK_TO_ADD)
    if not replacement:
        # A plain delete refuses when any practice or provider still points at
        # the row as their main specialty -- their offices could no longer be
        # found.
        n_practices = (
            db.query(Practice).filter(Practice.org_id == user.org_id, Practice.specialty_id == value_row.id).count()
            if value_row else 0
        )
        n_providers = (
            db.query(Provider).filter(Provider.org_id == user.org_id, Provider.specialty_id == value_row.id).count()
            if value_row else 0
        )
        if n_practices or n_providers:
            raise HTTPException(
                409,
                f"{n_practices} practices and {n_providers} people have "
                f"{stored!r} as their main specialty. Merge it into another specialty instead of "
                "deleting it, so their offices can still be found.",
            )

    # Computed while the catalog row (and its scoped subspecialties) still
    # exist -- neither a label nor a token is touched by this route, so this
    # reads the same before or after the delete.
    left_as_is = label_follow.left_behind(db, user.org_id, [value])

    target_desc = repr(replacement) if replacement else "(cleared)"
    snap = create_snapshot(db, user.org_id, "delete_specialty", f"{stored!r} -> {target_desc}", user.id)
    at = datetime.now(timezone.utc)

    survivor = None
    if replacement:
        survivor = _catalog_row(db, Specialty, user.org_id, replacement)
        if survivor is None:
            # Create the missing replacement row first, so _repoint moves ids onto
            # it rather than clearing them: the standard name's row (never the row
            # being deleted).
            survivor = _standard_specialty_row(
                db, user.org_id, survivor_entry, avoid_ids={value_row.id} if value_row else ())

    office_ids = _specialty_office_ids(db, user.org_id, value, value_row)
    practice_ids = _specialty_linked_ids(db, user.org_id, Practice, [value_row.id] if value_row else [])
    provider_ids = _specialty_linked_ids(db, user.org_id, Provider, [value_row.id] if value_row else [])

    # The survivor's stored spelling, never a typed alias of it ("cardio"), as
    # for subspecialties; clinics whose saves write links retext again below.
    n = db.query(Office).filter(
        Office.org_id == user.org_id, Office.specialty == value
    ).update({Office.specialty: survivor.name if survivor is not None else replacement},
             synchronize_session=False)
    _catalog_remove(db, Specialty, user.org_id, value, survivor=survivor)
    # The text follows the live main link.
    label_follow.retext_offices_to_main_link(db, user.org_id, office_ids)

    touch.stamp_rows(db, Office, user.org_id, office_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Practice, user.org_id, practice_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Provider, user.org_id, provider_ids, "specialty", user, at=at)

    for entry in left_as_is.scoped:
        if survivor is not None:
            entry.parent = "moved"
        else:
            # Computed after `_catalog_remove` -- "kept" when another live parent
            # remains, else "cleared".
            remaining = db.query(SubspecialtySpecialty).filter(
                SubspecialtySpecialty.org_id == user.org_id,
                SubspecialtySpecialty.subspecialty_id == entry.id,
                SubspecialtySpecialty.ended_at.is_(None)).count()
            entry.parent = "kept" if remaining else "cleared"
    db.commit()
    return {"affected": n, "kind": "delete", "carried": None, "left_as_is": left_as_is, "change_id": snap.id}


@router.post("/specialties/merge")
def merge_specialties(
    body: MergeValues, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    # Every source must name something stored, checked before the target row
    # below is written; the history line lists those stored spellings.
    stored_sources = [
        _stored_or_404(_stored_specialty(db, user.org_id, source), "specialty")
        for source in body.source_values
    ]
    # A merge renames each source into the target: the same refusal.
    for source, stored_source in zip(body.source_values, stored_sources):
        _refuse_if_hidden_offices_carry(db, user.org_id, source,
                                        _catalog_row(db, Specialty, user.org_id, source), stored_source)
    at = datetime.now(timezone.utc)
    target = _catalog_row(db, Specialty, user.org_id, body.target_value)
    if target is None:
        # Create the missing target row first, so _repoint moves ids onto it
        # rather than clearing them: only a standard name, and never one of the
        # sources' rows (a new row then carries the key).
        target_entry = _standard_entry_or_409(body.target_value, "specialty")
        source_row_ids = {r.id for r in (_catalog_row(db, Specialty, user.org_id, sv)
                                         for sv in body.source_values) if r is not None}
        target = _standard_specialty_row(db, user.org_id, target_entry, avoid_ids=source_row_ids)

    source_rows = [_catalog_row(db, Specialty, user.org_id, s) for s in body.source_values]
    source_ids = [r.id for r in source_rows if r is not None]

    office_ids: set[int] = set()
    for source, row in zip(body.source_values, source_rows):
        office_ids |= _specialty_office_ids(db, user.org_id, source, row)
    practice_ids = _specialty_linked_ids(db, user.org_id, Practice, source_ids)
    provider_ids = _specialty_linked_ids(db, user.org_id, Provider, source_ids)
    # Computed while the source catalog rows (and their scoped subspecialties)
    # still exist -- no label or token is touched by this route.
    left_as_is = label_follow.left_behind(db, user.org_id, body.source_values)

    snap = create_snapshot(db, user.org_id, "merge_specialties", f"{stored_sources} -> {body.target_value!r}", user.id)
    # The merge carries `vocab_key` -- the survivor keeps
    # its own, else takes the first source's. Read before `_catalog_remove`
    # deletes the sources, set after, so the partial unique index never sees
    # the key twice in one org.
    source_keys = [r.vocab_key for r in source_rows if r is not None]
    for source in body.source_values:
        _catalog_remove(db, Specialty, user.org_id, source, survivor=target)
    if target.vocab_key is None:
        target.vocab_key = next((k for k in source_keys if k), None)
    # A target the dialog named among the sources was dropped from them, but its offices are still
    # counted (and their text written to the target's exact spelling), so `affected` counts them too.
    n = db.query(Office).filter(
        Office.org_id == user.org_id,
        Office.specialty.in_(body.source_values + ([body.target_value] if body._target_named else [])),
    ).update({Office.specialty: body.target_value}, synchronize_session=False)
    # The text follows the live main link.
    label_follow.retext_offices_to_main_link(db, user.org_id, office_ids)

    touch.stamp_rows(db, Office, user.org_id, office_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Practice, user.org_id, practice_ids, "specialty", user, at=at)
    touch.stamp_rows(db, Provider, user.org_id, provider_ids, "specialty", user, at=at)

    for entry in left_as_is.scoped:
        entry.parent = "moved"
    db.commit()
    return {"affected": n, "kind": "merge", "carried": None, "left_as_is": left_as_is, "change_id": snap.id}


# ─── Subspecialty (comma-separated token field) ──────────────────────────

def _tokens(raw: str) -> list[str]:
    return [t.strip() for t in (raw or "").split(",") if t.strip()]


def _replace_token(raw: str, old_value: str, new_value: str) -> tuple[str, bool]:
    """Replace/remove a single token within a comma-separated cell, leaving every
    other token untouched."""
    tokens = _tokens(raw)
    if old_value.lower() not in [t.lower() for t in tokens]:
        return raw or "", False
    replaced = []
    for t in tokens:
        if t.lower() == old_value.lower():
            if new_value:
                replaced.append(new_value)
        else:
            replaced.append(t)
    seen, deduped = set(), []
    for t in replaced:
        if t.lower() not in seen:
            seen.add(t.lower())
            deduped.append(t)
    return ", ".join(deduped), True


@router.get("/subspecialties", response_model=list[SearchTagOption],
            responses={400: {"description": "A bad scope or tag_type, in plain words"}})
def list_subspecialties(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_role(Role.lite))):
    # `scope` and `tag_type` are read by hand so a bad one answers 400 in
    # plain words -- a declared `Query(...)` would answer 422. Without
    # `scope` this is the plain body.
    params = request.query_params
    scopes = params.getlist("scope")
    tag_types = params.getlist("tag_type")
    if len(scopes) > 1 or (scopes and scopes[0] != "search"):
        raise HTTPException(400, "scope must be search")
    if len(tag_types) > 1 or (tag_types and tag_types[0] not in TAG_TYPES):
        raise HTTPException(
            400,
            "tag_type must be one of: subspecialty, procedure, condition, "
            "test, service")
    scope = scopes[0] if scopes else None
    tag_type = tag_types[0] if tag_types else None
    if scope is None:
        if tag_type is not None:
            raise HTTPException(400, "Use tag_type with scope=search")
        counts = Counter()
        for (raw,) in db.query(Office.subspecialty).filter(
                Office.org_id == user.org_id, reserved_read.shown(user.org_id)).all():
            counts.update(_tokens(raw))
        catalog = _catalog_names(db, Subspecialty, user.org_id)
        if specialty_links.release1_search_applies(db, user.org_id):
            # On a `release1` org the pickers' list also names the clinic's active keyed
            # tags of every tag kind, once per name, with their token counts (0 when unused).
            for (name,) in db.query(Tag.name).filter(
                    Tag.org_id == user.org_id, Tag.is_active.is_(True), Tag.vocab_key.isnot(None)
            ).order_by(Tag.id).all():
                catalog.setdefault(name.lower(), name)
        # A reserved token typed in an office's cell is no list value here either,
        # as in `scope=search`; a catalog row's own name stays. Other values and counts are unchanged.
        catalog_norms = {vocabulary.normalise(name) for name in catalog.values()}
        reserved = tag_search.reserved_checker()
        return [row for row in _merged(counts, catalog)
                if vocabulary.normalise(row["value"]) in catalog_norms or not reserved(row["value"])]
    if tag_search.links_apply(db, user.org_id):
        return tag_search.search_tag_options(
            db, user.org_id, tag_type=tag_type, widen=True)
    counts = Counter()
    for (raw,) in db.query(Office.subspecialty).filter(
            Office.org_id == user.org_id, reserved_read.shown(user.org_id)).all():
        counts.update(_tokens(raw))
    return tag_search.search_tag_options(
        db, user.org_id, tag_type=tag_type, widen=False,
        held_rows=_merged(counts, _catalog_names(db, Subspecialty, user.org_id)))


@router.post("/subspecialties", response_model=CreatedValue, status_code=201, responses=_CREATED_RESPONSES)
def create_subspecialty(
    body: NewValue, response: Response,
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Add a subspecialty to the catalog, optionally scoped to a specialty.

    A name already there answers with the existing value, as
    `create_specialty` does (201, `X-Add-Result: existing`); a new name
    answers 201, `X-Add-Result: created`."""
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    name = (body.value or "").strip()
    if not name:
        raise HTTPException(400, "Enter a name for the subspecialty")
    if len(name) > 80:
        raise HTTPException(400, "That name is too long")
    if "," in name:
        # Subspecialties are stored comma-joined on the office, so a comma in a
        # single value would split it into two on the next read.
        raise HTTPException(400, "A subspecialty name cannot contain a comma")

    existing = db.query(Subspecialty).filter(
        Subspecialty.org_id == user.org_id, func.lower(Subspecialty.name) == name.lower()
    ).order_by(Subspecialty.id).first()
    in_use = None
    in_use_office = None
    count = 0
    for raw, office_id in db.query(Office.subspecialty, Office.id).filter(
        Office.org_id == user.org_id
    ).order_by(Office.id).all():
        for token in _tokens(raw):
            if token.lower() == name.lower():
                if in_use is None:
                    in_use, in_use_office = token, office_id
                count += 1
                break
    if existing is not None or in_use is not None:
        if existing is not None:
            return add_result.existing(response, {"value": existing.name, "count": count, "id": existing.id,
                                                  "office_id": None})
        return add_result.existing(response, {"value": in_use, "count": count, "id": None,
                                              "office_id": in_use_office})

    parent = None
    if body.specialty_id is not None:
        parent = db.query(Specialty).filter(
            Specialty.id == body.specialty_id, Specialty.org_id == user.org_id
        ).first()
        if parent is None:
            raise HTTPException(404, "That specialty does not exist")

    # A new name is a standard name (any tag kind) or nothing. A subspecialty entry's
    # keyed row answers as existing; a new row takes the standard spelling and, when free, the key.
    entry = _standard_entry_or_409(name, "subspecialty")
    keyed = db.query(Subspecialty).filter(
        Subspecialty.org_id == user.org_id, Subspecialty.vocab_key == entry.key).first()
    if keyed is not None:
        return add_result.existing(response, {"value": keyed.name, "count": count, "id": keyed.id,
                                              "office_id": None})
    name = entry.canonical
    row = Subspecialty(org_id=user.org_id, name=name, specialty_id=parent.id if parent else None,
                       vocab_key=entry.key if entry.kind == "subspecialty" else None)
    db.add(row)
    db.flush()
    if parent is not None and specialty_links.save_paths_write_links(db, user.org_id):
        # With a parent, the main `subspecialty_specialties` link is written
        # through the link writer; a clinic without specialty links writes no link.
        specialty_links.set_specialty_ids(db, user.org_id, row, [parent.id], main_id=parent.id)
    row_id = row.id
    db.commit()
    return add_result.created(response, {"value": name, "count": 0, "id": row_id, "office_id": None})


@router.get("/subspecialties/{value}/affected", response_model=AffectedOffices)
def subspecialty_affected(
    value: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    offices = db.query(Office).filter(Office.org_id == user.org_id, reserved_read.shown(user.org_id)).all()
    matched = [o for o in offices if value.lower() in [t.lower() for t in _tokens(o.subspecialty)]]
    return {"count": len(matched), "offices": [{"id": o.id, "provider_name": o.provider_name} for o in matched]}


def _apply_token_op(db: Session, org_id: str, old_value: str, new_value: str, user, at=None) -> int:
    """Rewrites every office's comma-joined subspecialty text, and stamps
    `subspecialty` (running the hook) on each office it changes -- the
    on-edit producer that closes/reopens a `specialty_label_left` question
    runs through this stamp."""
    at = at or touch.now()
    offices = db.query(Office).filter(Office.org_id == org_id).all()
    n = 0
    for o in offices:
        # The cell from BEFORE the token replace.
        previous_subspecialty = o.subspecialty
        new_raw, changed = _replace_token(o.subspecialty, old_value, new_value)
        if changed:
            o.subspecialty = new_raw
            touch.mark_touched(db, o, "subspecialty", user, None, at=at)
            if clinic_tags.tags_only(db, org_id):
                clinic_tags.sync_office_tags(db, org_id, o, previous_subspecialty)
            n += 1
    return n


@router.patch("/subspecialties/rename")
def rename_subspecialty(
    body: RenameValue, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    stored_old = _stored_or_404(_stored_subspecialty(db, user.org_id, body.old_value), "subspecialty")
    # A rename never mints a name -- a new name the clinic does not hold yet
    # is a standard name (any tag kind).
    if ((body.new_value or "").strip() and body.new_value.strip().lower() != stored_old.strip().lower()
            and _vocab_token_entry(body.new_value) is None
            and _stored_subspecialty(db, user.org_id, body.new_value) is None):
        raise HTTPException(409, ASK_TO_ADD)
    # As the specialty rename: the standard spelling, and a keyed row never under another entry's name.
    rekey = None
    entry = _vocab_token_entry(body.new_value) if (body.new_value or "").strip() else None
    if entry is not None:
        # One statement: the old row, and the target -- the typed text's row, else the entry's keyed row, else its
        # standard spelling.
        old_l, new_l, canon_l = (body.old_value.strip().lower(), body.new_value.strip().lower(),
                                 entry.canonical.lower())
        rows = db.query(Subspecialty).filter(
            Subspecialty.org_id == user.org_id,
            or_(Subspecialty.vocab_key == entry.key,
                func.lower(Subspecialty.name).in_({old_l, new_l, canon_l}))).order_by(Subspecialty.id).all()
        old_row = next((r for r in rows if r.name.strip().lower() == old_l), None)
        others = [r for r in rows if old_row is None or r.id != old_row.id]
        target = next((r for test in (lambda r: r.name.strip().lower() == new_l,
                                      lambda r: r.vocab_key == entry.key,
                                      lambda r: r.name.strip().lower() == canon_l)
                       for r in others if test(r)), None)
        if old_row is not None and old_row.vocab_key not in (None, entry.key):
            if target is not None:
                raise HTTPException(409, DIFFERENT_SUBSPECIALTY)
            rekey = entry.key
        written = target.name if target is not None else entry.canonical
        if body.new_value != written:
            body = RenameValue(old_value=body.old_value, new_value=written)
    clinic_tags.org_row(db, user.org_id)
    snap = create_snapshot(db, user.org_id, "rename_subspecialty", f"{stored_old!r} -> {body.new_value!r}", user.id)
    _catalog_rename(db, Subspecialty, user.org_id, body.old_value, body.new_value)
    if rekey is not None:   # nothing else on the list spells it, so the row was renamed, not merged away
        old_row.vocab_key = rekey
    n = _apply_token_op(db, user.org_id, body.old_value, body.new_value, user)
    db.commit()
    return {"affected": n, "change_id": snap.id}


@router.delete("/subspecialties/{value}")
def delete_subspecialty(
    value: str, replacement: Replacement = "",
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    stored = _stored_or_404(_stored_subspecialty(db, user.org_id, value), "subspecialty")
    survivor = _held_subspecialty(db, user.org_id, replacement)
    # A replacement naming the value itself -- its spelling, its own row
    # reached through an alias, or (no row held) an alias of its standard
    # name -- is no survivor (as for specialties).
    alias_entry = _vocab_token_entry(replacement) if replacement and survivor is None else None
    if (_same_name(replacement, value)
            or (survivor is not None and _same_name(survivor.name, value))
            or (alias_entry is not None and _same_through_list(
                alias_entry, value, _catalog_row(db, Subspecialty, user.org_id, value)))):
        raise HTTPException(409, SAME_NAME)
    # A replacement the clinic does not hold yet is a standard name.
    if (replacement and _vocab_token_entry(replacement) is None
            and _stored_subspecialty(db, user.org_id, replacement) is None):
        raise HTTPException(409, ASK_TO_ADD)
    # An alias of a held subspecialty maps to it, as its standard name does:
    # its row survives and the offices carry its stored spelling.
    if survivor is not None:
        replacement = survivor.name
    target_desc = repr(replacement) if replacement else "(removed)"
    clinic_tags.org_row(db, user.org_id)
    snap = create_snapshot(db, user.org_id, "delete_subspecialty", f"{stored!r} -> {target_desc}", user.id)
    _catalog_remove(db, Subspecialty, user.org_id, value, survivor=survivor)
    n = _apply_token_op(db, user.org_id, value, replacement, user)
    db.commit()
    return {"affected": n, "change_id": snap.id}


@router.post("/subspecialties/merge")
def merge_subspecialties(
    body: MergeValues, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    _lock_catalog(db, user.org_id)
    touch.refuse_core_write(db, user.org_id)
    stored_sources = [
        _stored_or_404(_stored_subspecialty(db, user.org_id, source), "subspecialty")
        for source in body.source_values
    ]
    # A target the clinic does not hold yet is a standard name.
    if ((body.target_value or "").strip() and _vocab_token_entry(body.target_value) is None
            and _stored_subspecialty(db, user.org_id, body.target_value) is None):
        raise HTTPException(409, ASK_TO_ADD)
    clinic_tags.org_row(db, user.org_id)
    snap = create_snapshot(db, user.org_id, "merge_subspecialties", f"{stored_sources} -> {body.target_value!r}",
                           user.id)
    target = _catalog_row(db, Subspecialty, user.org_id, body.target_value)
    # The merge carries `vocab_key` -- the survivor keeps
    # its own, else takes the first source's, set after `_catalog_remove`
    # has deleted the sources (same rule as `merge_specialties`).
    source_keys = [
        r.vocab_key for s in body.source_values
        for r in [_catalog_row(db, Subspecialty, user.org_id, s)] if r is not None
    ]
    for source in body.source_values:
        _catalog_remove(db, Subspecialty, user.org_id, source, survivor=target)
    if target is not None and target.vocab_key is None:
        target.vocab_key = next((k for k in source_keys if k), None)
    total = 0
    at = datetime.now(timezone.utc)
    # As for specialties, a target the dialog named among the sources still has its own offices
    # rewritten to its exact spelling (case variants) and counted, so `affected` counts them too.
    for source in body.source_values + ([body.target_value] if body._target_named else []):
        total += _apply_token_op(db, user.org_id, source, body.target_value, user, at=at)
    db.commit()
    return {"affected": total, "change_id": snap.id}


# ─── Data quality ────────────────────────────────────────────────────────

# A ceiling on each near-duplicate list: the pairs grow with the square of
# the distinct values, which a steward controls -- several hundred
# near-identical specialties would make a report of tens of megabytes. The
# closest pairs are kept, in the order the whole list would have had.
NEAR_DUPLICATE_LIMIT = 200
# And a ceiling on the work: comparing near-identical strings cannot be pruned,
# so several hundred of them cost seconds a list. After this many pairs the
# list stops and the report says so. 300 distinct values is 44,850 pairs:
# under it.
NEAR_DUPLICATE_MAX_PAIRS = 100_000


def _near_duplicates(values: list[str], cutoff: float = 0.86,
                     limit: int = NEAR_DUPLICATE_LIMIT,
                     max_pairs: int = NEAR_DUPLICATE_MAX_PAIRS,
                     stats: dict | None = None) -> list[list]:
    lowered = [v.lower() for v in values]
    # Min-heap of the best `limit` pairs so far; its top is the first to drop:
    # the lowest rounded ratio, then the latest pair (i, j) -- the same order
    # a full sort gives ties.
    kept = []
    examined, truncated = 0, False
    matcher = difflib.SequenceMatcher(None)
    for j in range(1, len(values)):
        room = max_pairs - examined
        if room <= 0:
            truncated = True
            break
        row = min(j, room)
        examined += row
        if row < j:
            truncated = True
        matcher.set_seq2(lowered[j])  # b is the side SequenceMatcher indexes; once per j
        for i in range(row):
            matcher.set_seq1(lowered[i])
            # Both are upper bounds on ratio(), so skipping on them drops no pair.
            if matcher.real_quick_ratio() < cutoff or matcher.quick_ratio() < cutoff:
                continue
            ratio = matcher.ratio()
            if ratio < cutoff:
                continue
            entry = (round(ratio, 3), -i, -j)
            if len(kept) < limit:
                heapq.heappush(kept, entry)
            elif entry > kept[0]:
                heapq.heapreplace(kept, entry)
    if stats is not None:
        stats.update(pairs_examined=examined, truncated=truncated)
    kept.sort(key=lambda e: (-e[0], -e[1], -e[2]))
    return [[values[-ni], values[-nj], r] for r, ni, nj in kept]


@router.get("/quality-report")
def quality_report(db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    shown = reserved_read.shown(user.org_id)  # hidden categories (none by default)
    specialty_values = sorted({
        v for (v,) in db.query(Office.specialty).filter(Office.org_id == user.org_id, Office.specialty != "",
                                                         shown).all()
    })
    subspecialty_values = sorted({
        t for (raw,) in db.query(Office.subspecialty).filter(Office.org_id == user.org_id, shown).all()
        for t in _tokens(raw)
    })

    # "Offices without a town" -- every open office the engine has not filed
    # under a town (town_id NULL), its location blank or text only.
    # `unmapped_locations` carries the same list.
    without_town = [
        {"office_id": oid, "provider_name": name, "location": loc or ""}
        for oid, name, loc in db.query(Office.id, Office.provider_name, Office.location).filter(
            Office.org_id == user.org_id, Office.is_closed.is_(False), Office.town_id.is_(None), shown,
        ).order_by(Office.provider_name, Office.id).all()
    ]

    specialty_stats, subspecialty_stats = {}, {}
    return {
        "near_duplicate_specialties": _near_duplicates(specialty_values, stats=specialty_stats),
        "near_duplicate_subspecialties": _near_duplicates(subspecialty_values, stats=subspecialty_stats),
        # True when either list stopped at NEAR_DUPLICATE_MAX_PAIRS: its pairs
        # then come from the first values alphabetically, not all of them.
        "near_duplicates_truncated": specialty_stats["truncated"] or subspecialty_stats["truncated"],
        "offices_without_town": without_town,
        "unmapped_locations": without_town,
    }


# ─── Stewardship worklists ──────────────────────────────────────────────────

# A safety ceiling, not a page size -- mirrors offices.py's MAX_LIMIT pattern.
WORKLIST_MAX_LIMIT = 200


def _worklist_item(office: Office) -> WorklistItem:
    return WorklistItem(
        office_id=office.id,
        provider_name=office.provider_name,
        location=office.location,
        specialty=office.specialty,
        updated_at=office.updated_at,
    )


def _worklist_section(q, limit: int, offset: int) -> WorklistSection:
    total = q.order_by(None).count()
    rows = q.order_by(Office.updated_at.desc()).offset(offset).limit(limit).all()
    return WorklistSection(total=total, items=[_worklist_item(o) for o in rows])


# ─── Ages to confirm ──────────────────────────────────────────────────────────

AGES_SECTION = "ages_to_confirm"
_LEAD_WORDS = ("pediatric", "geriatric")


def _mentions_lead_word(column):
    return or_(*[func.lower(column).like(f"%{w}%") for w in _LEAD_WORDS])


def _lead_clause(org_id: str):
    """An office whose specialty, own subspecialty tokens, or a
    tag on its chain -- the office, its place, practice and group, and its
    people -- holds "Pediatric" or "Geriatric" leads the not-recorded tail."""
    def tag_on(link, link_col, office_col):
        return exists().where(
            link.org_id == org_id, link_col == office_col,
            Tag.org_id == org_id, Tag.id == link.tag_id, _mentions_lead_word(Tag.name))
    person_tag = exists().where(
        OfficeProvider.org_id == org_id, OfficeProvider.office_id == Office.id,
        ProviderTag.org_id == org_id, ProviderTag.provider_id == OfficeProvider.provider_id,
        Tag.org_id == org_id, Tag.id == ProviderTag.tag_id, _mentions_lead_word(Tag.name))
    catalog_specialty = exists().where(
        Specialty.org_id == org_id, Specialty.id == Office.specialty_id,
        _mentions_lead_word(Specialty.name))
    return or_(
        _mentions_lead_word(func.coalesce(Office.specialty, "")),
        _mentions_lead_word(func.coalesce(Office.subspecialty, "")),
        catalog_specialty,
        tag_on(OfficeTag, OfficeTag.office_id, Office.id),
        tag_on(FacilityTag, FacilityTag.facility_id, Office.facility_id),
        tag_on(PracticeTag, PracticeTag.practice_id, Office.practice_id),
        tag_on(GroupTag, GroupTag.group_id, Office.group_id),
        person_tag,
    )


def _ages_tail_query(db: Session, org_id: str):
    """"Not recorded": open offices with no office-wide rows, whose
    `touched_fields` lacks `age_ranges_office_wide` (the pinned `as_string()`
    form)."""
    ow = exists().where(AgeRange.org_id == Office.org_id, AgeRange.office_id == Office.id,
                        AgeRange.tag_id.is_(None))
    return db.query(Office).filter(
        Office.org_id == org_id, Office.is_closed.is_(False), ~ow, reserved_read.shown(org_id),
        Office.touched_fields["age_ranges_office_wide"].as_string().is_(None),
    )


def _audience(query, user: User):
    """`query` unchanged for a user acting as Advanced or Master, and a query over nothing for anyone else
    (teams carry no office scope, so this narrows by acting role alone)."""
    if teams_access.role_at_least(query.session, user, Role.steward):
        return query
    return query.filter(false())


def _ages_section(db: Session, user: User, limit: int, offset: int, fetch: bool) -> AgesWorklistSection:
    """"Not recorded" (above), paged as one list. `to_confirm` and `snoozed` stay 0."""
    org_id = user.org_id
    tail_q = _audience(_ages_tail_query(db, org_id), user)
    total = tail_q.order_by(None).count()
    if not fetch:
        return AgesWorklistSection(total=total, to_confirm=0, snoozed=0, items=[])

    tail = []
    if limit > 0:
        tail = (tail_q.order_by(case((_lead_clause(org_id), 0), else_=1), Office.provider_name, Office.id)
                .offset(offset).limit(limit).all())

    offices = tail
    texts = age_filter.office_ages_texts(db, org_id, offices)
    # The page offices' live link names, so presets lead with Children when
    # any name (not only the text) holds "Pediatric". Widen only: one query.
    link_names_by_office: dict[int, list[str]] = {}
    if offices and specialty_links.release1_search_applies(db, org_id):
        for oid, linked_name in (
            db.query(OfficeSpecialty.office_id, Specialty.name)
            .join(Specialty, and_(Specialty.org_id == OfficeSpecialty.org_id,
                                  Specialty.id == OfficeSpecialty.specialty_id))
            .filter(OfficeSpecialty.org_id == org_id, Specialty.org_id == org_id,
                    OfficeSpecialty.ended_at.is_(None),
                    OfficeSpecialty.office_id.in_([o.id for o in offices]))
            .all()
        ):
            link_names_by_office.setdefault(oid, []).append(linked_name)
    items = []
    for o in offices:
        items.append(AgesWorklistItem(
            **_worklist_item(o).model_dump(),
            ages_text=texts.get(o.id, age_filter.NOT_RECORDED),
            presets=age_filter.presets_for(
                o.specialty or "", None,
                others=tuple(link_names_by_office.get(o.id, ()))),
        ))
    return AgesWorklistSection(total=total, to_confirm=0, snoozed=0, items=items)


LABELS_SECTION = "labels_to_decide"


@router.get("/quality/worklists", response_model=QualityWorklistsOut)
def quality_worklists(
    section: Optional[Literal[
        "no_town", "town_unmatched", "no_insurance", "ages_to_confirm", "labels_to_decide",
    ]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=WORKLIST_MAX_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward)),
):
    """Three worklists for records a person can work one at a time:
    open offices with no town and a blank location, open offices with no town
    but location text (not yet filed under a town), and open offices with no
    insurance rows at all. `section`
    pages one list at a time -- the other two still report their total so the
    ledger cards can show a count without fetching their rows.

    A fourth, `ages_to_confirm`, lists the offices nobody has
    recorded. In the core the route still answers,
    with that section at 0; only asking for it by name is a 409."""
    tenant = age_filter.is_tenant(db, user.org_id)
    if not tenant and section == AGES_SECTION:
        raise HTTPException(409, touch.CORE_WRITE_REFUSAL)
    shown = reserved_read.shown(user.org_id)  # hidden categories (none by default)
    # The two town lists split /quality-report's "Offices without a town" (open, town_id NULL) by
    # whether the office has location text: blank -> no_town, text only -> town_unmatched. Their totals add up to
    # that report's count; an office filed under a town is in neither, whatever its text.
    unfiled = (Office.org_id == user.org_id, Office.is_closed.is_(False), Office.town_id.is_(None), shown)
    no_town_q = db.query(Office).filter(*unfiled, Office.location == "")
    town_unmatched_q = db.query(Office).filter(*unfiled, Office.location != "")
    no_insurance_q = db.query(Office).filter(
        Office.org_id == user.org_id, Office.is_closed.is_(False), shown,
        ~db.query(OfficeInsuranceStatus.office_id).filter(
            OfficeInsuranceStatus.office_id == Office.id
        ).exists(),
    )

    sections = {"no_town": no_town_q, "town_unmatched": town_unmatched_q, "no_insurance": no_insurance_q}
    result: dict[str, Any] = {}
    for name, q in sections.items():
        if section is None or section == name:
            result[name] = _worklist_section(q, limit, offset)
        else:
            result[name] = WorklistSection(total=q.order_by(None).count(), items=[])
    if tenant:
        result[AGES_SECTION] = _ages_section(
            db, user, limit, offset, fetch=section in (None, AGES_SECTION))
    else:
        result[AGES_SECTION] = AgesWorklistSection(total=0, to_confirm=0, snoozed=0, items=[])
    # "Labels to decide" has no producer in this edition: the section is always empty.
    result[LABELS_SECTION] = LabelDecideSection(total=0, snoozed=0, items=[])
    return QualityWorklistsOut(**result)
