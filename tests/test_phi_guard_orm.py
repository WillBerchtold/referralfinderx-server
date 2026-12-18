"""The backstop behind the door check: an ORM `before_flush` guard, registered
once at class level on `sqlalchemy.orm.Session` (app/phi_guard.py), so a
patient-shaped value refuses at `flush()`/`commit()` even from a path no route
sees -- a script, a snapshot restore, an approval copying a value from one
column to another.

Every value here is synthetic; see the module docstring in
test_phi_guard_routes.py for the corpus.
"""
import pytest
from sqlalchemy import insert
from sqlalchemy.orm import Session as RawSession
from sqlalchemy.orm.attributes import flag_modified

from app import phi_guard
from app.models import (
    ChangeRequest,
    Office,
    OfficeClosure,
    OfficeCustomValue,
    Organization,
    PersonalNote,
    SupportTicket,
    TicketMessage,
)

from .conftest import _core_insert, auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"

SYNTHETIC_MRN = "SYNTHETIC MRN TEST0000"
CLEAN = "SYNTHETIC clean note: call the front desk, re-verify 03/2026, fax 262-555-0199"


def _office(seeded):
    return seeded["offices"]["cardio_pdvc"]


# --- new rows: every guarded column refuses at flush -------------------------

def test_new_office_with_matching_notes_refuses_at_flush(db_session, seeded):
    office = Office(org_id=seeded["org"].id, provider_name="Synthetic Clinic", notes=SYNTHETIC_MRN)
    db_session.add(office)
    with pytest.raises(phi_guard.PhiRefused) as exc:
        db_session.flush()
    assert exc.value.rules == ("mrn",)
    assert SYNTHETIC_MRN not in str(exc.value)
    db_session.rollback()
    assert db_session.query(Office).filter_by(provider_name="Synthetic Clinic").first() is None


def test_new_personal_note_with_matching_text_refuses_at_flush(db_session, seeded):
    note = PersonalNote(user_id=seeded["users"]["staff"].id, office_id=_office(seeded).id, text=SYNTHETIC_MRN)
    db_session.add(note)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_ticket_with_matching_subject_refuses_at_flush(db_session, seeded):
    ticket = SupportTicket(
        org_id=seeded["org"].id, user_id=seeded["users"]["staff"].id,
        category="data_problem", subject=SYNTHETIC_MRN, status="open",
    )
    db_session.add(ticket)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_ticket_message_with_matching_body_refuses_at_flush(db_session, seeded):
    ticket = SupportTicket(
        org_id=seeded["org"].id, user_id=seeded["users"]["staff"].id,
        category="data_problem", subject="Clean subject", status="open",
    )
    db_session.add(ticket)
    db_session.flush()
    db_session.add(TicketMessage(ticket_id=ticket.id, author_id=seeded["users"]["staff"].id, body=SYNTHETIC_MRN))
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_office_closure_with_matching_reason_refuses_at_flush(db_session, seeded):
    office = _office(seeded)
    closure = OfficeClosure(office_id=office.id, reason=SYNTHETIC_MRN, recorded_by_id=seeded["users"]["steward"].id)
    db_session.add(closure)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_custom_value_with_matching_text_refuses_at_flush(db_session, seeded):
    from app.models import CustomColumn

    col = CustomColumn(org_id=seeded["org"].id, name="Procedures")
    db_session.add(col)
    db_session.flush()
    db_session.add(OfficeCustomValue(office_id=_office(seeded).id, column_id=col.id, value=SYNTHETIC_MRN))
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_change_request_with_matching_payload_notes_as_a_list_refuses_at_flush(db_session, seeded):
    """A match wrapped in a list, refused at the ORM backstop as well as at
    the door. `check_text` alone would skip a non-string `payload["notes"]`
    (`isinstance(value, str)` is false for a list), so `_check_payload_column`
    walks it with `check_value` instead."""
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={"notes": [SYNTHETIC_MRN]}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    with pytest.raises(phi_guard.PhiRefused) as exc:
        db_session.flush()
    assert exc.value.rules == ("mrn",)
    assert SYNTHETIC_MRN not in str(exc.value)
    db_session.rollback()
    assert db_session.query(ChangeRequest).count() == 0


def test_new_change_request_with_matching_payload_reason_as_a_dict_refuses_at_flush(db_session, seeded):
    """The same with a dict rather than a list, on the `reason` key, for a
    lifecycle-shaped payload."""
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="close_office", office_id=_office(seeded).id,
        payload={"reason": {"x": SYNTHETIC_MRN}}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(ChangeRequest).count() == 0


def test_new_change_request_with_a_clean_list_payload_notes_still_saves(db_session, seeded):
    """Guards against over-blocking: a non-string `notes` that carries no
    match at all -- odd, but not this guard's job to refuse on shape alone
    -- still saves through the ORM backstop (the route-level shape check in
    change_requests.py is what refuses the shape; see
    test_phi_guard_routes.py)."""
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={"notes": ["clean", "list", "of", "words"]}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()


def test_a_stored_non_string_static_field_does_not_500_new_values_in(db_session, seeded):
    """The route door (change_requests.py) refuses a non-string STATIC_FIELDS
    value before it is ever written, but a row already on disk -- an older
    row, or one written directly through the ORM the way this test does,
    past the door entirely -- must not crash the next listing. Without the
    type check in `new_values_in` (app/new_values.py), `.strip()` on an int
    `location` raises `AttributeError` while building the response: a 500 on
    `GET /change-requests` for every row in the queue, not only this one."""
    from app.new_values import new_values_in

    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={"location": 5}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    db_session.commit()
    # No crash, and the non-string value is skipped rather than reported as a
    # new value to review.
    assert new_values_in(db_session, seeded["org"].id, cr.payload) == []


def _nest(depth: int, leaf="clean text") -> dict:
    value = leaf
    for _ in range(depth):
        value = {"x": value}
    return value


def test_a_30_deep_payload_notes_refuses_as_too_deep_not_a_500(db_session, seeded):
    """The walk is iterative and bounded (phi_guard.MAX_WALK_DEPTH=20), so a
    pathological shape refuses cleanly instead of a recursion error or a
    500 -- exercised here past the door, at the flush-guard backstop."""
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={"notes": _nest(30)}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    with pytest.raises(phi_guard.PhiPayloadTooDeep) as exc:
        db_session.flush()
    assert exc.value.field == "change_requests.payload.notes"
    db_session.rollback()
    assert db_session.query(ChangeRequest).count() == 0


def test_new_change_request_with_matching_payload_notes_refuses_at_flush(db_session, seeded):
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={"notes": SYNTHETIC_MRN}, changes_summary="", status="Pending",
    )
    db_session.add(cr)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_change_request_with_matching_rejection_reason_refuses_at_flush(db_session, seeded):
    cr = ChangeRequest(
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=_office(seeded).id,
        payload={}, changes_summary="", status="Rejected", rejection_reason=SYNTHETIC_MRN,
    )
    db_session.add(cr)
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


# --- dirty rows: only the changed column is judged ---------------------------

def test_editing_a_guarded_column_to_a_match_refuses(db_session, seeded):
    office = _office(seeded)
    office.notes = SYNTHETIC_MRN
    with pytest.raises(phi_guard.PhiRefused):
        db_session.flush()
    db_session.rollback()


def test_new_office_with_over_ceiling_notes_refuses_at_flush_as_too_long(db_session, seeded):
    """`phi.detect` does not scan a value past `phi.MAX_INPUT_CODEPOINTS`.
    The flush guard checks the ceiling before it calls `phi.detect`, so an
    over-long value is refused as too long rather than read as clean."""
    from app import phi
    padded = ("x" * phi.MAX_INPUT_CODEPOINTS) + " " + SYNTHETIC_MRN
    office = Office(org_id=seeded["org"].id, provider_name="Synthetic Long Notes Clinic", notes=padded)
    db_session.add(office)
    with pytest.raises(phi_guard.TextTooLong) as exc:
        db_session.flush()
    assert exc.value.field == "offices"
    detail = str(exc.value).lower()
    assert "too long" in detail
    assert SYNTHETIC_MRN.lower() not in detail
    db_session.rollback()
    assert db_session.query(Office).filter_by(provider_name="Synthetic Long Notes Clinic").first() is None


def test_a_stored_match_left_untouched_still_saves_on_an_unrelated_edit(db_session, seeded):
    """A status flip on a row that already holds a match must still save --
    the daily sweep clears that row, not this guard."""
    office = _office(seeded)
    _core_insert_office_notes(db_session, office.id, SYNTHETIC_MRN)
    db_session.expire(office)
    office.booking_delay = "2 weeks"
    db_session.commit()
    db_session.refresh(office)
    assert office.notes == SYNTHETIC_MRN
    assert office.booking_delay == "2 weeks"


def _core_insert_office_notes(db_session, office_id, text):
    db_session.execute(
        Office.__table__.update().where(Office.__table__.c.id == office_id).values(notes=text)
    )
    db_session.commit()


# --- the payload column: only a changed PAYLOAD_TEXT_KEYS value is re-judged --
#
# The guard compares each PAYLOAD_TEXT_KEYS value with what was committed and
# judges only the ones that changed. Re-judging every key on any change would
# refuse an ordinary write to `notes` because of an untouched, already-stored,
# over-ceiling `reason` beside it -- a value nobody just wrote. The three
# tests below: an unchanged over-ceiling sibling never blocks a write; a
# *changed* over-ceiling value is still refused; a changed value with a match
# is still refused, ceiling or no ceiling on the sibling.

def _seeded_pending_request(db_session, seeded, payload):
    """A Pending ChangeRequest whose `payload` is inserted through Core --
    bypassing the flush guard -- so it can start out holding text (an
    over-ceiling `reason`) the guard would refuse to write itself. Every
    test below then edits it through the ordinary ORM path."""
    office = _office(seeded)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload=payload, changes_summary="", status="Pending",
    )
    db_session.commit()  # the seeded row is committed before the guarded edit
    return cr


def _replace_payload(db_session, cr, payload):
    cr.payload = payload
    flag_modified(cr, "payload")


def test_an_unchanged_over_ceiling_payload_sibling_does_not_block_a_write(db_session, seeded):
    from app import phi
    over_ceiling = ("x" * phi.MAX_INPUT_CODEPOINTS) + " tail"
    cr = _seeded_pending_request(
        db_session, seeded, {"notes": "clean note", "reason": over_ceiling},
    )
    payload = dict(cr.payload)
    payload["notes"] = "still clean, just edited"
    _replace_payload(db_session, cr, payload)
    db_session.commit()  # must not raise: `reason` never changed
    db_session.refresh(cr)
    assert cr.payload["notes"] == "still clean, just edited"
    assert cr.payload["reason"] == over_ceiling  # untouched, byte for byte


def test_a_changed_over_ceiling_payload_value_is_still_refused(db_session, seeded):
    from app import phi
    over_ceiling = ("x" * phi.MAX_INPUT_CODEPOINTS) + " tail"
    still_over_ceiling = ("y" * phi.MAX_INPUT_CODEPOINTS) + " tail"
    cr = _seeded_pending_request(
        db_session, seeded, {"notes": "clean note", "reason": over_ceiling},
    )
    payload = dict(cr.payload)
    payload["reason"] = still_over_ceiling  # changed, and still too long
    _replace_payload(db_session, cr, payload)
    with pytest.raises(phi_guard.TextTooLong) as exc:
        db_session.flush()
    assert still_over_ceiling.lower() not in str(exc.value).lower()
    db_session.rollback()
    db_session.refresh(cr)
    assert cr.payload["reason"] == over_ceiling  # the refused write never landed


def test_a_changed_payload_value_with_a_match_is_refused(db_session, seeded):
    """A changed value is judged in full even beside an untouched,
    over-ceiling sibling -- the sibling's own re-judgment is skipped, but
    the changed key's is not."""
    from app import phi
    over_ceiling = ("x" * phi.MAX_INPUT_CODEPOINTS) + " tail"
    cr = _seeded_pending_request(
        db_session, seeded, {"notes": "clean note", "reason": over_ceiling},
    )
    payload = dict(cr.payload)
    payload["notes"] = SYNTHETIC_MRN  # changed, and now a match
    _replace_payload(db_session, cr, payload)
    with pytest.raises(phi_guard.PhiRefused) as exc:
        db_session.flush()
    assert exc.value.field.startswith("change_requests.payload.notes")
    assert exc.value.rules == ("mrn",)
    assert SYNTHETIC_MRN not in str(exc.value)
    db_session.rollback()
    db_session.refresh(cr)
    assert cr.payload["notes"] == "clean note"  # the refused write never landed


# --- approval copying ---------------------------------------------------------

def test_approving_a_request_whose_payload_notes_match_is_refused(client, db_session, seeded):
    office = _office(seeded)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload={"notes": SYNTHETIC_MRN}, changes_summary="", status="Pending",
    )
    db_session.commit()  # must survive the approve's own rollback below
    resp = client.post(f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "phi_refused"
    # The failed flush leaves the shared `office` object's in-memory `notes`
    # attribute dirty (set by the route's own `setattr` before the guard
    # fired) even after get_db's `db.close()` -- an explicit rollback is what
    # actually discards that pending change before this session is touched
    # again.
    db_session.rollback()
    db_session.refresh(cr)
    assert cr.status == "Pending"


def test_approving_a_request_whose_payload_notes_is_over_ceiling_is_refused_as_too_long(
    client, db_session, seeded,
):
    """The approval backstop: a Pending row's stored `payload.notes` longer
    than the ceiling -- an older row, or one from a script that bypassed the
    door -- is not re-checked for length at approval (only nulls are
    normalized there). The ORM flush guard catches it the moment
    `setattr(office, "notes", ...)` dirties the column and this session
    commits."""
    from app import phi
    office = _office(seeded)
    padded = ("x" * phi.MAX_INPUT_CODEPOINTS) + " " + SYNTHETIC_MRN
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload={"notes": padded}, changes_summary="", status="Pending",
    )
    db_session.commit()  # must survive the approve's own rollback below
    resp = client.post(f"/change-requests/{cr.id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 400, resp.text
    assert SYNTHETIC_MRN not in resp.text
    assert "too long" in resp.text.lower()
    db_session.rollback()
    db_session.refresh(cr)
    assert cr.status == "Pending"


def test_approving_with_a_clean_remap_succeeds(client, db_session, seeded):
    office = _office(seeded)
    cr = _core_insert(
        db_session, ChangeRequest,
        org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id,
        change_type="update", office_id=office.id,
        payload={"notes": SYNTHETIC_MRN}, changes_summary="", status="Pending",
    )
    db_session.commit()
    resp = client.post(
        f"/change-requests/{cr.id}/approve", json={"remap": {"notes": "Front desk confirmed, no changes"}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "Approved"


# --- a plain Session(engine) writer, the shape a standalone script uses -------

def test_a_plain_session_writer_is_also_guarded(seeded, db_session):
    """Proves the listener is class-level: it reaches any `Session(engine)`,
    not only the app's own SessionLocal or the test's sessionmaker -- the
    shape a standalone script uses."""
    engine = db_session.get_bind()
    raw = RawSession(bind=engine)
    try:
        raw.add(Office(org_id=seeded["org"].id, provider_name="Copy-shaped write", notes=SYNTHETIC_MRN))
        with pytest.raises(phi_guard.PhiRefused):
            raw.flush()
    finally:
        raw.rollback()
        raw.close()


# --- static check: no raw/Core write targets a guarded column ---------------

# --- static check helpers: no raw/Core write targets a guarded column -------
#
# Module level, not nested in the test below, so
# `test_ast_check_flags_every_core_and_raw_write_shape` can run this exact
# logic over a synthetic snippet per write shape without a second, driftable
# copy of it.
#
# Looking for a guarded column only among an `update()`/`insert()` call's OWN
# arguments would miss `update(Office).where(...).values(notes=x)`,
# `Office.__table__.update().values(notes=...)` and
# `insert(Office.__table__).values(notes=..., ...)`: in SQLAlchemy Core,
# `update`/`insert` name the table, and the *values* -- where a guarded
# column would actually appear -- are a separate `.values(...)` call chained
# onto the result. The walk below reads that call too.
import ast as _ast  # noqa: E402
import re as _re  # noqa: E402

from ._schema_template import create_schema

# Every function/method name whose call shape can write without going through
# the ORM's dirty/new tracking. "values" is Core's own way of naming the
# columns an insert/update actually writes -- see
# `_is_insert_or_update_values_call` below for why it needs its own, narrower
# trigger rather than sitting in this set directly (nearly every object in
# this codebase has a `.values()` method of some kind; only one chained onto
# `insert(...)`/`update(...)` is this shape).
#
# `update`/`insert` stay column-matched below (`_dict_key_strings`): Core's
# write target is a real, inspectable table, and most `update`/`insert`
# calls in this codebase never touch a guarded column at all, so a blanket
# ban here would just be noise a human re-reads and ignores.
_BULK_WRITE_NAMES = {"update", "insert"}

# The three `Session` bulk-write methods skip the ORM `before_flush` listener
# entirely -- no `session.new`/`session.dirty` entry is ever created for any
# of them, whatever they write -- so, unlike `update`/`insert` above, there is
# no safe "only flag it if a guarded column shows up" rule for these three:
# the guard cannot see the write at all, so any call to one of them is
# flagged outright, whatever shape its arguments take. Column-key matching
# only catches a guarded column name sitting as a literal dict key inside the
# call's own argument subtree, so it would miss a constructor keyword
# (`bulk_save_objects([Office(notes=x)])`, no dict node anywhere), a mapping
# list bound to a variable first (`m = [{"notes": x}];
# bulk_update_mappings(ChangeRequest, m)`, the dict lives in a sibling
# statement the call's own AST subtree never reaches), and any call whose
# argument isn't literally inspectable at all (built by a helper, loaded
# from a fixture, ...).
_SESSION_BULK_WRITE_NAMES = {
    "bulk_insert_mappings", "bulk_save_objects", "bulk_update_mappings",
}

# Model class name -> table name, for the same handful of guarded tables
# GUARDED_COLUMNS itself names (every model this test file already imports at
# module level). Used to scope the two write shapes below by (table, column)
# rather than by a bare column name alone -- see `_target_table_name`.
_MODEL_TABLE_NAMES: dict[str, str] = {
    cls.__name__: cls.__tablename__
    for cls in (
        ChangeRequest, Office, OfficeClosure, OfficeCustomValue, PersonalNote,
        SupportTicket, TicketMessage,
        # A script may rename an organization's row; organizations has no guarded column, and naming it
        # lets the check see that.
        Organization,
    )
}


def _callee_name(node: _ast.Call) -> str | None:
    func = node.func
    if isinstance(func, _ast.Attribute):
        return func.attr
    if isinstance(func, _ast.Name):
        return func.id
    return None


def _dict_key_strings(node: _ast.AST):
    """Every guarded-column-shaped dict key inside `node` -- covers a literal
    `{"notes": ...}` argument and a `dict(notes=...)` call alike, both real
    shapes a bulk update's values can take."""
    for n in _ast.walk(node):
        if isinstance(n, _ast.Dict):
            for key in n.keys:
                if isinstance(key, _ast.Constant) and isinstance(key.value, str):
                    yield key.value
        elif isinstance(n, _ast.Call) and _callee_name(n) == "dict":
            for kw in n.keywords:
                if kw.arg:
                    yield kw.arg


def _own_key_strings(node: _ast.Call):
    """Every guarded-column-shaped key `node` itself carries: a keyword
    argument (`.values(notes=x)`, `insert(t).values(notes=x)`) as well as any
    dict-shaped argument (`_dict_key_strings`, covering `.values({"notes": x})`
    and a bulk update's dict literal alike)."""
    for kw in node.keywords:
        if kw.arg:
            yield kw.arg
    for arg in node.args:
        yield from _dict_key_strings(arg)


def _is_insert_or_update_values_call(node: _ast.Call) -> bool:
    """Whether `node` is a `.values(...)` call chained onto an
    `insert(...)`/`update(...)` receiver, however deep -- Core's real write
    shape: `update(Table)`/`Table.update()` and `insert(Table)`/
    `Table.insert()` only ever *name* the table; the columns actually being
    written arrive in a `.values(...)` chained after it
    (`update(Office).where(...).values(notes=x)`,
    `Office.__table__.update().values(notes=...)`,
    `insert(Office.__table__).values(notes=..., ...)`). Walking only
    `update(...)`/`insert(...)`'s own arguments never sees any of that; the
    guarded-column names are on this call instead, one level up in the
    chain."""
    if _callee_name(node) != "values" or not isinstance(node.func, _ast.Attribute):
        return False
    receiver = node.func.value
    return any(
        isinstance(n, _ast.Call) and _callee_name(n) in ("insert", "update")
        for n in _ast.walk(receiver)
    )


def _sql_literal_strings(node: _ast.AST):
    """Every string literal SQL text reachable from `node`: a `text(...)`
    call's own string args, wherever one sits inside `node`'s subtree
    (`execute(text("..."))`), and a string literal passed directly to an
    `execute(...)` call with no `text()` wrapper at all -- the raw DB-API
    shape (`cursor.execute("UPDATE ... SET notes = %s", ...)`), which a walk
    looking only for a nested `text(...)` call would never match."""
    for n in _ast.walk(node):
        if isinstance(n, _ast.Call) and _callee_name(n) in ("text", "execute"):
            for arg in n.args:
                if isinstance(arg, _ast.Constant) and isinstance(arg.value, str):
                    yield arg.value


def _sql_assigns_a_guarded_column(sql: str, column: str) -> bool:
    """`column = ...` -- an UPDATE's SET clause (including a `DO UPDATE SET`
    upsert clause, which names no table of its own between `UPDATE` and
    `SET`), or a WHERE/bound-param mention worth a human's second look."""
    return bool(_re.search(rf"\b{_re.escape(column)}\b\s*=", sql))


def _sql_target_table(sql: str) -> str | None:
    """The table one `UPDATE ... SET` or `INSERT INTO ...` statement in
    `sql` targets, or `None` if neither pattern is found.

    `_sql_literal_strings` reads a raw `cursor.execute("...")` call's own
    string as well as a `text(...)`-wrapped one, so the scan can reach SQL
    for tables outside GUARDED_COLUMNS -- an upsert into `field_sources`
    (`INSERT INTO field_sources (..., value, ..., notes) ... ON CONFLICT
    (...) DO UPDATE SET value = EXCLUDED.value, ..., notes = EXCLUDED.notes`),
    for example, sets columns named `value` and `notes` on a table that is
    not guarded. Table-scoping `_sql_assigns_a_guarded_column`'s check by
    this function's result (falling back to every guarded column,
    table-agnostic, only when neither pattern matches at all) keeps that
    from flagging a same-named column on an unrelated table on sight -- the
    same reason `_insert_column_list` below is table-scoped rather than
    matching a bare column name."""
    match = _re.search(r"update\s+([\"'`\[]?\w+[\"'`\]]?)\s+set\b", sql, _re.IGNORECASE)
    if match:
        return match.group(1).strip("\"'`[]")
    match = _re.search(r"insert\s+into\s+([\"'`\[]?\w+[\"'`\]]?)", sql, _re.IGNORECASE)
    if match:
        return match.group(1).strip("\"'`[]")
    return None


def _insert_column_list(sql: str) -> tuple[str, list[str]] | None:
    """`(table, [columns])` for the first `INSERT INTO <table> (<cols>) ...
    VALUES` statement in `sql`, or `None` if it names none.

    Table-scoped, unlike `_sql_assigns_a_guarded_column` above: an INSERT's
    column list names every column the statement touches, guarded or not,
    and this codebase has more than one table with a plain `notes` or
    `value` column that is not in GUARDED_COLUMNS at all
    (`field_sources.value`, `field_sources.notes`). Matching the column name
    alone, table-agnostic, the way the assignment form above does, would
    flag both of those, for a column that was never guarded in the first
    place. Requiring the INSERT's own table name to be one of
    GUARDED_COLUMNS' keys keeps this pinned to the same (table, column)
    pairs the ORM flush guard itself protects."""
    match = _re.search(
        r"insert\s+into\s+([\"'`\[]?\w+[\"'`\]]?)\s*\(([^)]*)\)\s*.*?\bvalues\b",
        sql, _re.IGNORECASE | _re.DOTALL,
    )
    if not match:
        return None
    table = match.group(1).strip("\"'`[]")
    columns = [c.strip().strip("\"'`[]") for c in match.group(2).split(",")]
    return table, columns


# Raw SQL writes to a guarded column that are accepted on purpose, as
# (relative path, kind, column). It is empty: the AST check below runs with
# no exceptions at all. A future write that must reach a guarded column
# another way is named here with its own reason, the same way route_audit.py's
# UNAUTHENTICATED_ALLOWLIST and test_tenant_isolation.py's ALLOW_LISTED name
# theirs.
_KNOWN_RAW_SQL_WRITES: set[tuple[str, str, str]] = set()


def _target_table_name(node: _ast.Call, model_tables: dict[str, str]) -> str | None:
    """The table `node`'s own call chain writes to, when it is spelled in
    source as a known model name or `Model.__table__` reachable anywhere
    inside `node`'s subtree (its receiver chain, e.g. `db.query(Office)...`
    or `Office.__table__.update()...` -- `node` here is the outer `.update(
    )`/`.values(...)` call, so its receiver is part of its own subtree) --
    or `None` when no such name is found (a table built dynamically, passed
    through a variable, or otherwise not literally inspectable).

    `None` is the same "cannot resolve" signal `_sql_target_table` already
    returns for a raw-SQL statement whose table this regex-based reading
    cannot name; callers give it the same conservative treatment: fall back
    to matching *any* guarded column, table-agnostic, rather than silently
    passing a write this walk cannot pin to a table."""
    for n in _ast.walk(node):
        if isinstance(n, _ast.Attribute) and n.attr == "__table__" and isinstance(n.value, _ast.Name):
            if n.value.id in model_tables:
                return model_tables[n.value.id]
        elif isinstance(n, _ast.Name) and n.id in model_tables:
            return model_tables[n.id]
    return None


def _guarded_write_offenders(tree: _ast.AST, guarded_columns_by_table: dict[str, tuple[str, ...]]):
    """Every `(kind, column)` this write-shape walk finds in `tree`.

    The two ORM/Core write shapes below (`_BULK_WRITE_NAMES` and the
    `.values(...)` shape) are scoped to (table, column) pairs, not a bare
    column name: a call whose table this walk can name (`_target_table_name`)
    is only flagged for a key that is one of *that table's* guarded columns
    -- the same table-scoping `_sql_assigns_a_guarded_column` and
    `_insert_column_list` already give the raw-SQL shapes below, and for the
    same reason (see their docstrings): this codebase has more than one
    table with a same-named column that is not guarded at all
    (`field_sources.value`, `field_sources.notes`), and a bare-name match
    would flag a write to one of those the moment it happened to also use
    this call shape. A call whose table this walk cannot name at all still
    falls back to matching any guarded column, so table-scoping never
    narrows the catch for an unresolvable table."""
    guarded_columns = {col for cols in guarded_columns_by_table.values() for col in cols}
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        name = _callee_name(node)
        if name in _SESSION_BULK_WRITE_NAMES:
            # Blanket ban: the guard cannot see
            # what any of these three write, so every call is an offender,
            # not only one whose arguments happen to spell a guarded
            # column literally.
            yield (name, "*")
        if name in _BULK_WRITE_NAMES:
            table = _target_table_name(node, _MODEL_TABLE_NAMES)
            candidates = guarded_columns_by_table.get(table, ()) if table else guarded_columns
            for key in _dict_key_strings(node):
                if key in candidates:
                    yield (name, key)
        if _is_insert_or_update_values_call(node):
            table = _target_table_name(node, _MODEL_TABLE_NAMES)
            candidates = guarded_columns_by_table.get(table, ()) if table else guarded_columns
            for key in _own_key_strings(node):
                if key in candidates:
                    yield ("values(...)", key)
        if name == "execute":
            for sql in _sql_literal_strings(node):
                table = _sql_target_table(sql)
                candidates = guarded_columns_by_table.get(table, ()) if table else guarded_columns
                for column in candidates:
                    if _sql_assigns_a_guarded_column(sql, column):
                        yield ("execute(...)", column)
                inserted = _insert_column_list(sql)
                if inserted is not None:
                    ins_table, columns = inserted
                    for column in guarded_columns_by_table.get(ins_table, ()):
                        if column in columns:
                            yield ("execute(...)", column)


def test_no_core_update_targets_a_guarded_column():
    """None of the write shapes that bypass the flush guard entirely --
    because none of them go through `session.new`/`session.dirty` -- ever
    names a guarded column: ORM bulk `Query.update({...})`, a plain
    `.update({...})`, `insert(...)`/`Table.insert()` (bare or chained with
    `.values(...)`, keywords or a dict), `bulk_insert_mappings`,
    `bulk_save_objects`, and `execute(text(...))` or a raw DB-API
    `cursor.execute("...")` with no `text()` wrapper at all. No listed
    column is written this way today -- this pins it so a future change
    that adds one is caught here instead of in production.

    An AST walk, not a regex: a regex on `.update({` followed by a quoted
    key misses `insert()`, `bulk_insert_mappings`, `bulk_save_objects` and
    `execute(text(...))` entirely, and also a bulk update whose dict is
    built with `dict(notes=...)` rather than a literal. This still is not
    full semantic understanding of what table a statement targets --
    nothing here is -- so it stays conservative on purpose: a false
    positive just means a human reads one extra line; a silent miss is the
    failure mode that matters. See the module-level helpers above."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent

    offenders = []
    for path in list(root.glob("app/**/*.py")) + list(root.glob("*.py")) + list(root.glob("tools/*.py")):
        if path.name.startswith("test_"):
            continue
        source = path.read_text(encoding="utf-8")
        try:
            tree = _ast.parse(source, filename=str(path))
        except SyntaxError:
            continue
        rel = str(path.relative_to(root))
        for kind, key in _guarded_write_offenders(tree, phi_guard.GUARDED_COLUMNS):
            if (rel, kind, key) in _KNOWN_RAW_SQL_WRITES:
                continue
            offenders.append((rel, kind, key))
    assert offenders == []


def test_ast_check_flags_every_core_and_raw_write_shape():
    """Runs the module-level helpers above -- the same ones
    `test_no_core_update_targets_a_guarded_column` uses, not a second copy
    that could drift from it -- over one synthetic snippet per write shape
    that bypasses the flush guard, so a future edit that quietly narrows the
    check fails here."""

    def offenders(src: str) -> list[tuple[str, str]]:
        return list(_guarded_write_offenders(_ast.parse(src), phi_guard.GUARDED_COLUMNS))

    # Every write shape, the plain ones and the chained Core and raw DB-API
    # ones alike, so this one test proves the whole vocabulary.
    shapes = {
        "Query.update with a dict literal": 'db.query(Office).filter(Office.id == 1).update({"notes": x})',
        "bulk_insert_mappings with dict literals": 'db.bulk_insert_mappings(Office, [{"notes": x}])',
        "bulk_update_mappings with dict literals": 'db.bulk_update_mappings(ChangeRequest, [{"id": cr_id, "payload": x}])',
        "execute(text(UPDATE ... SET notes = ...))": 'db.execute(text("UPDATE offices SET notes = :n"), {"n": x})',
        "Core update(Model).values(notes=...)":
            "db.execute(update(Office).where(Office.id == 1).values(notes=x))",
        "Core Table.update().values(notes=...)":
            "db.execute(Office.__table__.update().where(Office.__table__.c.id == 1).values(notes=x))",
        "Core insert(Table).values(notes=...)":
            "db.execute(insert(Office.__table__).values(org_id=o, notes=x))",
        "Core insert(Table).values({dict})":
            'db.execute(insert(Office.__table__).values({"notes": x}))',
        "execute(text(INSERT ... (notes) VALUES ...))":
            'db.execute(text("INSERT INTO offices (org_id, notes) VALUES (:o, :n)"), {"o": o, "n": x})',
        "psycopg2 cur.execute(UPDATE ... SET notes = %s)":
            'cur.execute("UPDATE offices SET notes = %s WHERE id = %s", (x, 1))',
    }
    missed = [label for label, src in shapes.items() if not offenders(src)]
    assert missed == [], f"the AST check does not flag: {missed}"


def test_ast_check_flags_bulk_write_calls_the_column_walk_missed():
    """The column-key walk `_BULK_WRITE_NAMES` uses (via `_dict_key_strings`)
    only ever sees a guarded column name that is a literal dict key
    somewhere inside the call's own argument subtree. Three real shapes sail
    straight past that, which is why `_SESSION_BULK_WRITE_NAMES` has a
    blanket ban:

    1. a constructor keyword -- `Office(notes=x)` inside the list is a
       `Call`, not a `Dict` or a `dict(...)` call, so no dict key is ever
       seen;
    2. a mapping list bound to a variable first -- the dict literal sits in
       a sibling assignment statement, outside the call expression's own
       AST subtree entirely;
    3. `bulk_insert_mappings` given an opaque argument (built elsewhere,
       passed through) that never spells a guarded column, or any other
       column, in source at all -- there is nothing here for a column-match
       walk to ever find, which is exactly why this shape needs the blanket
       ban rather than a smarter walk: the guard cannot see the write
       either way.

    Each is caught unconditionally, because the call itself -- not its
    arguments -- is the offender."""

    def offenders(src: str) -> list[tuple[str, str]]:
        return list(_guarded_write_offenders(_ast.parse(src), phi_guard.GUARDED_COLUMNS))

    shapes = {
        "bulk_save_objects with a constructor keyword":
            "db.bulk_save_objects([Office(notes=x)])",
        "bulk_update_mappings with a variable-bound mapping list":
            'mappings = [{"notes": x}]\ndb.bulk_update_mappings(ChangeRequest, mappings)',
        "bulk_insert_mappings with an opaque, non-dict argument":
            "db.bulk_insert_mappings(Office, build_rows_elsewhere())",
    }
    missed = [label for label, src in shapes.items() if not offenders(src)]
    assert missed == [], f"the AST check does not flag: {missed}"
