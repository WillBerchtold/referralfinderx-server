"""The map's switch and its progress, in Master settings (app/map_places.py, docs/map.md). Master only, own
organization only: no route takes an organization.

    GET /map/places   the switch, how many open offices are on the map, and the ones that could not be placed
    PUT /map/switch   turn the map, and the lookup of the offices' street addresses, on or off

One office's place, while the clinic's map is on (404 otherwise, like GET /offices/points). Anyone who reads the
office reads it; the people who may change its address directly (a steward and above) change it:

    GET    /offices/{id}/place        where it is and whose, why not, the Census Bureau's closest match, where to start
    PUT    /offices/{id}/place        {"lat", "lon"} put the pin there, or {"use_suggestion": true} take the match
    DELETE /offices/{id}/place        take it off the map
    POST   /offices/{id}/place/undo   put back the place as it was before the last change
    POST   /offices/{id}/place/keep   keep a place whose address changed since
"""
from typing import Optional

from fastapi import HTTPException
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .. import map_places, touch
from ..auth import require_role, require_verified_user
from ..db import get_db
from ..models import Office, Organization, Role, User
from ..unique_clash import lock_rows

router = APIRouter(prefix="/map", tags=["map"])
offices_router = APIRouter(prefix="/offices", tags=["map"])


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool


@router.get("/places")
def map_places_state(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    return map_places.state(db, db.get(Organization, user.org_id), user)


@router.put("/switch")
def map_switch(body: SwitchIn, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    touch.refuse_core_write(db, user.org_id)
    map_places.switch(db, user, body.on)
    return map_places.state(db, db.get(Organization, user.org_id), user)


class PlaceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Optional[float] = None
    lon: Optional[float] = None
    use_suggestion: bool = False


def _office(db: Session, user: User, office_id: int) -> Office:
    """The caller's own clinic's office, shown to it, while the clinic's map is on; else 404."""
    from .offices import _reserved

    org = db.get(Organization, user.org_id)
    office = None
    if org is not None and org.map_view:
        office = db.query(Office).filter(Office.id == office_id, Office.org_id == user.org_id,
                                         _reserved().shown(user.org_id)).first()
    if office is None:
        raise HTTPException(404, "Not Found")
    return office


def _write(db: Session, user: User, office_id: int, change) -> dict:
    office = _office(db, user, office_id)
    touch.refuse_core_write(db, user.org_id)
    lock_rows(db, Office, [office.id])
    try:
        change(office)
    except map_places.PlaceRefused as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    db.refresh(office)
    return map_places.office_place(db, user, office)


@offices_router.get("/{office_id}/place")
def office_place(office_id: int, db: Session = Depends(get_db), user: User = Depends(require_verified_user)):
    return map_places.office_place(db, user, _office(db, user, office_id))


@offices_router.put("/{office_id}/place")
def put_office_place(office_id: int, body: PlaceIn, db: Session = Depends(get_db),
                     user: User = Depends(require_role(Role.steward))):
    if not body.use_suggestion and (body.lat is None or body.lon is None):
        raise HTTPException(422, "Send the place as lat and lon, or use_suggestion.")
    return _write(db, user, office_id, lambda o: map_places.place_by_person(
        db, user, o, lat=body.lat, lon=body.lon, use_suggestion=body.use_suggestion))


@offices_router.delete("/{office_id}/place")
def delete_office_place(office_id: int, db: Session = Depends(get_db),
                        user: User = Depends(require_role(Role.steward))):
    return _write(db, user, office_id, lambda o: map_places.remove_by_person(db, user, o))


@offices_router.post("/{office_id}/place/undo")
def undo_office_place(office_id: int, db: Session = Depends(get_db),
                      user: User = Depends(require_role(Role.steward))):
    return _write(db, user, office_id, lambda o: map_places.undo_by_person(db, user, o))


@offices_router.post("/{office_id}/place/keep")
def keep_office_place(office_id: int, db: Session = Depends(get_db),
                      user: User = Depends(require_role(Role.steward))):
    return _write(db, user, office_id, lambda o: map_places.keep_by_person(db, user, o))
