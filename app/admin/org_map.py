"""`python -m app.admin org map --org SLUG on|off [--apply]`: a clinic's map switch.

The switch is `organizations.map_view`. While it is off, the map does not exist for the clinic: `GET
/offices/points` answers 404 to every account of it, whatever its role, and no other route carries an office's
point (docs/map.md). A Master turns it in Master settings (`PUT /map/switch`, app/map_places.py), which also starts
the lookup of the clinic's street addresses; this command turns only the map itself on or off, for one clinic at a
time, and never starts a lookup: no address is sent until a Master has turned the switch on in the app.

A dry run says what would change and changes nothing. `--apply` changes the switch and records it in the clinic's
Logs (`organization.map_switched`, by the clinic's system account, with the old and the new value), in one
transaction. A switch already in the asked state changes nothing and records nothing.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from .. import audit, engine_user
from ..models import User
from .recovery import resolve_org

EVENT = "organization.map_switched"
AUDIT_SOURCE = "admin_command"


@dataclass
class MapSwitch:
    org_name: str
    was: bool
    now: bool
    applied: bool = False

    def sentence(self) -> str:
        word = {True: "on", False: "off"}
        if self.was == self.now:
            return f"{self.org_name}: the map is already {word[self.now]}. Nothing to change."
        if self.applied:
            return f"{self.org_name}: the map is now {word[self.now]} (it was {word[self.was]})."
        return f"{self.org_name}: the map is {word[self.was]}; it would be turned {word[self.now]}."


def switch(db: Session, slug: str, on: bool, *, apply: bool) -> MapSwitch:
    org = resolve_org(db, slug)
    result = MapSwitch(org_name=org.name, was=bool(org.map_view), now=on)
    if result.was == on or not apply:
        db.rollback()
        return result
    try:
        org.map_view = on
        system = db.get(User, engine_user.get_or_create(db, org.id))
        audit.record(db, system, EVENT, map_view=on, was=result.was, source=AUDIT_SOURCE)
        db.commit()
    except Exception:
        db.rollback()
        raise
    result.applied = True
    return result
