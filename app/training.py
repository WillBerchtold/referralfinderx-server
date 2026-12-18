"""Training, read by a Master. Response models live here, not in app/schemas.py.

Layer 1, `GET /training/tours`: each person of the caller's clinic with where
they are in the guided tour, derived from `users.ui_prefs.tour` alone. Nothing
else of `ui_prefs` (columns, theme, any other preference) is read into the
answer. `ui_prefs` is self-written (models.py: "never trusted for anything but
display"), so the answer says so (`self_reported`); it is never an access check.

The people are `clinic_people` (the support identity excluded), the query
`GET /users` uses.
`GET /users` itself is not widened and not called.

Who may read: a Master (`require_role(Role.owner)`; `ROLE_LABELS` shows the
`owner` role as Master). Lite, Basic and Advanced answer 403.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from . import tour_chapters
from .auth import require_role
from .clinic_people import clinic_people
from .db import get_db
from .models import Role, User

router = APIRouter(prefix="/training", tags=["training"])

def require_training_reader(user: User = Depends(require_role(Role.owner))) -> User:
    """A Master."""
    return user


# --- layer 1: tour states ----------------------------------------------------

TourStateName = Literal["skipped", "finished", "paused", "in_progress", "not_started"]


class TourChapterOut(BaseModel):
    id: str
    title: str


class TourPersonOut(BaseModel):
    user_id: str
    username: str
    display_name: Optional[str] = None
    role: str
    state: TourStateName
    # paused and in progress: the chapter (this tour's id and title).
    chapter: Optional[TourChapterOut] = None
    # finished: the day it was finished; paused: when; skipped: the stored
    # finish time, if any. None when the stored value is not a time.
    at: Optional[datetime] = None


class TourStatesOut(BaseModel):
    # The tour state is what each person's own app saved: a display, never
    # an access check.
    self_reported: bool = True
    people: list[TourPersonOut]


def _when(value) -> Optional[datetime]:
    """A stored ISO time as an aware datetime, or None."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def tour_state(ui_prefs) -> dict:
    """`{"state", "chapter", "at"}` from `ui_prefs.tour` alone, first match
    wins: skipped; finished (`finished_at` and not skipped -- an old tour's
    finish counts); paused (`paused_at` and a chapter, and when); in progress
    at a chapter (a chapter, no `paused_at`, no `finished_at`); not started."""
    tour = ui_prefs.get("tour") if isinstance(ui_prefs, dict) else None
    if not isinstance(tour, dict):
        return {"state": "not_started", "chapter": None, "at": None}
    chapter = tour.get("chapter")
    paused_at = tour.get("paused_at")
    finished_at = tour.get("finished_at")
    if tour.get("skipped") is True:
        return {"state": "skipped", "chapter": None, "at": _when(finished_at)}
    if finished_at:
        return {"state": "finished", "chapter": None, "at": _when(finished_at)}
    if paused_at and chapter:
        return {"state": "paused", "chapter": tour_chapters.chapter_ref(chapter), "at": _when(paused_at)}
    if chapter:
        return {"state": "in_progress", "chapter": tour_chapters.chapter_ref(chapter), "at": None}
    return {"state": "not_started", "chapter": None, "at": None}


def tour_finished(ui_prefs) -> bool:
    """The "finished" state of `tour_state`: `finished_at` set and not
    skipped. The onboarding invite list reads it as an accepted invite (the
    app's tour writes only `ui_prefs.tour` at Finish, not `tutorial_dismissed`)."""
    return tour_state(ui_prefs)["state"] == "finished"


def training_people(db: Session, org_id: str):
    """The clinic's people for a training screen: `clinic_people` (support
    identity excluded)."""
    return (clinic_people(db, org_id)
            .order_by(User.created_at, User.id))


def _role(value) -> str:
    return value.value if isinstance(value, Role) else str(value)


@router.get("/tours", response_model=TourStatesOut)
def tour_states(db: Session = Depends(get_db), user: User = Depends(require_training_reader)):
    """Each person with their tour state (self-reported)."""
    rows = training_people(db, user.org_id).all()
    people = []
    for person in rows:
        people.append({
            "user_id": person.id, "username": person.username, "display_name": person.display_name,
            "role": _role(person.role), **tour_state(person.ui_prefs),
        })
    return {"self_reported": True, "people": people}
