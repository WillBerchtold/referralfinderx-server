"""`POST /requests/addition`: a steward or Master asks ReferralFinderX to add an insurer, a specialty or a town to
the standard lists.

Body `{kind: insurer|specialty|town, text: 1-120 characters, lines?: [..]}` and nothing else. `lines` (insurers only,
at most four of Commercial, Medicaid, Medicare, Duals) says which lines the clinic wants. The text is the clinic's own
words: it is stored once, as the first message of a support ticket (`addition` category, Master triage), after
`phi_guard` and `markup_guard` as every ticket text is. One transaction (`ticket_flow.file_addition_request`): the
ticket and its message, the `vendor_requests` row with `addition_kind`, the `sent_to_vendor` event, the audit row and
one content-free `ticket_received` operator alert, written only after this route's commit lands. The operator's inbox
shows the kind (`addition_kind`) and never the text; the name reaches the operator only through the triage summary.

Answers 201 `{ticket_id, ref, kind}`. A kind outside the three, or none, is 400; lite is 403, and so is staff for the
text form (the role check; see the names form below); a text of the wrong length or with patient-shaped content is
refused before anything is written.

The town picker ("Ask us to add it") calls this route with kind `town`; the contract is the one above.

The names form: the same route also takes `names: [{name, list}]` (1-10 items; `name` 1-80 characters after trim;
`list` `specialty` or `subspecialty`) with kind `specialty` and NO `text` -- exactly one of the two, else 400. Names
are deduped case- and space-insensitively (a duplicate is dropped). The first message is one line per name,
`Specialty: <name>` or `Tag: <name>`, each line through phi_guard and markup_guard; a refused name (or a control
character, which would break the one-line-per-name body) refuses the whole request: 400 naming its position, never
its text. A name the standard list already offers (`vocabulary.standard_name_for`, the type-ahead's whole-form match)
refuses the whole request: 400 `{code: "on_standard_list", items: [{index, name, key, kind}]}` with standard data
only (`index` is the item's 0-based position in the sent `names`). Staff (Basic) may send `names`; the `text` form
stays steward and up; Lite is 403 for both. Held clinics send either form. Answers 201
`{ticket_id, ref, kind, names: <count stored>}`; the text form's answer has no `names`.
"""
from __future__ import annotations

import unicodedata
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from .. import markup_guard, phi_guard, teams_access, ticket_flow, ticket_tech, vocabulary
from ..auth import require_role
from ..db import get_db
from ..models import ADDITION_KINDS, Role, User
from .vocabulary import REQUEST_LIST_KINDS, standard_name_for

router = APIRouter(prefix="/requests", tags=["requests"])

TEXT_MIN = 1
TEXT_MAX = 120
LINES_ALLOWED = ("Commercial", "Medicaid", "Medicare", "Duals")

# The several-names form.
NAMES_MIN = 1
NAMES_MAX = 10
NAME_MIN = 1
NAME_MAX = 80
#: The list a requested name is for -> the word that starts its line in the ticket.
NAME_LIST_LABELS = {"specialty": "Specialty", "subspecialty": "Tag"}  # the app calls that field Tags
assert set(NAME_LIST_LABELS) == set(REQUEST_LIST_KINDS)
#: 400 for a request holding a name the standard list already offers.
ON_STANDARD_LIST = "on_standard_list"
_ONE_FORM = "Send either the text or the names, not both."
_NAMES_COUNT = f"Send between {NAMES_MIN} and {NAMES_MAX} names."
_NAMES_KIND = "Names can only be asked for as specialties."


class AdditionIn(BaseModel):
    """The kind and lines are checked by hand (a plain 400 with no echo); the text by length. `names` is read by
    hand too, so every bad shape is a plain 400."""
    model_config = ConfigDict(extra="forbid")

    kind: Optional[str] = None
    text: Optional[str] = None
    lines: Optional[list[str]] = None
    # The form's technical details note (app/ticket_tech.py keeps the allowlisted values).
    tech_details: Any = None
    # [{name, list}], 1-10 (module docstring).
    names: Any = None


class AdditionOut(BaseModel):
    ticket_id: str
    ref: str
    kind: str
    # The count of names stored; absent from the text form's answer.
    names: Optional[int] = None


def _has_control(value: str) -> bool:
    # Invisible formatting characters (Unicode Cf: direction overrides, isolates, zero-width marks, BOM) would let
    # one name change how its neighboring lines read.
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in "\u2028\u2029"
               or unicodedata.category(ch) == "Cf" for ch in value) or _has_invisible(value)


#: Characters that draw nothing yet are not Cf -- the combining grapheme joiner, the Hangul fillers
#: and the blank Braille pattern.
_INVISIBLE = frozenset("\u034f\u115f\u1160\u3164\uffa0\u2800")


def _has_invisible(value: str) -> bool:
    """An invisible filler, a combining overlay mark (combining class 1: the strike-through and
    slash marks) or a combining mark with no letter under it (first, or after a space). An accent on its letter
    -- precomposed or written decomposed, "Cafe" + U+0301 -- passes."""
    previous = " "
    for ch in value:
        if ch in _INVISIBLE:
            return True
        if unicodedata.category(ch) == "Mn" and (unicodedata.combining(ch) == 1 or previous.isspace()):
            return True
        previous = ch
    return False


def _name_refused(position: int) -> HTTPException:
    return HTTPException(400, f"Name {position} can't be sent as written. Take out anything about a patient or "
                              "anything that looks like web page code, then send again.")


def _read_names(raw: Any) -> list[tuple[int, str, str]]:
    """[(index in the sent list, trimmed name, list)], duplicates dropped (first kept). A plain 400 for any bad
    shape, naming a position and never a name."""
    if not isinstance(raw, list) or not (NAMES_MIN <= len(raw) <= NAMES_MAX):
        raise HTTPException(400, _NAMES_COUNT)
    out: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        position = index + 1
        if not isinstance(item, dict) or set(item) != {"name", "list"}:
            raise HTTPException(400, f"Name {position}: send a name and its list.")
        name, list_name = item["name"], item["list"]
        if list_name not in NAME_LIST_LABELS:
            raise HTTPException(400, f"Name {position}: pick specialty or subspecialty.")
        if not isinstance(name, str):
            raise HTTPException(400, f"Name {position}: write between {NAME_MIN} and {NAME_MAX} characters.")
        name = name.strip()
        if not (NAME_MIN <= len(name) <= NAME_MAX):
            raise HTTPException(400, f"Name {position}: write between {NAME_MIN} and {NAME_MAX} characters.")
        if _has_control(name):
            raise _name_refused(position)
        norm = vocabulary.normalise(name)
        if norm in seen:
            continue
        seen.add(norm)
        out.append((index, name, list_name))
    return out


def _screen(field: str, text: str) -> bool:
    """True when `text` passes phi_guard and markup_guard as every ticket text does. Never keeps the text."""
    try:
        phi_guard.check_text(field, text)
        markup_guard.check_text(field, text)
    except (phi_guard.PhiRefused, phi_guard.InvalidText, phi_guard.TextTooLong, markup_guard.MarkupRefused):
        return False
    return True


def _name_lines(names: list[tuple[int, str, str]]) -> list[str]:
    lines = []
    for index, name, list_name in names:
        line = f"{NAME_LIST_LABELS[list_name]}: {name}"
        if not _screen("body", line):
            raise _name_refused(index + 1)
        lines.append(line)
    if not _screen("body", "\n".join(lines)):
        raise HTTPException(400, "These names together can't be sent as written. Take out anything about a "
                                 "patient, then send again.")
    return lines


def _refuse_known(names: list[tuple[int, str, str]]) -> None:
    vocab = vocabulary.load()
    items = []
    for index, name, list_name in names:
        entry = standard_name_for(vocab, list_name, name)
        if entry is not None:
            items.append({"index": index, "name": entry.canonical, "key": entry.key, "kind": entry.kind})
    if items:
        raise HTTPException(400, {"code": ON_STANDARD_LIST, "items": items})


@router.post("/addition", response_model=AdditionOut, response_model_exclude_none=True, status_code=201)
def request_addition(body: AdditionIn, db: Session = Depends(get_db),
                     user: User = Depends(require_role(Role.staff))):
    if body.text is not None and body.names is not None:
        raise HTTPException(400, _ONE_FORM)
    # The technical details note keeps only allowlisted values (app/ticket_tech.py); what it keeps is read
    # under the prose rules, the same as at POST /tickets.
    phi_guard.check_value("tech_details", ticket_tech.clean(body.tech_details))
    if body.names is not None:
        return _request_names(body, db, user)
    # The text form: steward and up, refused with the same message `require_role(Role.steward)` gives.
    if not teams_access.role_at_least(db, user, Role.steward):
        raise HTTPException(403, teams_access.refusal_message(db, user, Role.steward))
    if body.kind not in ADDITION_KINDS:
        raise HTTPException(400, "Say what to add: an insurer, a specialty or a town.")
    text = (body.text or "").strip()
    if not (TEXT_MIN <= len(text) <= TEXT_MAX):
        raise HTTPException(400, f"Write between {TEXT_MIN} and {TEXT_MAX} characters.")
    lines: list[str] = []
    if body.lines:
        if body.kind != "insurer":
            raise HTTPException(400, "Lines apply to an insurer only.")
        if any(line not in LINES_ALLOWED for line in body.lines) or len(set(body.lines)) != len(body.lines):
            raise HTTPException(400, "Pick from Commercial, Medicaid, Medicare and Duals.")
        lines = list(body.lines)
    ticket, _request = ticket_flow.file_addition_request(db, user, kind=body.kind, text=text, lines=lines,
                                                         tech_details=body.tech_details)
    out = AdditionOut(ticket_id=ticket.id, ref=f"T-{ticket.number}", kind=body.kind)
    db.commit()
    return out


def _request_names(body: AdditionIn, db: Session, user: User) -> AdditionOut:
    """The several-names form (module docstring). Staff and up (the route's own check); nothing is written before
    every name has passed."""
    if body.kind != "specialty":
        raise HTTPException(400, _NAMES_KIND)
    if body.lines is not None:
        raise HTTPException(400, "Lines apply to an insurer only.")
    names = _read_names(body.names)
    lines = _name_lines(names)
    _refuse_known(names)
    ticket, _request = ticket_flow.file_addition_request(db, user, kind="specialty", name_lines=lines,
                                                         tech_details=body.tech_details)
    out = AdditionOut(ticket_id=ticket.id, ref=f"T-{ticket.number}", kind="specialty", names=len(lines))
    db.commit()
    return out
