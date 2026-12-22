"""The door check on every write path that carries a guarded free-text field:
a synthetic match is refused with a 422 naming the kind of match and nothing
else, and never reaches the response body, a table row, or the log; ordinary
text -- including a phone number and a re-verify date, which look enough like
the flagged patterns to be worth pinning -- still saves.

Every value here is synthetic. No real patient-shaped text appears anywhere in
this file.
"""
import logging

import pytest
from sqlalchemy import func, select

from app import phi_guard
from app.db import Base
from app.models import (
    ChangeRequest,
    CustomColumn,
    Office,
    OfficeCustomValue,
    PersonalNote,
    SupportTicket,
)

from .conftest import auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"

# One string per rule, each checked to trip exactly that rule and no other.
# Never a real identifier -- "SYNTHETIC" and a placeholder value.
SYNTHETIC = {
    "ssn": "SYNTHETIC SSN 000-00-0000",
    "dob": "SYNTHETIC DOB 01/01/1900",
    "mrn": "SYNTHETIC MRN TEST0000",
    "member-id": "SYNTHETIC member ID TEST0000",
    "patient-name": "SYNTHETIC patient Zzsynthetic",
}

# Ordinary text that must never be blocked: a note with a normal date and an
# office phone number is exactly the shape a real front-desk note takes.
CLEAN = "SYNTHETIC clean note: call the front desk, re-verify 03/2026, fax 262-555-0199"


def _office_id(seeded) -> int:
    return seeded["offices"]["cardio_pdvc"].id


def _clean_ticket(client, headers) -> str:
    resp = client.post(
        "/tickets",
        json={"category": "data_problem", "subject": "Clean subject", "body": CLEAN},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _clean_note(client, office_id, headers) -> int:
    resp = client.post(f"/notes/{office_id}", json={"text": CLEAN}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _clean_change_request(client, office_id, headers) -> str:
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0100"}},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


# --- case builders ------------------------------------------------------------
#
# Each returns (method, url, json_body_with_placeholder_filled, headers). The
# placeholder is filled by the test with SYNTHETIC[rule] or CLEAN.

def _case_note_create(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return "post", f"/notes/{office_id}", {"text": value}, auth_headers(STAFF)


def _case_note_update(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    note_id = _clean_note(client, office_id, auth_headers(STAFF))
    return "patch", f"/notes/item/{note_id}", {"text": value}, auth_headers(STAFF)


def _case_office_create_notes(client, db_session, seeded, value):
    return "post", "/offices", {"provider_name": "Synthetic Clinic", "notes": value}, auth_headers(STEWARD)


def _case_office_create_custom(client, db_session, seeded, value):
    if not db_session.query(CustomColumn).filter_by(org_id=seeded["org"].id, name="Procedures").first():
        db_session.add(CustomColumn(org_id=seeded["org"].id, name="Procedures"))
        db_session.commit()
    return (
        "post", "/offices",
        {"provider_name": "Synthetic Clinic", "custom": {"Procedures": value}},
        auth_headers(STEWARD),
    )


def _case_office_update_notes(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return "patch", f"/offices/{office_id}", {"notes": value}, auth_headers(STEWARD)


def _ensure_procedures_column(db_session, seeded):
    if not db_session.query(CustomColumn).filter_by(org_id=seeded["org"].id, name="Procedures").first():
        db_session.add(CustomColumn(org_id=seeded["org"].id, name="Procedures"))
        db_session.commit()


def _case_office_update_custom(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    _ensure_procedures_column(db_session, seeded)
    return "patch", f"/offices/{office_id}", {"custom": {"Procedures": value}}, auth_headers(STEWARD)


def _case_change_request_update_notes(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return (
        "post", "/change-requests",
        {"change_type": "update", "office_id": office_id, "payload": {"notes": value}},
        auth_headers(STAFF),
    )


def _case_change_request_bulk_update_notes(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return (
        "post", "/change-requests",
        {"change_type": "bulk_update", "office_ids": [office_id], "payload": {"notes": value}},
        auth_headers(STAFF),
    )


def _case_change_request_add_office_notes(client, db_session, seeded, value):
    return (
        "post", "/change-requests",
        {"change_type": "add_office", "payload": {"provider_name": "Synthetic New Office", "notes": value}},
        auth_headers(STAFF),
    )


def _case_change_request_add_offices_notes(client, db_session, seeded, value):
    return (
        "post", "/change-requests",
        {
            "change_type": "add_offices",
            "payload": {
                "provider_name": "Synthetic Multi Office", "notes": value,
                "locations": [{"location": "Waukesha", "region": "Waukesha County"}],
            },
        },
        auth_headers(STAFF),
    )


def _case_change_request_close_reason(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return (
        "post", "/change-requests",
        {"change_type": "close_office", "office_id": office_id, "payload": {"reason": value}},
        auth_headers(STAFF),
    )


def _case_change_request_close_notes(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return (
        "post", "/change-requests",
        {"change_type": "close_office", "office_id": office_id,
         "payload": {"reason": "Synthetic clean reason", "notes": value}},
        auth_headers(STAFF),
    )


def _case_change_request_reopen_reason(client, db_session, seeded, value):
    office = seeded["offices"]["cardio_cranston"]
    office.is_closed = True
    db_session.commit()
    return (
        "post", "/change-requests",
        {"change_type": "reopen_office", "office_id": office.id, "payload": {"reason": value}},
        auth_headers(STAFF),
    )


def _case_change_request_approve_remap_notes(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    request_id = _clean_change_request(client, office_id, auth_headers(STAFF))
    return (
        "post", f"/change-requests/{request_id}/approve",
        {"remap": {"notes": value}}, auth_headers(STEWARD),
    )


def _case_change_request_changes_summary(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    return (
        "post", "/change-requests",
        {"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0100"},
         "changes_summary": value},
        auth_headers(STAFF),
    )


def _case_change_request_reject(client, db_session, seeded, value):
    office_id = _office_id(seeded)
    request_id = _clean_change_request(client, office_id, auth_headers(STAFF))
    return "post", f"/change-requests/{request_id}/reject", {"reason": value}, auth_headers(STEWARD)


def _case_ticket_create_subject(client, db_session, seeded, value):
    return "post", "/tickets", {"category": "data_problem", "subject": value, "body": CLEAN}, auth_headers(STAFF)


def _case_ticket_create_body(client, db_session, seeded, value):
    return "post", "/tickets", {"category": "data_problem", "subject": "Clean subject", "body": value}, auth_headers(STAFF)


def _case_addition_request_text(client, db_session, seeded, value):
    # POST /requests/addition, a steward asking for a list addition.
    return "post", "/requests/addition", {"kind": "town", "text": value}, auth_headers(STEWARD)


def _case_ticket_message(client, db_session, seeded, value):
    ticket_id = _clean_ticket(client, auth_headers(STAFF))
    return "post", f"/tickets/{ticket_id}/messages", {"body": value}, auth_headers(STAFF)


# The teams and ticket-workflow routes: a CASES entry for every free-text write
# route, added in the change that adds the route. The seeded clinic
# has no teams, so each builder sets up the queue its caller needs: a Master
# works every queue; `_worker_team` gives the seeded Advanced account a queue
# that can work tickets (which also puts the clinic on teams).
OWNER = "owner@example.org"


def _worker_team(db_session, seeded):
    from app import ticket_flow
    from app.models import Team, TeamMember

    ticket_flow.ensure_clinic_structure(db_session, seeded["org"].id)
    team = Team(org_id=seeded["org"].id, kind="team", name="Synthetic Queue", description="", ceiling="steward")
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(org_id=seeded["org"].id, team_id=team.id, user_id=seeded["users"]["steward"].id,
                              team_kind="team"))
    db_session.commit()
    return team


def _case_ticket_note(client, db_session, seeded, value):
    ticket_id = _clean_ticket(client, auth_headers(STAFF))
    return "post", f"/tickets/{ticket_id}/messages", {"body": value, "kind": "note"}, auth_headers(OWNER)


def _case_ticket_move_note(client, db_session, seeded, value):
    team = _worker_team(db_session, seeded)
    ticket_id = _clean_ticket(client, auth_headers(STAFF))
    return "post", f"/tickets/{ticket_id}/move", {"team_id": team.id, "note": value}, auth_headers(OWNER)


def _case_ticket_send_to_triage_note(client, db_session, seeded, value):
    team = _worker_team(db_session, seeded)
    resp = client.post("/tickets", json={"category": "data_problem", "subject": "Clean subject", "body": CLEAN,
                                         "team_id": team.id}, headers=auth_headers(STAFF))
    assert resp.status_code == 201, resp.text
    return ("post", f"/tickets/{resp.json()['id']}/send-to-triage",
            {"reason": "needs_master_decision", "note": value}, auth_headers(STEWARD))


def _case_ticket_resolve_reply(client, db_session, seeded, value):
    ticket_id = _clean_ticket(client, auth_headers(STAFF))
    return "post", f"/tickets/{ticket_id}/resolve", {"reply": value}, auth_headers(OWNER)


def _case_team_create_name(client, db_session, seeded, value):
    return "post", "/teams", {"name": value[:60], "ceiling": "staff"}, auth_headers(OWNER)


def _case_team_create_description(client, db_session, seeded, value):
    return "post", "/teams", {"name": "Clean team", "description": value, "ceiling": "staff"}, auth_headers(OWNER)


def _case_team_update_name(client, db_session, seeded, value):
    team = _worker_team(db_session, seeded)
    return "patch", f"/teams/{team.id}", {"name": value[:60]}, auth_headers(OWNER)


def _case_team_update_description(client, db_session, seeded, value):
    team = _worker_team(db_session, seeded)
    return "patch", f"/teams/{team.id}", {"description": value}, auth_headers(OWNER)


CASES = {
    "note_create": _case_note_create,
    "note_update": _case_note_update,
    "office_create_notes": _case_office_create_notes,
    "office_create_custom": _case_office_create_custom,
    "office_update_notes": _case_office_update_notes,
    "office_update_custom": _case_office_update_custom,
    "change_request_update_notes": _case_change_request_update_notes,
    "change_request_bulk_update_notes": _case_change_request_bulk_update_notes,
    "change_request_add_office_notes": _case_change_request_add_office_notes,
    "change_request_add_offices_notes": _case_change_request_add_offices_notes,
    "change_request_close_reason": _case_change_request_close_reason,
    "change_request_close_notes": _case_change_request_close_notes,
    "change_request_reopen_reason": _case_change_request_reopen_reason,
    "change_request_changes_summary": _case_change_request_changes_summary,
    "change_request_reject": _case_change_request_reject,
    "change_request_approve_remap_notes": _case_change_request_approve_remap_notes,
    "ticket_create_subject": _case_ticket_create_subject,
    "ticket_create_body": _case_ticket_create_body,
    "ticket_message": _case_ticket_message,
    "addition_request_text": _case_addition_request_text,
    "ticket_note": _case_ticket_note,
    "ticket_move_note": _case_ticket_move_note,
    "ticket_send_to_triage_note": _case_ticket_send_to_triage_note,
    "ticket_resolve_reply": _case_ticket_resolve_reply,
    "team_create_name": _case_team_create_name,
    "team_create_description": _case_team_create_description,
    "team_update_name": _case_team_update_name,
    "team_update_description": _case_team_update_description,
}


def _do(client, method, url, json_body, headers):
    return getattr(client, method)(url, json=json_body, headers=headers)


def _table_counts(db_session) -> dict[str, int]:
    """One row count per table, by name -- Core `count()`, never the ORM, so
    this never itself triggers an autoflush of a dirty in-memory attribute a
    refused write left behind (see the `rollback()` below)."""
    return {
        table.name: db_session.execute(select(func.count()).select_from(table)).scalar()
        for table in Base.metadata.sorted_tables
    }


# --- every case, every rule: refuses -----------------------------------------

@pytest.mark.parametrize("case_name", sorted(CASES))
@pytest.mark.parametrize("rule", sorted(SYNTHETIC))
def test_write_path_refuses_synthetic_match(client, db_session, seeded, caplog, case_name, rule):
    method, url, json_body, headers = CASES[case_name](client, db_session, seeded, SYNTHETIC[rule])
    # After any setup the case builder itself did (a clean ticket to reply
    # to, a clean pending request to reject or approve) -- that work is real,
    # committed writes this test is not judging.
    before = _table_counts(db_session)

    with caplog.at_level(logging.DEBUG):
        resp = _do(client, method, url, json_body, headers)

    assert resp.status_code == 422, (case_name, rule, resp.status_code, resp.text)
    detail = resp.json()["detail"]
    assert detail[0]["type"] == "phi_refused", (case_name, rule, detail)
    assert detail[0]["rules"] == [rule], (case_name, rule, detail)
    # A plain message naming the kind of match, never the text.
    assert SYNTHETIC[rule] not in resp.text
    assert "SYNTHETIC" not in resp.text
    assert "Zzsynthetic" not in resp.text
    # A refused write is refused before any SQL for it is emitted (the door
    # check runs first; the flush guard's own before_flush is the same
    # promise for the paths only it sees) -- so nothing is inserted
    # anywhere, including an audit row or a notification. A route that set
    # an in-memory attribute on an already-loaded object before the refusal
    # fired (none of these do, but the ORM-level backstop tests cover a case
    # that does) would leave the session dirty without changing the
    # database; rollback() before counting is what the existing approve-
    # remap ORM test already established this suite needs here.
    db_session.rollback()
    after = _table_counts(db_session)
    assert after == before, {t: (before[t], after[t]) for t in before if before[t] != after[t]}
    # And the match never reaches a log line either -- caplog is captured at
    # DEBUG for the whole hierarchy, the same level the existing Starlette-
    # logging test in test_phi_logging.py uses.
    assert SYNTHETIC[rule] not in caplog.text
    assert "SYNTHETIC" not in caplog.text


# --- every case: ordinary text, including a phone number and a normal date,
# still saves ------------------------------------------------------------------

@pytest.mark.parametrize("case_name", sorted(CASES))
def test_write_path_accepts_clean_text(client, db_session, seeded, case_name):
    method, url, json_body, headers = CASES[case_name](client, db_session, seeded, CLEAN)
    resp = _do(client, method, url, json_body, headers)

    assert resp.status_code in (200, 201), (case_name, resp.status_code, resp.text)


# --- a payload value wrapped in a list or a dict is refused, the same as a
# plain string, and nothing is stored. -------------------------------------

def test_change_request_payload_notes_as_a_list_refuses(client, db_session, seeded):
    """A list carrying the synthetic SSN. Refused by the route's shape check
    (the explicit non-string guard on notes/reason fires before the content
    walk even runs, so this is a 400, not a phi_refused 422) -- either way,
    never stored, and the text never reaches the response."""
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id,
              "payload": {"notes": [SYNTHETIC["ssn"]]}, "changes_summary": "Synthetic"},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "notes must be text"
    assert SYNTHETIC["ssn"] not in resp.text
    assert db_session.query(ChangeRequest).count() == 0


def test_close_office_payload_notes_as_a_dict_refuses(client, db_session, seeded):
    """A dict carrying the synthetic SSN under an arbitrary key: refused by
    the same shape check as the list case above."""
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={"change_type": "close_office", "office_id": office_id,
              "payload": {"reason": "Synthetic clean reason", "notes": {"x": SYNTHETIC["ssn"]}}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "notes must be text"
    assert SYNTHETIC["ssn"] not in resp.text
    assert db_session.query(ChangeRequest).count() == 0


@pytest.mark.parametrize("shape", ["list", "dict"])
def test_change_request_payload_notes_wrong_shape_but_clean_refuses_by_type(client, db_session, seeded, shape):
    """Independent of content: `notes`/`reason` must be plain text or
    absent. A list or dict there -- even one carrying no match at all --
    used to reach `setattr(office, "notes", ...)` on approval and crash on
    the type, not the content; refused here by shape, before any content
    check runs."""
    office_id = _office_id(seeded)
    value = ["clean", "words"] if shape == "list" else {"x": "clean words"}
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id,
              "payload": {"notes": value}, "changes_summary": "Synthetic"},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "notes must be text"
    assert db_session.query(ChangeRequest).count() == 0


def test_change_request_approve_remap_notes_as_a_list_refuses(client, db_session, seeded):
    """The same shape, on the correction path. `RemapApproveIn.remap`
    accepts any JSON value per key, so pydantic does not answer its own
    generic 422 naming no field; the route itself refuses a non-string
    `notes`/`reason` (or any STATIC_FIELDS key) with the same 400, naming
    only the key, that submit gives it."""
    office_id = _office_id(seeded)
    request_id = _clean_change_request(client, office_id, auth_headers(STAFF))
    resp = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"notes": [SYNTHETIC["ssn"]]}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "notes must be text"
    assert SYNTHETIC["ssn"] not in resp.text


def _nest(depth: int, leaf="clean text") -> dict:
    value = leaf
    for _ in range(depth):
        value = {"x": value}
    return value


def test_a_30_deep_change_request_payload_refuses_as_too_deep_not_a_500(client, db_session, seeded):
    """The nested walk is bounded (phi_guard.MAX_WALK_DEPTH=20): a
    pathologically deep payload is refused with a plain 400 naming only the
    top-level field, never a recursion error or a 500. Nested under a key
    other than notes/reason so the type check on those keys does not
    intercept it first and the depth cap is what actually fires."""
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"Ashcombe Health": _nest(30)}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "payload is nested too deeply"
    assert db_session.query(ChangeRequest).count() == 0


# --- a Unicode separator the browser refuses is also refused at the door:
# a personal note and a ticket body whose match is glued by a no-break space.
# The detector-level parity corpus covers the two separators themselves;
# these pin them at route level. ----------------------------------------------

_A1_NBSP_SSN = "SYNTHETIC SSN 000 00 0000"           # U+00A0 NBSP
_A2_NARROW_NBSP_MEMBER_ID = "SYNTHETIC member ID TEST0000"  # U+202F


def test_an_nbsp_glued_ssn_in_a_personal_note_is_refused(client, db_session, seeded):
    office_id = _office_id(seeded)
    resp = client.post(f"/notes/{office_id}", json={"text": _A1_NBSP_SSN}, headers=auth_headers(STAFF))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["rules"] == ["ssn"]
    assert _A1_NBSP_SSN not in resp.text
    assert db_session.query(PersonalNote).count() == 0


def test_a_narrow_nbsp_glued_member_id_in_a_ticket_is_refused(client, db_session, seeded):
    resp = client.post(
        "/tickets",
        json={"category": "data_problem", "subject": "Synthetic subject", "body": _A2_NARROW_NBSP_MEMBER_ID},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["rules"] == ["member-id"]
    assert _A2_NARROW_NBSP_MEMBER_ID not in resp.text
    assert db_session.query(SupportTicket).count() == 0


# --- a phi_refused 422's `loc` never carries a path built from a client's own
# dict keys -- only the fixed top-level field this check started from. -------

def test_phi_refused_loc_masks_a_client_supplied_dict_key(client, db_session, seeded):
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={
            "change_type": "update", "office_id": office_id,
            # Neither key here is "notes"/"reason" -- this match is only
            # reachable through the dict-key scan, not through a judged
            # value, so it also proves that scan still runs on every
            # payload key, though only notes/reason values are judged.
            "payload": {"Synthetic DOB": {"01/01/1900": SYNTHETIC["ssn"]}},
        },
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"][0]
    assert detail["loc"] == ["body", "payload.*"]
    assert "Synthetic DOB" not in resp.text
    assert "01/01/1900" not in resp.text


def test_phi_refused_str_never_carries_the_client_built_path():
    exc = phi_guard.PhiRefused(
        "payload.Synthetic DOB.01/01/1900", ["ssn"], ["Looks like a Social Security number"],
    )
    assert str(exc) == "payload: ssn"
    assert "Synthetic DOB" not in str(exc)


# --- a lone surrogate in any free-text field answers 400 at the door, never a
# driver error. A JSON `\ud800` escape with no matching low surrogate parses
# into a Python `str` that cannot be encoded as UTF-8 -- SQLite's driver
# tolerates it, but Postgres' psycopg2 does not, and would crash deep in the
# driver, after `phi.detect` (which copes fine) had already let it through.
# The check lives in `phi_guard.check_text` itself, so it covers every
# free-text field across the whole app -- proved at the unit level (any
# string) and at the route level through the change-request routes.

LONE_SURROGATE = "Synthetic note \ud800 text"


def test_check_text_refuses_a_lone_surrogate():
    with pytest.raises(phi_guard.InvalidText) as exc_info:
        phi_guard.check_text("notes", LONE_SURROGATE)
    assert exc_info.value.field == "notes"


def test_check_value_refuses_a_lone_surrogate_nested():
    with pytest.raises(phi_guard.InvalidText):
        phi_guard.check_value("payload", {"reason": ["ok", LONE_SURROGATE]})


def test_ordinary_astral_text_is_not_flagged_as_a_lone_surrogate():
    """A well-formed surrogate *pair* combines into one astral code point
    when Python parses it -- this must never trip the same check."""
    phi_guard.check_text("notes", "Emoji note \U0001F600 text")  # no raise


def _json_bytes_with_lone_surrogate(*parts: str) -> bytes:
    """`"".join(parts)`, encoded to ASCII bytes -- for building a raw JSON
    request body that carries a literal `\\ud800`-shaped six-character
    escape (backslash, u, d, 8, 0, 0), the way an attacker's actual HTTP
    body would. `chr(92)` is that backslash, built at runtime rather than
    written as a `\\ud800`-shaped escape directly in one of this file's own
    string literals: a single backslash there is a *Python* source-level
    unicode escape, decoded into a real surrogate *character* at import
    time (exactly what `LONE_SURROGATE` above is, deliberately, for the
    unit-level tests) -- and `httpx`'s request encoders (both `content=str`
    and `json=`, the latter called with `ensure_ascii=False`) then try to
    re-encode that real character as UTF-8 to put it on the wire, which
    fails client-side with `UnicodeEncodeError` before any request is even
    sent. Sending pre-encoded ASCII bytes sidesteps that: the body reaches
    the server exactly as typed, and it is the server's own `json.loads`
    that turns the literal escape into the identical lone surrogate."""
    return "".join(parts).encode("ascii")


def test_change_request_payload_notes_with_a_lone_surrogate_is_a_400_not_a_500(client, seeded):
    """`ChangeRequestCreate.payload` is `dict[str, Any]` -- pydantic never
    separately constrains a nested value the way `OfficeUpdate.notes` does
    (see the pinning test below), so the lone surrogate reaches
    `phi_guard.check_value`'s walk exactly as a client's raw body would
    carry it."""
    office_id = _office_id(seeded)
    body = _json_bytes_with_lone_surrogate(
        '{"change_type": "update", "office_id": ', str(office_id),
        ', "payload": {"notes": "Synthetic ', chr(92), 'ud800 text"}}',
    )
    resp = client.post(
        "/change-requests", content=body,
        headers={**auth_headers(STAFF), "Content-Type": "application/json"},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "payload contains text that cannot be saved"


def test_office_custom_value_with_a_lone_surrogate_pinning_pydantics_own_422(client, seeded):
    """Pinning the schema, the same shape as the `notes` case just below.
    Every `custom` value carries the same per-value ceiling `notes` has
    (`Annotated[str, Field(max_length=MAX_CUSTOM_VALUE)]`), so a lone
    surrogate is refused the same way: pydantic-core's constrained-string
    validator raises its own 422 ("string_unicode") before the route, and so
    `phi_guard.check_value`, ever runs. This test exists so a future change
    to that schema that swaps in an unconstrained `str` does not silently
    reopen a path to the driver-level crash without a test noticing the
    shape changed."""
    office_id = _office_id(seeded)
    body = _json_bytes_with_lone_surrogate(
        '{"custom": {"Some Column": "Synthetic ', chr(92), 'ud800 text"}}',
    )
    resp = client.patch(
        f"/offices/{office_id}", content=body,
        headers={**auth_headers(STEWARD), "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "string_unicode"


def test_office_notes_with_a_lone_surrogate_pinning_pydantics_own_422(client, seeded):
    """Pinning the schema: `OfficeUpdate.notes` carries its own
    `Field(max_length=MAX_OFFICE_NOTES)`, and pydantic-core's constrained-
    string validator refuses a lone surrogate with its own 422
    ("string_unicode") before the route -- and so `phi_guard.check_text` --
    ever runs. Not a 500, and not the `InvalidText` 400 either; this test
    exists so a future change to that schema that swaps in an unconstrained
    `str` does not silently reopen a path to the driver-level crash without
    a test noticing the shape changed."""
    office_id = _office_id(seeded)
    body = _json_bytes_with_lone_surrogate('{"notes": "Synthetic ', chr(92), 'ud800 text"}')
    resp = client.patch(
        f"/offices/{office_id}", content=body,
        headers={**auth_headers(STEWARD), "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "string_unicode"


# Encoding checks apply to both proposed values and approval corrections.

def test_change_request_payload_website_with_a_lone_surrogate_is_a_400_not_a_500(client, seeded):
    """Website values must be valid Unicode before identifier checks."""
    office_id = _office_id(seeded)
    body = _json_bytes_with_lone_surrogate(
        '{"change_type": "update", "office_id": ', str(office_id),
        ', "payload": {"website": "https://example.org/', chr(92), 'ud800"}}',
    )
    resp = client.post(
        "/change-requests", content=body,
        headers={**auth_headers(STAFF), "Content-Type": "application/json"},
    )
    assert resp.status_code // 100 == 4, resp.text
    assert resp.status_code != 500

    listing = client.get("/change-requests", headers=auth_headers(STEWARD))
    assert listing.status_code == 200
    mine = client.get("/change-requests/mine", headers=auth_headers(STAFF))
    assert mine.status_code == 200


def test_remap_specialty_with_a_lone_surrogate_is_a_400_not_a_500(client, seeded):
    """Specialty corrections must be valid Unicode before identifier checks."""
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"specialty": "Cardiology"}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 201, resp.text
    request_id = resp.json()["id"]

    body = _json_bytes_with_lone_surrogate(
        '{"remap": {"specialty": "Synthetic ', chr(92), 'ud800 text"}}',
    )
    resp = client.post(
        f"/change-requests/{request_id}/approve", content=body,
        headers={**auth_headers(STEWARD), "Content-Type": "application/json"},
    )
    assert resp.status_code // 100 == 4, resp.text
    assert resp.status_code != 500

    listing = client.get("/change-requests", headers=auth_headers(STEWARD))
    assert listing.status_code == 200
    mine = client.get("/change-requests/mine", headers=auth_headers(STAFF))
    assert mine.status_code == 200


# --- the door walks every payload key (so a deeply-nested payload is still
# bounded, and a match hidden under an arbitrary key is still refused -- see
# the loc-masking tests just above), and reads a business field with that
# field's own rules: a website with the web-address rules, so a page anchor
# that only looks like a member-ID label still saves. --------------------------

def test_change_request_website_value_is_not_judged_as_free_text(client, db_session, seeded):
    office_id = _office_id(seeded)
    resp = client.post(
        "/change-requests",
        json={
            "change_type": "update", "office_id": office_id,
            "payload": {"website": "https://example.org/insurance#accepted-plans"},
        },
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 201, resp.text


# --- the length ceiling: `phi.detect` does not scan anything past
# `phi.MAX_INPUT_CODEPOINTS`. `phi_guard.check_text`/`check_value` check the
# ceiling *before* calling `phi.detect`, so a padded value the detector was
# never actually asked about refuses instead of silently reaching storage. --

_OVER_CEILING_SSN = ("x" * 20_000) + " 000-00-0000"


def test_check_text_refuses_over_ceiling_text_as_too_long():
    from app import phi
    assert len(_OVER_CEILING_SSN) > phi.MAX_INPUT_CODEPOINTS
    with pytest.raises(phi_guard.TextTooLong) as caught:
        phi_guard.check_text("notes", _OVER_CEILING_SSN)
    assert caught.value.field == "notes"
    detail = str(caught.value).lower()
    assert "too long" in detail
    assert "000-00-0000" not in detail
    assert "ssn" not in detail


def test_check_text_under_ceiling_still_scans_for_a_match():
    """Pinning the boundary: a synthetic SSN well under the ceiling is still
    a `PhiRefused`, never a `TextTooLong`."""
    with pytest.raises(phi_guard.PhiRefused):
        phi_guard.check_text("notes", SYNTHETIC["ssn"])


def test_check_value_refuses_over_ceiling_text_even_when_excluded_from_judgment():
    """The too-long check runs on every leaf `check_value` walks, judged or
    not -- the same discipline the lone-surrogate check keeps: a field
    `judge` excludes from being read as
    free text (`website`, here) has no schema-level ceiling of its own
    inside a change-request payload -- only the whole-payload
    `MAX_PAYLOAD_CHARS` bound -- so this must still refuse rather than
    reach `check_text` only when `judge` happens to say yes."""
    text = "x" * 20_001
    with pytest.raises(phi_guard.TextTooLong):
        phi_guard.check_value(
            "payload", {"website": text}, judge=lambda path: path != "payload.website",
        )


def test_change_request_payload_notes_over_ceiling_refuses_nothing_stored(client, db_session, seeded):
    """A synthetic SSN padded past the ceiling on `POST /change-requests`
    is refused as too long and nothing is stored -- never read as clean
    because the detector did not scan it."""
    office_id = _office_id(seeded)
    ssn = "000-00-0000"
    padded = ("x" * 20_000) + " " + ssn
    before = db_session.query(ChangeRequest).count()
    resp = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id, "payload": {"notes": padded}},
        headers=auth_headers(STAFF),
    )
    assert resp.status_code == 400, resp.text
    assert ssn not in resp.text
    assert resp.json() == {"detail": "payload is too long"}
    db_session.expire_all()
    assert db_session.query(ChangeRequest).count() == before


def test_office_custom_value_over_ceiling_refuses_nothing_stored(client, db_session, seeded):
    """The same shape on `PATCH /offices/{id}`'s custom-column path.
    `OfficeUpdate.custom`'s own schema ceiling (`MAX_CUSTOM_VALUE`) refuses
    this first, with pydantic's 422 -- this
    is the route-level proof, from the caller's side, that a padded value
    is refused and nothing is stored, whichever layer catches it."""
    office_id = _office_id(seeded)
    column = CustomColumn(org_id=seeded["org"].id, name="Synthetic Procedures")
    db_session.add(column)
    db_session.commit()
    ssn = "000-00-0000"
    padded = ("x" * 20_000) + " " + ssn
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": {"Synthetic Procedures": padded}},
        headers=auth_headers(STEWARD),
    )
    assert resp.status_code // 100 == 4, resp.text
    assert ssn not in resp.text
    db_session.expire_all()
    stored = db_session.query(OfficeCustomValue).filter(
        OfficeCustomValue.office_id == office_id, OfficeCustomValue.column_id == column.id,
    ).first()
    assert stored is None or ssn not in (stored.value or "")


# --- a direct PATCH refuses a value over the field's own schema ceiling with
# pydantic's 422; approve-with-remap applies the same ceilings, so it never
# writes an over-length string straight onto the office or closure. ---------

def test_remap_notes_refuses_over_the_office_notes_max(client, db_session, seeded):
    from app.schemas import MAX_OFFICE_NOTES
    office_id = _office_id(seeded)
    long_notes = "n" * (MAX_OFFICE_NOTES + 1)

    direct = client.patch(
        f"/offices/{office_id}", json={"notes": long_notes}, headers=auth_headers(STEWARD),
    )
    assert direct.status_code == 422, direct.text
    assert long_notes not in direct.text

    request_id = _clean_change_request(client, office_id, auth_headers(STAFF))
    remap = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"notes": long_notes}},
        headers=auth_headers(STEWARD),
    )
    assert remap.status_code == 400, remap.text
    assert long_notes not in remap.text
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == office_id).first()
    assert office.notes != long_notes


def test_remap_closure_reason_refuses_over_the_closure_reason_max(client, db_session, seeded):
    from app.schemas import MAX_CLOSURE_REASON
    office_id = _office_id(seeded)
    long_reason = "r" * (MAX_CLOSURE_REASON + 1)

    submitted = client.post(
        "/change-requests",
        json={"change_type": "close_office", "office_id": office_id,
              "payload": {"reason": "Synthetic clean reason"}},
        headers=auth_headers(STAFF),
    )
    assert submitted.status_code == 201, submitted.text
    remap = client.post(
        f"/change-requests/{submitted.json()['id']}/approve",
        json={"remap": {"reason": long_reason}},
        headers=auth_headers(STEWARD),
    )
    assert remap.status_code == 400, remap.text
    assert long_reason not in remap.text
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == office_id).first()
    assert office.is_closed is False


def test_remap_address_line_refuses_over_its_new_max(client, db_session, seeded):
    """`address_line` is not a field on `OfficeUpdate` -- only a
    `change_requests.STATIC_FIELDS` name -- so this pins the remap-only ceiling
    (`MAX_ADDRESS_LINE`) rather than comparing against a direct-PATCH 422
    the way the notes case above does."""
    from app.schemas import MAX_ADDRESS_LINE
    office_id = _office_id(seeded)
    long_address = "a" * (MAX_ADDRESS_LINE + 1)

    request_id = _clean_change_request(client, office_id, auth_headers(STAFF))
    remap = client.post(
        f"/change-requests/{request_id}/approve",
        json={"remap": {"address_line": long_address}},
        headers=auth_headers(STEWARD),
    )
    assert remap.status_code == 400, remap.text
    assert long_address not in remap.text
    db_session.expire_all()
    office = db_session.query(Office).filter(Office.id == office_id).first()
    assert office.address_line != long_address


# --- every write route is accounted for ---------------------------------------

# (method, path) -> at least one field this route's body can carry that is a
# guarded free-text field, per CASES above (a route can appear more than once
# in CASES; this is the *set* of routes those cases exercise).
FREE_TEXT_WRITES: frozenset[tuple[str, str]] = frozenset({
    ("post", "/notes/{office_id}"),
    ("patch", "/notes/item/{note_id}"),
    ("post", "/offices"),
    ("patch", "/offices/{office_id}"),
    ("post", "/change-requests"),
    ("post", "/change-requests/{request_id}/approve"),
    ("post", "/change-requests/{request_id}/reject"),
    ("post", "/tickets"),
    ("post", "/tickets/{ticket_id}/messages"),
    ("post", "/requests/addition"),  # the text is the ticket's first message
    # A move and a send-up carry an optional internal note; resolving
    # carries its required reply.
    ("post", "/tickets/{ticket_id}/move"),
    ("post", "/tickets/{ticket_id}/send-to-triage"),
    ("post", "/tickets/{ticket_id}/resolve"),
    # A team's name and description.
    ("post", "/teams"),
    ("patch", "/teams/{team_id}"),
    # A spreadsheet's rows and insurance column names: every cell and name goes through phi_guard and the
    # list's patient-information screen, a refusal naming the row only (tests/test_list_load.py, each column).
    ("post", "/list-import/preview"),
    ("post", "/list-import/apply"),
})

# (method, path) -> why this write route carries no prose field of the kind
# CASES exercises. A typed name it carries (a display name, a saved filter, a
# catalog name) is read under the name rules and listed field by field in
# tests/test_phi_coverage_sweep.py, which walks every request model; this
# test only checks that the live route table still matches this shape.
NO_FREE_TEXT_WRITES: dict[tuple[str, str], str] = {
    ("patch", "/catalog/insurance-plans/{plan_id}"): "a plan name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("put", "/map/switch"): "one yes or no: the map and its address lookups on or off",
    ("put", "/offices/{office_id}/place"): "a point (two numbers) or use_suggestion, a yes or no",
    ("post", "/offices/{office_id}/place/undo"): "no body; puts the office's place back as it was",
    ("post", "/offices/{office_id}/place/keep"): "no body; keeps a place whose address changed",
    ("patch", "/me"): "display name and preferences, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/me/password-changed"): "no body; the caller's own session cut-off only",
    # Sign out ends the caller's own session on the server.
    ("post", "/me/sign-out"): "no body; ends the caller's own session row only",
    # The caller signs their own account out on every device.
    ("post", "/me/sign-out-everywhere"): "no body; the caller's own cut-off and session rows only",
    ("patch", "/saved-filters/{saved_filter_id}"): "a filter name and JSON, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("patch", "/specialties/rename"): "a vocabulary name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("patch", "/subspecialties/rename"): "a vocabulary name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("patch", "/users/{user_id}"): "username, display name, role and flags; names read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/catalog/custom-columns"): "a column name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/catalog/insurance-plans"): "a plan name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    # The clinic's own areas.
    ("post", "/catalog/areas"): "an area name, read under the name rules (tests/test_phi_coverage_sweep.py), and typed town ids",
    ("patch", "/catalog/areas/{area_id}"): "an area name, read under the name rules (tests/test_phi_coverage_sweep.py), and typed town ids",
    ("post", "/logs/export"): "no body; query filters only (an event-type code held to "
                              "logs.EVENT_TYPE_PATTERN, a person id, a day count); a POST, "
                              "writing only its own audit row",
    ("post", "/list-export"): "no body and no parameters; a POST, writing only its own audit row",
    ("post", "/notifications/{notification_id}/dismiss"): "a flag, no body",
    ("post", "/offices/{office_id}/verify"): "a timestamp/verifier id, no body",
    ("post", "/saved-filters"): "a filter name and JSON, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/sign-in-address"): "an identifier, never stored",
    ("post", "/auth/forgot-password"): "an identifier and a captcha token, never stored or echoed",
    ("post", "/auth/oidc/link"): "a setup link's code, hashed for lookup, never stored or echoed",
    ("post", "/snapshots/{snapshot_id}/restore"): "stored text, covered by its own test",
    ("post", "/specialties"): "a vocabulary name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/specialties/merge"): "a vocabulary merge; the target name read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/subspecialties"): "a vocabulary name, read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/subspecialties/merge"): "a vocabulary merge; the target name read under the name rules (tests/test_phi_coverage_sweep.py)",
    # Keys only, each checked against the shared standard list (unknown -> 400).
    ("post", "/vocabulary/library/add"): "standard-list keys only, no free text",
    # Checked against app/ticket_schemas.py and the routes' signatures: no
    # free-text str field on any of these.
    ("post", "/tickets/{ticket_id}/take"): "no body at all",
    ("post", "/tickets/{ticket_id}/release"): "no body at all",
    ("post", "/tickets/{ticket_id}/withdraw"): "no body at all",
    # Checked against app/routers/change_requests.py.
    ("post", "/change-requests/{request_id}/withdraw"): "no body at all; the path id only",
    ("post", "/tickets/{ticket_id}/seen"): "no body at all",
    ("post", "/tickets/{ticket_id}/assign"): "AssignIn.user_id, an id (max 64) looked up in the clinic",
    ("post", "/tickets/{ticket_id}/category"): "CategoryIn.category, a TicketCategory enum",
    ("post", "/notifications/dismiss-many"): "DismissManyIn.ids, a list of ints (at most 100)",
    # Checked against app/team_schemas.py: ids, codes and a bool only.
    ("post", "/teams/{team_id}/archive"): "TeamArchiveIn.destination_team_id, an id (max 64)",
    ("put", "/teams/{team_id}/members/{user_id}"): "MembershipIn.is_lead, a bool",
    ("put", "/ticket-routes"): "{category: team_id}: routed-category codes and ids, each checked",
    ("post", "/users"): "username, display name and role; names read under the name rules (tests/test_phi_coverage_sweep.py)",
    ("post", "/users/{user_id}/mfa/reset"): "an action, no body",
    ("post", "/users/{user_id}/reset-password"): "an action, no body",
    ("post", "/users/{user_id}/sign-out-everywhere"): "an action, no body",
}


def test_every_write_route_is_classified():
    """Every POST/PUT/PATCH route the app serves is accounted for -- either
    it carries a listed free-text field (FREE_TEXT_WRITES, exercised by
    CASES above) or it is explicitly named as carrying none
    (NO_FREE_TEXT_WRITES, with a reason). A route in neither set fails this
    test, so a future write path cannot go unguarded by omission; a route in
    both, or a stale entry naming a route that no longer exists, also fails."""
    import route_audit

    from app.main import app

    routes = route_audit._endpoint_routes(app.routes)
    live = {
        (method.lower(), route.path)
        for route in routes
        for method in route.methods
        if method in ("POST", "PUT", "PATCH")
    }
    classified = FREE_TEXT_WRITES | set(NO_FREE_TEXT_WRITES)
    overlap = FREE_TEXT_WRITES & set(NO_FREE_TEXT_WRITES)
    assert overlap == set(), f"routes classified as both: {overlap}"
    assert live - classified == set(), f"unclassified write routes: {live - classified}"

    missing = classified - live
    assert missing == set(), f"classified routes that no longer exist: {missing}"
