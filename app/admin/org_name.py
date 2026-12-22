"""`python -m app.admin org name --org SLUG --name NAME [--apply]`: change a clinic's name.

Only the name people read changes. The clinic's short name (`organizations.slug`), which every other command finds it
by, stays as it was given at bootstrap. No route changes either.

A dry run says what would change and changes nothing. `--apply` changes the name and records it in the clinic's Logs
(`organization.renamed`, by the clinic's system account, with the old and the new name), in one transaction. A name the
clinic already has changes nothing and records nothing.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from .. import audit, engine_user
from ..models import User
from .common import check_org_name
from .recovery import resolve_org

EVENT = "organization.renamed"
AUDIT_SOURCE = "admin_command"


@dataclass
class Rename:
    was: str
    now: str
    applied: bool = False

    def sentence(self) -> str:
        if self.was == self.now:
            return f"The clinic's name is already {self.now}. Nothing to change."
        if self.applied:
            return f"The clinic's name is now {self.now} (it was {self.was})."
        return f"The clinic's name is {self.was}; it would become {self.now}."


def rename(db: Session, slug: str, name: str, *, apply: bool) -> Rename:
    name = check_org_name(name, "--name")
    org = resolve_org(db, slug)
    result = Rename(was=org.name, now=name)
    if result.was == name or not apply:
        db.rollback()
        return result
    try:
        org.name = name
        system = db.get(User, engine_user.get_or_create(db, org.id))
        audit.record(db, system, EVENT, previous=result.was, current=name, source=AUDIT_SOURCE)
        db.commit()
    except Exception:
        db.rollback()
        raise
    result.applied = True
    return result
