"""The one query every roster in this application reads: a clinic's people,
never the data hygiene engine's account.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from .engine_user import ENGINE_USERNAME_PREFIX
from .models import User


def clinic_people(db: Session, org_id: str):
    """The people of `org_id` -- the query every roster in this application
    must use. Every list of people a clinic sees -- `GET /users`, alert
    recipients, teams, ticket rosters, seat counts -- reads through this, never
    a bare `User` query. The data hygiene engine's account (app/engine_user.py)
    is no person."""
    return db.query(User).filter(
        User.org_id == org_id, ~User.username.like(f"{ENGINE_USERNAME_PREFIX}%"))
