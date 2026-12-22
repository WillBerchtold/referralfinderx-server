"""A Master loads the clinic's own spreadsheet of offices (app/list_load.py). Master only, own organization only:
no route takes an organization, so a load can only ever reach the signed-in person's own directory.

    GET  /list-import          the clinic's office count, the states of its towns, whether the town list is loaded
    POST /list-import/preview  what a load would do; writes nothing
    POST /list-import/apply    the load: one transaction, a snapshot first, one audit row with counts only
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import list_import, list_load, touch
from ..auth import require_role
from ..db import get_db
from ..models import Role, User

router = APIRouter(prefix="/list-import", tags=["list-import"])

Cell = Optional[str | int | float]


class PlanChoice(BaseModel):
    """The plan an insurance column's answers go to: one of the clinic's plans, or a line of the insurance list."""
    column: str = Field(max_length=list_import.MAX_INSURER_NAME)
    plan_id: Optional[int] = None
    ref_id: Optional[str] = Field(default=None, max_length=80)
    # Lines of the insurance list the column covers (one plan each, linked to the line), when the review offered
    # them for a heading such as "Aetna".
    ref_ids: list[str] = Field(default_factory=list, max_length=4)
    # The clinic's own plan under the heading, even when the insurance list knows it.
    keep: bool = False
    # The lines a column headed by an insurer alone covers; each is its own plan ("Aetna Medicaid"). None or empty:
    # not said, and the column is one plan under its heading.
    lines: list[Literal["commercial", "medicaid", "medicare", "duals"]] = Field(default_factory=list, max_length=4)


class NameChoice(BaseModel):
    """The person's answer for one typed value: one of the review's suggestions, or "keep" (as typed)."""
    kind: Literal["town", "specialty", "subspecialty", "tag", "insurance"]
    typed: str = Field(max_length=list_import.MAX_CELL)
    state: str = Field(default="", max_length=40)
    # The review entry's own key (`ref`), sent back as it came.
    ref: str = Field(default="", max_length=600)
    choice: str = Field(max_length=list_import.MAX_CELL)


class ListLoadIn(BaseModel):
    """Only the columns the person chose, by the list's own names, and one list of cells per row of the file."""
    columns: list[str] = Field(max_length=list_import.MAX_COLUMNS)
    rows: list[list[Cell]] = Field(max_length=list_import.MAX_ROWS)
    # The state of the rows that give none, when the spreadsheet has no state column.
    state: str = Field(default="", max_length=40)
    plans: list[PlanChoice] = Field(default_factory=list, max_length=list_import.MAX_COLUMNS)
    # The person's answers in the review's list of typed values (towns, specialties, subspecialties).
    answers: list[NameChoice] = Field(default_factory=list, max_length=list_import.MAX_ROWS)
    # The rows are the directory's own download (POST /list-export), read by its own rules.
    own_list: bool = False


def _run(body: ListLoadIn, db: Session, user: User, *, apply: bool) -> dict:
    touch.refuse_core_write(db, user.org_id)
    report = list_load.load(db, user, body.columns, body.rows, state=body.state,
                            plans=[p.model_dump() for p in body.plans],
                            answers=[a.model_dump() for a in body.answers], own_list=body.own_list, apply=apply)
    return report.out()


@router.get("")
def list_import_state(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    return list_load.directory_state(db, user)


@router.post("/preview")
def preview_list(body: ListLoadIn, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    return _run(body, db, user, apply=False)


@router.post("/apply")
def apply_list(body: ListLoadIn, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    return _run(body, db, user, apply=True)
