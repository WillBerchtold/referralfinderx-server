"""Screen every clinic free-text field on save and leave a

One hook, not a call per route: an `after_flush` listener on every SQLAlchemy Session in this process
(registered by `app/db.py`, beside the patient-information guard), so every writer of these columns is
covered -- the routes, change-request approval copying a payload onto an office, the scripts.

- **Never refused.** The save goes ahead whatever the rules say. The flag row is written with a Core
  insert inside a savepoint (Postgres), so even a failed flag write cannot fail or roll back the save;
  a failure logs one line naming the table and field only.
- **Kept as typed.** Nothing here writes to the screened row. The flag row holds no copy of the text.
- **Never shown to other clinics** (nor to the clinic that typed it): the rows are read only by the
  platform's own staff.
- A new row is screened on every listed field it holds; an existing row only on a field whose value
  changed in this flush, so re-saving an unchanged note leaves no second flag.

`SCREENED_FIELDS` is the full list of clinic free-text fields: the clinic-typed columns of
`phi_guard.GUARDED_COLUMNS` (the code's own list of typed free text, door-checked and swept), plus the
custom column names a Master types. Left out on purpose: `vendor_requests.owner_note`, which only
ReferralFinderX staff type.
"""
from __future__ import annotations

import logging

from sqlalchemy import event, insert, inspect, select
from sqlalchemy.orm import Session, attributes

from . import phi_guard
from .text_flag import find_flags

logger = logging.getLogger("app.text_flag")

# table -> the fields screened on it. A plain name is a text column; "payload.<key>" is that key of the
# JSON column `payload`; "<column>[]" is every string anywhere inside that JSON column.
SCREENED_FIELDS: dict[str, tuple[str, ...]] = {
    "offices": ("notes",),
    "personal_notes": ("text",),
    "office_closures": ("reason", "notes"),
    "office_custom_values": ("value",),
    "custom_columns": ("name",),
    "change_requests": ("changes_summary", "rejection_reason",
                        *(f"payload.{key}" for key in phi_guard.PAYLOAD_TEXT_KEYS)),
    "support_tickets": ("subject",),
    "ticket_messages": ("body",),
    "teams": ("name", "description"),
}

# A direct office edit logs a change request of this type carrying the edited values (app/routers/offices.py).
# It is a trace of a write the screen already sees on the office itself, so it is not screened again.
ECHO_CHANGE_TYPE = "direct_edit"

# How a row with no `org_id` of its own finds its organization: (its column, the table that column
# names, that table's key). Read with a Core select after the flush, so a parent written in the same
# flush is already there.
_ORG_VIA: dict[str, tuple[str, str]] = {
    "office_id": ("offices", "id"),
    "ticket_id": ("support_tickets", "id"),
}


def _column_of(field: str) -> str:
    return field.split(".", 1)[0].removesuffix("[]")


def _values(field: str, raw: object) -> list[object]:
    """The strings a field holds in `raw` (the column's value)."""
    if field.endswith("[]"):
        try:
            return list(phi_guard.iter_strings(raw))
        except Exception:  # noqa: BLE001 -- an odd shape is simply not screened
            return []
    if "." in field:
        key = field.split(".", 1)[1]
        return [raw.get(key)] if isinstance(raw, dict) else []
    return [raw]


def _hits(field: str, raw: object) -> tuple[list[str], tuple[str, ...]]:
    """The rules the field's strings trip, and those strings (only to match one value saved in two places
    in one flush; never stored)."""
    found: list[str] = []
    flagged: list[str] = []
    for value in _values(field, raw):
        hits = find_flags(value)
        if hits:
            flagged.append(value)
        for rule_id in hits:
            if rule_id not in found:
                found.append(rule_id)
    return found, tuple(flagged)


def _changed(obj, field: str) -> tuple[bool, object]:
    """(changed in this flush, its new value). A JSON key counts as changed when the key's value differs
    from the committed one."""
    column = _column_of(field)
    history = attributes.get_history(obj, column)
    if not history.has_changes():
        return False, None
    new = history.added[0] if history.added else getattr(obj, column, None)
    if field.endswith("[]") or "." not in field:
        return True, new
    old = history.deleted[0] if history.deleted else (history.unchanged[0] if history.unchanged else None)
    key = field.split(".", 1)[1]
    old_value = old.get(key) if isinstance(old, dict) else None
    new_value = new.get(key) if isinstance(new, dict) else None
    return old_value != new_value, new


def _org_id(session: Session, obj) -> str | None:
    org_id = getattr(obj, "org_id", None)
    if org_id:
        return org_id
    tables = obj.__class__.metadata.tables
    for column, (parent, key) in _ORG_VIA.items():
        ref = getattr(obj, column, None)
        if ref is None or parent not in tables:
            continue
        parent_table = tables[parent]
        return session.connection().execute(
            select(parent_table.c.org_id).where(parent_table.c[key] == ref)).scalar_one_or_none()
    return None


def _record_key(obj) -> str:
    key = inspect(obj).mapper.primary_key_from_instance(obj)
    return ":".join("" if part is None else str(part) for part in key)


def _flags_for(session: Session, obj, *, new: bool) -> list[dict]:
    table = getattr(obj, "__tablename__", None)
    fields = SCREENED_FIELDS.get(table)
    if not fields:
        return []
    if table == "change_requests" and getattr(obj, "change_type", None) == ECHO_CHANGE_TYPE:
        return []  # the trace of a direct edit; the value is screened where it was written
    rows = []
    for field in fields:
        if new:
            raw = getattr(obj, _column_of(field), None)
        else:
            changed, raw = _changed(obj, field)
            if not changed:
                continue
        found, flagged = _hits(field, raw)
        if found:
            rows.append({"table_name": table, "field": field, "rule": found[0], "rules": ",".join(found),
                         "obj": obj, "text": flagged})
    return rows


def _write(session: Session, row: dict) -> None:
    from .models import TextFlag  # noqa: PLC0415 -- app.db imports this module before the models exist

    obj = row.pop("obj")
    row.pop("text", None)
    conn = session.connection()

    def write() -> None:
        # The organization lookup is a statement too, so it runs inside the savepoint with the insert: a
        # failure in either rolls back to the savepoint, never the save's transaction.
        values = {**row, "org_id": _org_id(session, obj), "record_key": _record_key(obj)}
        conn.execute(insert(TextFlag.__table__).values(**values))

    if conn.dialect.name == "postgresql":
        with conn.begin_nested():
            write()
    else:
        write()


def _one_per_value(found: list[dict]) -> list[dict]:
    """One flag per flagged value per flush. A direct office edit also logs a change request carrying the
    same words; that echo is dropped when the value is flagged on another table in the same flush."""
    def echo(row: dict) -> bool:
        return row["table_name"] == "change_requests"

    kept: list[dict] = []
    seen: set[tuple[str, ...]] = set()
    for row in sorted(found, key=echo):  # stable: the first source of a value wins over its echo
        if row["text"] in seen:
            continue
        seen.add(row["text"])
        kept.append(row)
    return kept


def _screen(session: Session, flush_context) -> None:
    """`after_flush`: the rows are written, their keys known, and each attribute's history still holds
    what this flush changed."""
    found: list[dict] = []
    try:
        for obj in list(session.new):
            found += _flags_for(session, obj, new=True)
        for obj in list(session.dirty):
            if session.is_modified(obj, include_collections=False):
                found += _flags_for(session, obj, new=False)
    except Exception as exc:  # noqa: BLE001 -- the screen never stands in the way of a save
        logger.warning("Text flag screen skipped a flush (%s)", type(exc).__name__)
        return
    for row in _one_per_value(found):
        table, field = row["table_name"], row["field"]
        try:
            _write(session, row)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Text flag not recorded for %s.%s (%s)", table, field, type(exc).__name__)


event.listen(Session, "after_flush", _screen)
