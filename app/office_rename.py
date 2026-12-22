"""Who may change an office's name.

A clinic may rename its own office. An office copied from a shared directory (the organization of kind `core`)
keeps the shared directory's name: `offices.core_source_id` is set on it. The name is written on the clinic's own
row only (the tenant `offices` row). Tenancy is the routes' own filter (`Office.org_id == user.org_id`, 404 for
another clinic's office); this module adds the name rule on top, and checks the organization again.
"""
from __future__ import annotations

from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .models import Office

#: The refusal, in plain words; names no office and no value.
MATCHED_NAME_REFUSED = (
    "This office was copied from the shared directory, so it keeps that directory's name."
)
#: A name made of nothing but spaces is no name (the column is NOT NULL and the office would read as blank).
BLANK_NAME = "The office name cannot be blank."
#: An office of another organization reads the same as one that does not exist.
NOT_FOUND = "Office not found"

FIELD = "provider_name"


def matched_to_master(db: Session, office: Office) -> bool:
    """True when `office` was copied from the shared directory (see the module docstring)."""
    return office.core_source_id is not None


def name_editable(db: Session, office: Office) -> bool:
    """Whether a clinic user may rename `office`: one not copied from the shared directory."""
    return not matched_to_master(db, office)


def _changes_name(office: Office, new_name) -> bool:
    return isinstance(new_name, str) and new_name.strip() != (office.provider_name or "").strip()


def refuse_matched_rename(db: Session, org_id: str, offices: Iterable[Office], new_name) -> None:
    """Refuse a new `provider_name` for any of `offices` copied from the shared directory (409), or that
    belongs to another organization (404, the same answer as a missing office). A name equal to the
    office's own (an old tab resending unchanged fields) is not a rename and passes. A blank name is a 400."""
    if isinstance(new_name, str) and not new_name.strip():
        raise HTTPException(400, BLANK_NAME)
    for office in offices:
        if office is None or office.org_id != org_id:
            raise HTTPException(404, NOT_FOUND)
        if _changes_name(office, new_name) and matched_to_master(db, office):
            raise HTTPException(409, MATCHED_NAME_REFUSED)
