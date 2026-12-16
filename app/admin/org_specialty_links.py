"""`python -m app.admin org specialty-links --org SLUG on|off [--apply]`: a clinic's specialty links switch.

The switch is `organizations.specialty_links`. While it is off, an office save writes no specialty links and
search uses the narrow specialty names. While it is on, an office save writes the office's specialty links and
search uses the widened names (`app/specialty_links.py`). No route changes the switch, not even for a Master:
whoever runs the server turns it on here, for one clinic at a time.

A dry run says what would change and changes nothing. `--apply` changes the switch and records it in the clinic's
Logs (`organization.specialty_links_switched`, by the clinic's system account, with the old and the new value), in
one transaction. A switch already in the asked state changes nothing and records nothing.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from .. import audit, engine_user
from ..models import User
from .recovery import resolve_org

EVENT = "organization.specialty_links_switched"
AUDIT_SOURCE = "admin_command"


@dataclass
class SpecialtyLinksSwitch:
    org_name: str
    was: bool
    now: bool
    applied: bool = False

    def sentence(self) -> str:
        word = {True: "on", False: "off"}
        if self.was == self.now:
            return f"{self.org_name}: specialty links are already {word[self.now]}. Nothing to change."
        if self.applied:
            return f"{self.org_name}: specialty links are now {word[self.now]} (they were {word[self.was]})."
        return f"{self.org_name}: specialty links are {word[self.was]}; they would be turned {word[self.now]}."


def switch(db: Session, slug: str, on: bool, *, apply: bool) -> SpecialtyLinksSwitch:
    org = resolve_org(db, slug)
    result = SpecialtyLinksSwitch(org_name=org.name, was=bool(org.specialty_links), now=on)
    if result.was == on or not apply:
        db.rollback()
        return result
    try:
        org.specialty_links = on
        system = db.get(User, engine_user.get_or_create(db, org.id))
        audit.record(db, system, EVENT, specialty_links=on, was=result.was, source=AUDIT_SOURCE)
        db.commit()
    except Exception:
        db.rollback()
        raise
    result.applied = True
    return result
