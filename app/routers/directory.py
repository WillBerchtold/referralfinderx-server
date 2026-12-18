"""Directory read routes.

Declared as `APIRouter(prefix="/directory")`; `app/main.py` includes it with
no `prefix=` argument. Every route is a GET behind `require_verified_user`:
every role reads the directory, as with `/offices`.

`OfficeQuery` is imported from `routers/offices.py` so `GET /directory/search`
and `GET /directory/layer-matches` take the same filter shape `/offices` does.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from .. import directory_search, filter_counts
from ..auth import require_verified_user
from ..db import get_db
from ..directory_schemas import (
    DirectoryEntry,
    GroupRecord,
    LayerMatch,
    OfficeDirectory,
    PersonRecord,
    PlaceRecord,
)
from ..models import User
from .offices import OfficeQuery

router = APIRouter(prefix="/directory")

MAX_SEARCH_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 50
MAX_LAYER_LIMIT = 50
DEFAULT_LAYER_LIMIT = 20

TOO_MANY_OFFICES = "Too many offices match. Narrow the search."


def _sealed(record, user: User):
    """Every answer below, as its caller may read it: a caller of any role
    gets no source address and no citation host
    (`directory_search.seal_sources`)."""
    return directory_search.seal_sources(record)


@router.get("/search", response_model=list[DirectoryEntry])
def search(
    filters: OfficeQuery = Depends(),
    limit: int = Query(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """The group/place/person tree for one page."""
    try:
        entries, total_entries, total_site_count = directory_search.build_search_tree(
            db, user.org_id, filters, limit, offset)
    except directory_search.TooManyOfficesError:
        raise HTTPException(400, TOO_MANY_OFFICES)
    if response is not None:
        response.headers["X-Total-Count"] = str(total_entries)
        response.headers["X-Total-Site-Count"] = str(total_site_count)
    return _sealed(entries, user)


@router.get("/layer-matches", response_model=list[LayerMatch])
def layer_matches(
    filters: OfficeQuery = Depends(),
    limit: int = Query(default=DEFAULT_LAYER_LIMIT, ge=1, le=MAX_LAYER_LIMIT),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    response: Response = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """Places, practices and organizations found only through their own
    label. `[]` with no specialty."""
    try:
        rows, total = directory_search.build_layer_matches(db, user.org_id, filters, limit, offset)
    except directory_search.TooManyOfficesError:
        raise HTTPException(400, TOO_MANY_OFFICES)
    if response is not None:
        response.headers["X-Total-Count"] = str(total)
    return _sealed(rows, user)


@router.get("/filter-counts", response_model=filter_counts.FilterCountsOut)
def filter_counts_read(
    new_patients: bool = False,
    show_unknown: bool = True,
    include_closed: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_verified_user),
):
    """The empty directory counted per option: each insurance plan, town and county, and the new-patients,
    Spanish and Include closed chips, each the number of offices that one
    choice alone would find (`app/filter_counts.py`). The three parameters are
    the page's standing toggles, never criteria; any other filter is not read.
    Counts only: no office row, no source field, nothing to seal."""
    return filter_counts.filter_counts(
        db, user.org_id, new_patients=new_patients, show_unknown=show_unknown,
        include_closed=include_closed)


@router.get("/groups/{group_id}", response_model=GroupRecord)
def group_detail(
    group_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    record = directory_search.group_record(db, user.org_id, group_id)
    if record is None:
        raise HTTPException(404, "Not found")
    return _sealed(record, user)


@router.get("/places/{facility_id}", response_model=PlaceRecord)
def place_detail(
    facility_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    record = directory_search.place_record(db, user.org_id, facility_id)
    if record is None:
        raise HTTPException(404, "Not found")
    return _sealed(record, user)


@router.get("/people/{provider_id}", response_model=PersonRecord)
def person_detail(
    provider_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    record = directory_search.person_record(db, user.org_id, provider_id)
    if record is None:
        raise HTTPException(404, "Not found")
    return _sealed(record, user)


@router.get("/offices/{office_id}", response_model=OfficeDirectory)
def office_detail(
    office_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user),
):
    record = directory_search.office_directory(db, user.org_id, office_id)
    if record is None:
        raise HTTPException(404, "Not found")
    return _sealed(record, user)
