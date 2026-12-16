"""User-saved filter combinations for quick reuse on the Search page. They are
stored per account, so they follow the user across devices."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import markup_guard
from ..age_filter import refuse_exact_age_filter
from ..auth import require_verified_user
from ..db import get_db
from ..models import SavedFilter, User
from ..schemas import SavedFilterCreate, SavedFilterOut, SavedFilterUpdate
from ..unique_clash import is_unique_violation

MAX_SAVED_FILTERS = 10
NAME_CONSTRAINT = "uq_saved_filter_user_name"

router = APIRouter(prefix="/saved-filters", tags=["saved-filters"])


def _lock_person(db: Session, user_id: str) -> None:
    """One person's saved-filter writes, one at a time: the name check and the
    cap count below are Python reads, so two requests at once could both pass
    them -- two saves of one name would meet the unique constraint as a 500, and
    two new names at nine saved would make eleven. An advisory lock per person
    for the rest of the transaction (Postgres; SQLite has one writer) makes the
    second request read after the first commits. It is a plain SELECT."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('saved_filters:' || :u))"), {"u": user_id})


def _name_taken(name: str) -> HTTPException:
    return HTTPException(409, f"You already have a saved filter called {name!r}")


@router.get("", response_model=list[SavedFilterOut])
def list_saved_filters(db: Session = Depends(get_db),
                       user: User = Depends(require_verified_user)):
    owner_id = user.id
    return (
        db.query(SavedFilter)
        .filter(SavedFilter.user_id == owner_id)
        .order_by(SavedFilter.name)
        .all()
    )


@router.post("", response_model=SavedFilterOut, status_code=201)
def create_saved_filter(
    body: SavedFilterCreate, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Enter a name for this filter combination")
    # A saved search keeps the Child or Adult band only, never an exact age.
    # It is refused here, in the handler, with fixed words -- not in the
    # schema, where it would be a 422 in pydantic's words.
    refuse_exact_age_filter(body.filters)

    user_id = user.id
    for _attempt in range(2):
        try:
            return _save(db, user_id, name, body.filters)
        except IntegrityError as exc:
            # Only a writer outside `_lock_person` can still get here.
            # Saving over a taken name is a save in place, so the clash is
            # answered as it is one request at a time: once more, finding the row.
            db.rollback()
            if not is_unique_violation(exc, NAME_CONSTRAINT):
                raise
    raise _name_taken(name)


def _save(db: Session, user_id: str, name: str, filters):
    _lock_person(db, user_id)
    # Saving over an existing name updates it in place -- doesn't count against the cap.
    existing = db.query(SavedFilter).filter(
        SavedFilter.user_id == user_id, func.lower(SavedFilter.name) == name.lower()
    ).first()
    # The strings inside a saved filter are
    # shown back, so web-page code is refused; text the saved filter already
    # holds, sent again, still saves.
    markup_guard.check_json_text("filters", filters, existing.filters if existing else None)
    if existing:
        existing.filters = filters
        db.commit()
        db.refresh(existing)
        return existing

    count = db.query(SavedFilter).filter(SavedFilter.user_id == user_id).count()
    if count >= MAX_SAVED_FILTERS:
        raise HTTPException(409, f"You already have {MAX_SAVED_FILTERS} saved filters -- delete one to make room")

    saved = SavedFilter(user_id=user_id, name=name, filters=filters)
    db.add(saved)
    db.commit()
    db.refresh(saved)
    return saved


@router.patch("/{saved_filter_id}", response_model=SavedFilterOut)
def update_saved_filter(
    saved_filter_id: int,
    body: SavedFilterUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """Rename a saved filter, replace what it matches, or both.

    Previously the only way to change either was to POST the same name back,
    which overwrote the definition as a side effect -- so a typo in a name could
    not be corrected without also re-applying the filters, and a filter you had
    adjusted could not be updated without retyping its name exactly. Neither is
    a thing a user should have to know."""
    _lock_person(db, user.id)
    saved = db.query(SavedFilter).filter(
        SavedFilter.id == saved_filter_id, SavedFilter.user_id == user.id
    ).first()
    if saved is None:
        raise HTTPException(404, "Saved filter not found")
    # Before anything is changed (as in create_saved_filter).
    if "filters" in body.model_fields_set and body.filters is not None:
        refuse_exact_age_filter(body.filters)

    if "name" in body.model_fields_set:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(400, "Enter a name for this filter combination")
        # The unique constraint is (user_id, name) and comparison is
        # case-insensitive here to match create -- without this check the
        # collision surfaces as a 500 from the driver instead of a message.
        # Two requests at once are serialized by `_lock_person`; a clash only
        # the constraint sees is the same 409, at the commit below.
        clash = db.query(SavedFilter).filter(
            SavedFilter.user_id == user.id,
            SavedFilter.id != saved.id,
            func.lower(SavedFilter.name) == name.lower(),
        ).first()
        if clash is not None:
            raise _name_taken(clash.name)
        saved.name = name

    if "filters" in body.model_fields_set:
        if body.filters is None:
            raise HTTPException(400, "Filters can't be empty")
        markup_guard.check_json_text("filters", body.filters, saved.filters)
        saved.filters = body.filters

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "name" not in body.model_fields_set or not is_unique_violation(exc, NAME_CONSTRAINT):
            raise
        raise _name_taken(name)
    db.refresh(saved)
    return saved


@router.delete("/{saved_filter_id}", status_code=204)
def delete_saved_filter(
    saved_filter_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    saved = db.query(SavedFilter).filter(
        SavedFilter.id == saved_filter_id, SavedFilter.user_id == user.id
    ).first()
    if saved is None:
        raise HTTPException(404, "Saved filter not found")
    db.delete(saved)
    db.commit()
