"""Private per-user notes on an office -- visible only to the user who wrote them.

Two shapes of access, deliberately kept apart:

- `/notes/{office_id}` -- the notes on one office, as read and written from the
  provider detail panel.
- `/notes` and `/notes/item/{note_id}` -- every note the caller has written, and
  edit/delete on one of them, for the Settings screen where notes are managed
  across offices.

The `item` segment is not decoration. `/notes/{office_id}` is taken by an
integer path parameter, so `PATCH /notes/{note_id}` would make the same
segment mean an office under one verb and a note under another -- the same class
of trap as the `/offices/similar` route-ordering bug, and one that fails by
quietly editing the wrong row rather than by erroring.

Every endpoint here is staff+. Notes are a back-office working aid -- a place to
record what you learned phoning an office ("ask for the referral desk", "no
longer takes that plan") -- and Lite accounts exist precisely to leave that workflow out. Gating
at the router rather than only hiding the UI matters because a hidden button is
not an access control.

On what belongs in here: this application holds a provider directory, not a
clinical record. There is no patient table, nothing keyed to a person receiving
care, and the system is deliberately designed and operated to stay outside HIPAA
scope rather than to achieve compliance within it. These notes are the only
free-text field in the application and therefore the only place a user could
type something the system is not built to hold. That is why the feature is
gated, private to its author, org-scoped on every read and write, length-bounded,
and covered by written guidance telling staff not to enter patient information.

The residual risk here is behavioral, not technical, and the answer to it is
review and removal rather than re-scoping the tool around the assumption that it
will happen. routers/phi_review.py reports notes matching a PHI heuristic and audits every Master account that reads
one. Removal is still the author's own -- there is no endpoint anywhere that
deletes somebody else's note, and adding one is a product decision rather than an
oversight. See RETENTION.md for what the report covers.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .. import markup_guard, phi_guard, reserved_read
from ..auth import require_role
from ..db import get_db
from ..models import Office, PersonalNote, Role, User

router = APIRouter(prefix="/notes", tags=["notes"])

MAX_NOTE_LENGTH = 4000
# Saved filters are capped at 10; without a ceiling here one account could grow
# the notes table without limit. 1000 is far beyond any real working pattern and
# still bounds what a single compromised or automated session can write.
MAX_NOTES_PER_USER = 1000
# `GET /notes` is paginated: one unpaginated response is harmless at real
# volumes, but an amplifier once the count above is being approached.
MAX_NOTES_PAGE = 500


class NoteCreate(BaseModel):
    text: str


class NoteUpdate(BaseModel):
    text: str


class NoteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    text: str
    created_at: object
    # Null until the note is actually edited -- see PersonalNote.updated_at.
    updated_at: object = None


class NoteWithOfficeOut(NoteOut):
    """A note plus the office it is attached to. The management screen lists
    notes across every office, so the provider has to travel with the note --
    otherwise the client fetches one office per row to render a readable list."""
    office_id: int
    provider_name: str
    specialty: str
    location: str
    office_is_closed: bool


def _require_office_in_org(db: Session, office_id: int, org_id: str) -> None:
    exists = db.query(Office.id).filter(Office.id == office_id, Office.org_id == org_id,
                                        reserved_read.shown(org_id)).first()
    if exists is None:
        raise HTTPException(404, "Office not found")


def _clean_text(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise HTTPException(400, "A note can't be empty")
    if len(text) > MAX_NOTE_LENGTH:
        raise HTTPException(400, f"A note can't be longer than {MAX_NOTE_LENGTH} characters")
    # Before anything is written -- a refusal here leaves no row, no draft, no
    # trace beyond the response itself. See app/phi_guard.py.
    phi_guard.check_text("text", text)
    # No tag-shaped text ("BP < 120" saves).
    # A note is replaced whole, so an edited note is checked whole.
    markup_guard.check_text("text", text)
    return text


@router.get("", response_model=list[NoteWithOfficeOut])
def list_my_notes(
    limit: int = Query(default=MAX_NOTES_PAGE, ge=1, le=MAX_NOTES_PAGE),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    user: User = Depends(require_role(Role.staff)),
):
    """Every note the caller has written, newest first.

    Scoped through the office join rather than on the note itself: personal_notes
    carries no org_id, so the office is what ties a note to a tenant. That join
    is also what keeps a note attached to an office in another org invisible if
    one ever exists.
    """
    owner_id = user.id
    rows = (
        db.query(PersonalNote, Office)
        .join(Office, Office.id == PersonalNote.office_id)
        .filter(PersonalNote.user_id == owner_id, Office.org_id == user.org_id)
        .order_by(PersonalNote.created_at.desc(), PersonalNote.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
    return [
        NoteWithOfficeOut(
            id=note.id,
            text=note.text,
            created_at=note.created_at,
            updated_at=note.updated_at,
            office_id=office.id,
            provider_name=office.provider_name,
            specialty=office.specialty or "",
            location=office.location or "",
            office_is_closed=bool(office.is_closed),
        )
        for note, office in rows
    ]


@router.get("/{office_id}", response_model=list[NoteOut])
def get_notes(office_id: int, db: Session = Depends(get_db),
              user: User = Depends(require_role(Role.staff))):
    _require_office_in_org(db, office_id, user.org_id)
    owner_id = user.id
    return (
        db.query(PersonalNote)
        .filter(PersonalNote.office_id == office_id, PersonalNote.user_id == owner_id)
        .order_by(PersonalNote.created_at.desc())
        .all()
    )


@router.post("/{office_id}", response_model=NoteOut, status_code=201)
def add_note(office_id: int, body: NoteCreate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff))):
    _require_office_in_org(db, office_id, user.org_id)
    existing = db.query(PersonalNote).filter(PersonalNote.user_id == user.id).count()
    if existing >= MAX_NOTES_PER_USER:
        raise HTTPException(
            409,
            f"You've reached the limit of {MAX_NOTES_PER_USER} notes -- delete some from "
            "Settings before adding more",
        )
    note = PersonalNote(user_id=user.id, office_id=office_id, text=_clean_text(body.text))
    db.add(note)
    db.commit()
    db.refresh(note)
    return note


def _own_note(db: Session, note_id: int, user: User) -> PersonalNote:
    """A note is only ever reachable by the person who wrote it. Filtering on
    user_id rather than checking it afterwards means a note belonging to someone
    else is a 404, not a 403 -- there is nothing to tell the caller about."""
    note = (
        db.query(PersonalNote)
        .join(Office, Office.id == PersonalNote.office_id)
        .filter(
            PersonalNote.id == note_id,
            PersonalNote.user_id == user.id,
            Office.org_id == user.org_id,
        )
        .first()
    )
    if note is None:
        raise HTTPException(404, "Note not found")
    return note


@router.patch("/item/{note_id}", response_model=NoteOut)
def update_note(
    note_id: int, body: NoteUpdate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff)),
):
    note = _own_note(db, note_id, user)
    note.text = _clean_text(body.text)
    note.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(note)
    return note


@router.delete("/item/{note_id}", status_code=204)
def delete_note(note_id: int, db: Session = Depends(get_db), user: User = Depends(require_role(Role.staff))):
    note = _own_note(db, note_id, user)
    db.delete(note)
    db.commit()
