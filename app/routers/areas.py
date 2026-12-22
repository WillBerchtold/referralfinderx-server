"""The clinic's own areas: GET/POST/PATCH/DELETE /catalog/areas.

An area is one `regions` row plus the `region_towns` rows naming the clinic's towns. A writer names towns by typed
id ('town:<geoid>'); the clinic's towns row is found or made by geoid (app/geo_write.py), so an area only ever
holds filed towns of its own clinic (the composite keys refuse anything else). The search finds an office in an
area by its town (app/geo_filter.py); GET /catalog/places lists the areas that hold towns.

Steward and above on every route (it is the clinic's own catalog, like the plan list's writes). The shared
directory refuses like every catalog write (touch.refuse_core_write). A rename, a new town list and a delete take a
snapshot first, as the catalog's rename and delete do; an add takes none (catalog adds take none either).

Names: trimmed, at most 60 characters (schemas.AreaCreate), unique in the clinic ignoring case. A regions row that is
not an area -- a legacy town grouping that towns.region_id points at and that holds no towns of its own -- is never
listed, edited or deleted here; a new area of the same name takes it over (the unique key uq_regions_org_name allows
one row per name). A deleted area's row goes, unless a legacy towns.region_id still points at it: then it is
switched off with no towns, and a later area of that name switches it back on.
"""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import exists, func
from sqlalchemy.orm import Session

from .. import geo_reference, geo_write, touch
from ..auth import require_role
from ..db import get_db
from ..geo_ids import format_town
from ..models import Region, RegionTown, Role, Town, User
from ..schemas import AreaCreate, AreaOut, AreaUpdate
from ..snapshots import create_snapshot

router = APIRouter(prefix="/catalog", tags=["catalog"])

AREA_NAME_TAKEN = "Another area in this clinic already has that name."
AREA_NOT_FOUND = "Area not found"


def _holds_towns(org_id: str):
    return exists().where(RegionTown.org_id == org_id, RegionTown.region_id == Region.id)


def _legacy_grouping(org_id: str):
    return exists().where(Town.org_id == org_id, Town.region_id == Region.id)


def _areas_query(db: Session, org_id: str):
    """The org's areas: active regions rows that hold towns, or that no legacy towns.region_id points at."""
    return db.query(Region).filter(
        Region.org_id == org_id, Region.is_active.is_(True),
        _holds_towns(org_id) | ~_legacy_grouping(org_id))


def _get_area(db: Session, org_id: str, area_id: int) -> Region:
    area = _areas_query(db, org_id).filter(Region.id == area_id).first()
    if area is None:
        raise HTTPException(404, AREA_NOT_FOUND)
    return area


def _out(db: Session, org_id: str, area: Region) -> dict:
    towns = []
    for (geoid,) in (db.query(Town.geoid)
                     .join(RegionTown, (RegionTown.org_id == Town.org_id) & (RegionTown.town_id == Town.id))
                     .filter(RegionTown.org_id == org_id, RegionTown.region_id == area.id, Town.geoid.isnot(None))):
        ref = geo_reference.town(geoid)
        if ref is not None:
            towns.append({"id": format_town(geoid), "label": ref["label"], "state": ref["state"],
                          "county_id": ref["county_id"]})
    towns.sort(key=lambda t: (t["label"].casefold(), t["state"], t["id"]))
    # The typed value from the row's own id. A regions id is normally 1 and up (a serial); a hand-made row at 0
    # (the API fuzz seed) is answered as 'area:0' rather than refused by format_area -- a listing never 500s.
    return {"id": f"area:{area.id}", "area_id": area.id, "name": area.name, "towns": towns}


def _typed_geoids(values: list[str]) -> list[str]:
    """The geoids of a typed town list, de-duplicated in order; 400 in plain words for any the reference lacks."""
    out: list[str] = []
    for value in values:
        typed = geo_write.typed_or_400(value)
        if typed.own_id is not None:
            # An area is a group of Census towns; a clinic's own town is not one yet.
            raise HTTPException(400, geo_write.NOT_ON_LIST)
        if typed.place_id is None and typed.geoid not in out:
            out.append(typed.geoid)
    return out


def _check_name_free(db: Session, org_id: str, name: str, own_id: int | None = None) -> Region | None:
    """409 when an area of the clinic (not this one) holds the name, ignoring case. Answers a regions row of that
    name that is not an area (switched off, or a legacy grouping) for the caller to take over, else None."""
    rows = db.query(Region).filter(Region.org_id == org_id, func.lower(Region.name) == name.casefold()).all()
    area_ids = {r.id for r in _areas_query(db, org_id).filter(Region.id.in_([r.id for r in rows]))} if rows else set()
    for row in rows:
        if row.id == own_id:
            continue
        if row.id in area_ids:
            raise HTTPException(409, AREA_NAME_TAKEN)
    return next((r for r in rows if r.id != own_id and r.id not in area_ids), None)


def _set_towns(db: Session, org_id: str, area: Region, geoids: list[str]) -> None:
    db.query(RegionTown).filter(RegionTown.org_id == org_id, RegionTown.region_id == area.id).delete(
        synchronize_session=False)
    db.flush()
    for geoid in geoids:
        town = geo_write.find_or_make_town(db, org_id, geoid)
        db.add(RegionTown(org_id=org_id, region_id=area.id, town_id=town.id))
    db.flush()


@router.get("/areas", response_model=list[AreaOut])
def list_areas(db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    areas = _areas_query(db, user.org_id).order_by(Region.sort_order, func.lower(Region.name), Region.id).all()
    return [_out(db, user.org_id, a) for a in areas]


@router.post("/areas", response_model=AreaOut, status_code=201)
def add_area(body: AreaCreate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    touch.refuse_core_write(db, user.org_id)
    geoids = _typed_geoids(body.towns)
    taken_over = _check_name_free(db, user.org_id, body.name)
    if taken_over is not None:
        area = taken_over
        area.name = body.name
        area.is_active = True
    else:
        area = Region(org_id=user.org_id, name=body.name, is_active=True)
        db.add(area)
    db.flush()
    _set_towns(db, user.org_id, area, geoids)
    db.commit()
    db.refresh(area)
    return _out(db, user.org_id, area)


@router.patch("/areas/{area_id}", response_model=AreaOut)
def edit_area(area_id: int, body: AreaUpdate, db: Session = Depends(get_db),
              user: User = Depends(require_role(Role.steward))):
    touch.refuse_core_write(db, user.org_id)
    area = _get_area(db, user.org_id, area_id)
    geoids = _typed_geoids(body.towns) if body.towns is not None else None
    if body.name is not None and body.name != area.name:
        if _check_name_free(db, user.org_id, body.name, own_id=area.id) is not None:
            # A switched-off row or legacy grouping holds the name: the unique key allows one row per name.
            raise HTTPException(409, AREA_NAME_TAKEN)
    if body.name is None and geoids is None:
        return _out(db, user.org_id, area)
    create_snapshot(db, user.org_id, "edit_area", area.name, user.id)
    if body.name is not None:
        area.name = body.name
    if geoids is not None:
        _set_towns(db, user.org_id, area, geoids)
    db.commit()
    db.refresh(area)
    return _out(db, user.org_id, area)


@router.delete("/areas/{area_id}", status_code=204)
def delete_area(area_id: int, db: Session = Depends(get_db), user: User = Depends(require_role(Role.steward))):
    touch.refuse_core_write(db, user.org_id)
    area = _get_area(db, user.org_id, area_id)
    create_snapshot(db, user.org_id, "delete_area", area.name, user.id)
    db.query(RegionTown).filter(RegionTown.org_id == user.org_id, RegionTown.region_id == area.id).delete(
        synchronize_session=False)
    still_named = db.query(Town.id).filter(Town.org_id == user.org_id, Town.region_id == area.id).first()
    if still_named is not None:
        area.is_active = False
    else:
        db.delete(area)
    db.commit()
    return Response(status_code=204)
