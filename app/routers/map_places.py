"""The map's switch and its progress, in Master settings (app/map_places.py, docs/map.md). Master only, own
organization only: no route takes an organization.

    GET /map/places   the switch, how many open offices are on the map, and the ones that could not be placed
    PUT /map/switch   turn the map, and the lookup of the offices' street addresses, on or off
"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .. import map_places, touch
from ..auth import require_role
from ..db import get_db
from ..models import Organization, Role, User

router = APIRouter(prefix="/map", tags=["map"])


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool


@router.get("/places")
def map_places_state(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    return map_places.state(db, db.get(Organization, user.org_id))


@router.put("/switch")
def map_switch(body: SwitchIn, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    touch.refuse_core_write(db, user.org_id)
    map_places.switch(db, user, body.on)
    return map_places.state(db, db.get(Organization, user.org_id))
