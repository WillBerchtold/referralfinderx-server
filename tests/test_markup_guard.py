"""Text shaped like web-page code is refused at the door of every route that
writes a field a later answer echoes (the class OWASP ZAP rule 40014, "Cross
Site Scripting Weakness (Persistent in JSON Response)", checks for). One shared
check, `app/markup_guard.py`, two rules:

- name rule (names, web addresses, phones, towns, codes): no < or >, no
  control characters;
- text rule (free text): no tag-shaped text -- "BP < 120" still saves.

A refusal is a 422 `markup_refused` that never echoes the text and writes no
row. Stored values are never rewritten, and a legacy value resent unchanged
still saves. Every value here is synthetic.
"""
import pytest

from app import markup_guard
from app.models import ChangeRequest, CustomColumn, Office, OfficeClosure, OfficeCustomValue, UsageEvent, User

from .conftest import auth_headers

# The PHI door's own route table and fixtures, reused so both door checks
# walk the same write routes.
from .test_phi_guard_routes import CASES as PHI_CASES
from .test_phi_guard_routes import (
    OWNER,
    STAFF,
    STEWARD,
    _clean_change_request,
    _do,
    _office_id,
    _table_counts,
    _worker_team,
)

# ZAP's own PersistentXssScanRule payload, byte for byte.
ZAP = "<script>alert(1);</script>"


# --- the two rules ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["<", ">", "a<b", "x>y", ZAP, "tab\there", "line\nbreak", "nul\x00", "c1\x85"])
def test_the_name_rule_refuses(value):
    assert markup_guard.name_refused(value)


@pytest.mark.parametrize("value", ["O'Brien", "OB/GYN", "Smith & Jones", "Dr. Ana Ruiz-Pérez", "(262) 555-0199",
                                   "https://example.org/a?b=1#c", "Waukesha County", ""])
def test_the_name_rule_passes(value):
    assert not markup_guard.name_refused(value)


@pytest.mark.parametrize("value", [ZAP, "<script>", "</p>", "<!--", "<?xml", "<b onMouseOver=alert(1);>test</b>",
                                   "<img src=x onerror=alert(1);>", "text then <a href=x>", "x<y"])
def test_the_text_rule_refuses(value):
    assert markup_guard.text_refused(value)


@pytest.mark.parametrize("value", ["BP < 120", "<5 years", "a <= b", "x <3", "<<", "->", "< 1 week", "<2 weeks",
                                   "1 > 0", "plain words", ""])
def test_the_text_rule_passes(value):
    assert not markup_guard.text_refused(value)


# --- ZAP's payload on every source route ------------------------------------------
#
# The PHI suite's text routes (each builder fills one free-text field), minus
# plus every name field ZAP saw echoed.

_PHI_REUSED = sorted(PHI_CASES)


def _case_office_create_name(field):
    def _case(client, db_session, seeded, value):
        body = {"provider_name": "Synthetic Clinic", field: value}
        return "post", "/offices", body, auth_headers(STEWARD)
    return _case


def _case_office_update(field):
    def _case(client, db_session, seeded, value):
        return "patch", f"/offices/{_office_id(seeded)}", {field: value}, auth_headers(STEWARD)
    return _case


def _case_office_update_specialties(client, db_session, seeded, value):
    return "patch", f"/offices/{_office_id(seeded)}", {"specialties": ["Cardiology", value]}, auth_headers(STEWARD)


def _case_change_request_update(field):
    def _case(client, db_session, seeded, value):
        return ("post", "/change-requests",
                {"change_type": "update", "office_id": _office_id(seeded), "payload": {field: value}},
                auth_headers(STAFF))
    return _case


def _case_change_request_add_offices_town(client, db_session, seeded, value):
    return ("post", "/change-requests",
            {"change_type": "add_offices",
             "payload": {"provider_name": "Synthetic Multi Office", "locations": [{"location": value}]}},
            auth_headers(STAFF))


def _case_change_request_plan_name(client, db_session, seeded, value):
    return ("post", "/change-requests",
            {"change_type": "update", "office_id": _office_id(seeded), "payload": {value: "accepted"}},
            auth_headers(STAFF))


def _case_change_request_specialties(client, db_session, seeded, value):
    return ("post", "/change-requests",
            {"change_type": "update", "office_id": _office_id(seeded),
             "payload": {"specialty": "Cardiology", "specialties": ["Cardiology", value]}},
            auth_headers(STAFF))


def _case_approve_remap(field):
    def _case(client, db_session, seeded, value):
        request_id = _clean_change_request(client, _office_id(seeded), auth_headers(STAFF))
        return "post", f"/change-requests/{request_id}/approve", {"remap": {field: value}}, auth_headers(STEWARD)
    return _case


def _case_me_display_name(client, db_session, seeded, value):
    return "patch", "/me", {"display_name": value}, auth_headers(STAFF)


def _case_user_update_display_name(client, db_session, seeded, value):
    return "patch", f"/users/{seeded['users']['staff'].id}", {"display_name": value}, auth_headers(OWNER)


def _case_user_create_display_name(client, db_session, seeded, value):
    return ("post", "/users", {"username": "synthetic_new", "display_name": value, "role": "staff"},
            auth_headers(OWNER))


def _case_office_custom_on_create(client, db_session, seeded, value):
    return PHI_CASES["office_create_custom"](client, db_session, seeded, value)


CASES = {
    **{name: PHI_CASES[name] for name in _PHI_REUSED},
    **{f"office_create_{f}": _case_office_create_name(f)
       for f in ("website", "phone", "fax", "location", "subspecialty", "booking_delay", "notes")},
    "office_create_provider_name": lambda c, d, s, v: ("post", "/offices", {"provider_name": v}, auth_headers(STEWARD)),
    **{f"office_update_{f}": _case_office_update(f)
       for f in ("website", "provider_name", "booking_delay", "specialty", "region", "phone")},
    "office_update_specialties": _case_office_update_specialties,
    **{f"change_request_update_{f}": _case_change_request_update(f)
       for f in ("website", "provider_name", "booking_delay", "location", "address_line")},
    "change_request_add_offices_town": _case_change_request_add_offices_town,
    "change_request_plan_name": _case_change_request_plan_name,
    "change_request_specialties": _case_change_request_specialties,
    **{f"approve_remap_{f}": _case_approve_remap(f) for f in ("phone", "website")},
    "me_display_name": _case_me_display_name,
    "user_update_display_name": _case_user_update_display_name,
    "user_create_display_name": _case_user_create_display_name,
}


@pytest.mark.parametrize("case_name", sorted(CASES))
def test_zaps_payload_is_refused_on_every_source_route(client, db_session, seeded, case_name):
    method, url, json_body, headers = CASES[case_name](client, db_session, seeded, ZAP)
    before = _table_counts(db_session)
    resp = _do(client, method, url, json_body, headers)
    assert resp.status_code == 422, (case_name, resp.status_code, resp.text)
    detail = resp.json()["detail"]
    assert detail[0]["type"] == "markup_refused", (case_name, detail)
    assert detail[0]["msg"] in (markup_guard.NAME_MESSAGE, markup_guard.TEXT_MESSAGE)
    assert "input" not in detail[0]
    assert ZAP not in resp.text and "<script" not in resp.text and "alert(1)" not in resp.text
    db_session.rollback()
    after = _table_counts(db_session)
    assert after == before, {t: (before[t], after[t]) for t in before if before[t] != after[t]}


# Ordinary text that looks a little like markup still saves, on the same routes.
_TEXT_OK = "BP < 120, <5 years, a <= b, x <3 -> call back"
_NAME_OK = "O'Brien & Smith OB/GYN"
_NAME_FIELDS = ("website", "phone", "fax", "location", "subspecialty", "provider_name", "specialty", "region",
                "address_line", "town", "plan_name", "specialties", "display_name", "team_create_name",
                "team_update_name")


@pytest.mark.parametrize("case_name", sorted(set(CASES) - {"user_create_display_name"}))
def test_ordinary_text_still_saves(client, db_session, seeded, case_name):
    """`user_create_display_name` is left out only because creating an account
    needs Supabase provisioning; its name rule is the same function."""
    is_name = any(case_name.endswith(f) for f in _NAME_FIELDS)
    value = _NAME_OK if is_name else _TEXT_OK
    if case_name == "change_request_plan_name":
        value = "Ashcombe Health"  # a plan the org has; the key must name a real plan at approval
    if case_name.endswith(("_specialty", "_specialties")):
        # A specialty is a standard name; this one keeps the slash.
        value = "OB/GYN"
    if case_name.endswith("_subspecialty"):
        # A subspecialty token is a standard name; this one keeps the ampersand.
        value = "Child & Family Psychiatry"
    if case_name.endswith("website"):
        value = "https://example.org/o-brien?x=1&y=2"
    if case_name.endswith(("phone", "fax")):
        value = "(262) 555-0199 ext. 2"
    method, url, json_body, headers = CASES[case_name](client, db_session, seeded, value)
    resp = _do(client, method, url, json_body, headers)
    assert resp.status_code in (200, 201), (case_name, resp.status_code, resp.text)


# --- legacy values: never rewritten, resent unchanged still saves ------------------

LEGACY = "Legacy <b>bold</b> value"
LEGACY_NAME = "Legacy <Name>"


def test_a_legacy_office_value_resent_unchanged_saves(client, db_session, seeded):
    office = db_session.get(Office, _office_id(seeded))
    office.website = "https://legacy.example/<x>"
    office.notes = LEGACY
    office.booking_delay = "<b>2 weeks</b>"
    db_session.commit()
    body = {"website": office.website, "notes": LEGACY, "booking_delay": "<b>2 weeks</b>", "phone": "262-555-0101"}
    resp = client.patch(f"/offices/{office.id}", json=body, headers=auth_headers(STEWARD))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    office = db_session.get(Office, office.id)
    assert office.website == "https://legacy.example/<x>" and office.notes == LEGACY
    assert office.phone  # the other field changed
    # Changing the legacy note to new page code is refused; the stored value stays.
    resp = client.patch(f"/offices/{office.id}", json={"notes": LEGACY + " <i>more</i>"}, headers=auth_headers(STEWARD))
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused"
    db_session.rollback()
    db_session.expire_all()
    assert db_session.get(Office, office.id).notes == LEGACY


def test_a_legacy_custom_value_resent_unchanged_saves(client, db_session, seeded):
    org_id = seeded["org"].id
    col = CustomColumn(org_id=org_id, name="Procedures")
    db_session.add(col)
    db_session.flush()
    office_id = _office_id(seeded)
    db_session.add(OfficeCustomValue(office_id=office_id, column_id=col.id, value=LEGACY))
    db_session.commit()
    resp = client.patch(f"/offices/{office_id}", json={"custom": {"Procedures": LEGACY}, "fax": "262-555-0102"},
                        headers=auth_headers(STEWARD))
    assert resp.status_code == 200, resp.text
    resp = client.patch(f"/offices/{office_id}", json={"custom": {"Procedures": "<u>new</u>"}},
                        headers=auth_headers(STEWARD))
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused"


def test_a_legacy_display_name_resent_unchanged_saves(client, db_session, seeded):
    staff = seeded["users"]["staff"]
    staff.display_name = LEGACY_NAME
    db_session.commit()
    resp = client.patch(f"/users/{staff.id}", json={"display_name": LEGACY_NAME, "analytics_excluded": True},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
    resp = client.patch("/me", json={"display_name": LEGACY_NAME, "tutorial_dismissed": True},
                        headers=auth_headers(STAFF))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(User, staff.id).display_name == LEGACY_NAME
    # A new name with < or > is refused on both routes.
    for method, url in (("patch", f"/users/{staff.id}"), ("patch", "/me")):
        headers = auth_headers(OWNER if url.startswith("/users") else STAFF)
        resp = getattr(client, method)(url, json={"display_name": "New <Name>"}, headers=headers)
        assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused", url


def test_a_legacy_team_name_resent_unchanged_saves(client, db_session, seeded):
    team = _worker_team(db_session, seeded)
    team.name = LEGACY_NAME
    team.description = LEGACY
    db_session.commit()
    resp = client.patch(f"/teams/{team.id}", json={"name": LEGACY_NAME, "description": LEGACY},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text


# --- the log filter: a code --------------------------------------------------------


def _exported(db_session) -> int:
    db_session.expire_all()
    return db_session.query(UsageEvent).filter(UsageEvent.event_type == "logs.exported").count()


def test_a_page_code_log_filter_is_refused_and_writes_no_audit_row(client, db_session, seeded):
    before = _exported(db_session)
    owner = auth_headers(OWNER)
    for resp in (client.get("/logs", params={"event_type": ZAP}, headers=owner),
                 client.post("/logs/export", params={"event_type": ZAP}, headers=owner)):
        assert resp.status_code == 422, resp.text
        assert ZAP not in resp.text and "alert(1)" not in resp.text
    assert _exported(db_session) == before
    # So GET /logs never shows a filter it did not accept.
    rows = client.get("/logs", params={"event_type": "logs.exported"}, headers=owner).json()["rows"]
    assert all("script" not in str(r["details"]) for r in rows)


def test_every_real_event_type_still_filters(client, db_session, seeded):
    from app.audit import ADMIN_EVENT_TYPES

    owner = auth_headers(OWNER)
    kinds = sorted(ADMIN_EVENT_TYPES | {"search"})
    assert len(kinds) > 40
    for kind in kinds:
        assert client.get("/logs", params={"event_type": kind}, headers=owner).status_code == 200, kind
    for kind in ("search", "logs.exported", "change_request.approved", "docs.opened"):
        assert client.post("/logs/export", params={"event_type": kind}, headers=owner).status_code == 200, kind


# --- the approval backstop -----------------------------------------------------------


def _pending(db_session, seeded, change_type, payload, office_id=None):
    cr = ChangeRequest(org_id=seeded["org"].id, submitted_by=seeded["users"]["staff"].id, change_type=change_type,
                       office_id=office_id if office_id is not None else _office_id(seeded), payload=payload,
                       changes_summary="", status="Pending")
    db_session.add(cr)
    db_session.commit()
    return cr.id


def test_a_pending_request_holding_page_code_stays_pending_until_a_remap_fixes_it(client, db_session, seeded):
    office_id = _office_id(seeded)
    original = db_session.get(Office, office_id).website
    request_id = _pending(db_session, seeded, "update", {"website": ZAP})
    resp = client.post(f"/change-requests/{request_id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "markup_refused" and ZAP not in resp.text
    db_session.rollback()
    db_session.expire_all()
    assert db_session.get(ChangeRequest, request_id).status == "Pending"
    assert db_session.get(Office, office_id).website == original
    resp = client.post(f"/change-requests/{request_id}/approve", json={"remap": {"website": "https://fixed.example"}},
                       headers=auth_headers(STEWARD))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(ChangeRequest, request_id).status == "Approved"
    assert db_session.get(Office, office_id).website == "https://fixed.example"


def test_a_pending_request_resending_the_offices_own_legacy_value_approves(client, db_session, seeded):
    office = db_session.get(Office, _office_id(seeded))
    office.provider_name = LEGACY_NAME
    db_session.commit()
    request_id = _pending(db_session, seeded, "update", {"provider_name": LEGACY_NAME, "phone": "262-555-0103"})
    resp = client.post(f"/change-requests/{request_id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("payload", [{"provider_name": ZAP}, {"provider_name": "Synthetic", "notes": ZAP}])
def test_a_pending_add_holding_page_code_creates_no_office(client, db_session, seeded, payload):
    count = db_session.query(Office).count()
    request_id = _pending(db_session, seeded, "add_office", payload, office_id=None)
    resp = client.post(f"/change-requests/{request_id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused", resp.text
    db_session.rollback()
    db_session.expire_all()
    assert db_session.query(Office).count() == count
    assert db_session.get(ChangeRequest, request_id).status == "Pending"


def test_a_pending_closure_holding_page_code_leaves_the_office_open(client, db_session, seeded):
    office_id = _office_id(seeded)
    request_id = _pending(db_session, seeded, "close_office", {"reason": ZAP})
    resp = client.post(f"/change-requests/{request_id}/approve", json={}, headers=auth_headers(STEWARD))
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused", resp.text
    db_session.rollback()
    db_session.expire_all()
    assert not db_session.get(Office, office_id).is_closed
    assert db_session.query(OfficeClosure).filter_by(office_id=office_id).count() == 0
    resp = client.post(f"/change-requests/{request_id}/approve", json={"remap": {"reason": "Moved away"}},
                       headers=auth_headers(STEWARD))
    assert resp.status_code == 200, resp.text


def test_a_refusal_names_a_fixed_key_never_a_typed_one(client, db_session, seeded):
    """An insurance-plan name is a key the client typed: a refusal of it is
    reported as `payload`, never as the key."""
    method, url, body, headers = _case_change_request_plan_name(client, db_session, seeded, ZAP)
    resp = _do(client, method, url, body, headers)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "payload"]
    method, url, body, headers = _case_change_request_update("website")(client, db_session, seeded, ZAP)
    resp = _do(client, method, url, body, headers)
    assert resp.json()["detail"][0]["loc"] == ["body", "payload.website"]


# --- fixed validator sentences ---------------------------------------------------


def test_every_fixed_validator_sentence_reaches_the_client():
    """A `raise ValueError("<fixed sentence>")` in a request schema reaches
    the client verbatim only when app/main.py's allow-list names it; one left
    off would turn, say, "Give the team a name" into "That value is not
    valid." Every literal one is listed, and stays so."""
    import ast
    from pathlib import Path

    from app.main import _GENERIC_VALUE_ERROR_MSG, _rebuild_value_error_msg

    root = Path(__file__).resolve().parent.parent / "app"
    files = ["schemas.py", "team_schemas.py", "ticket_schemas.py"]
    sentences = set()
    for name in files:
        for node in ast.walk(ast.parse((root / name).read_text())):
            if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                    and getattr(node.exc.func, "id", None) == "ValueError" and node.exc.args
                    and isinstance(node.exc.args[0], ast.Constant) and isinstance(node.exc.args[0].value, str)):
                sentences.add(node.exc.args[0].value)
    assert len(sentences) >= 15   # 16 such sentences today
    for sentence in sorted(sentences):
        assert _rebuild_value_error_msg(f"Value error, {sentence}") == sentence != _GENERIC_VALUE_ERROR_MSG, sentence


def test_a_blank_team_name_says_so(client, db_session, seeded):
    resp = client.post("/teams", json={"name": "   ", "ceiling": "staff"}, headers=auth_headers(OWNER))
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "Give the team a name"


# --- subspecialty per tag, saved filters, ui_prefs ------------------------------------


def test_a_legacy_subspecialty_tag_does_not_block_a_new_tag(client, db_session, seeded, monkeypatch):
    """`subspecialty` is a comma list in one cell. A legacy tag holding < or >
    is never rewritten and never blocks an edit that adds another tag; a new
    tag is still checked."""
    # This pins the save path's own mechanics for a token off the list (what an office already holding it, or an
    # older request, still meets); the guard that refuses a new one is pinned in
    # tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    office = db_session.get(Office, _office_id(seeded))
    office.subspecialty = "Legacy <b>, Pediatrics"
    db_session.commit()
    headers = auth_headers(STEWARD)
    resp = client.patch(f"/offices/{office.id}", json={"subspecialty": "Legacy <b>, Pediatrics, Sports"},
                        headers=headers)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert "Legacy <b>" in db_session.get(Office, office.id).subspecialty
    before = _table_counts(db_session)
    # A new tag that breaks the rule is refused, beside the legacy one or alone.
    for value in ("Legacy <b>, Pediatrics, <i>New", f"Legacy <b>, {ZAP}", "Fine, <u>x"):
        resp = client.patch(f"/offices/{office.id}", json={"subspecialty": value}, headers=headers)
        assert resp.status_code == 422, (value, resp.text)
        assert resp.json()["detail"][0]["type"] == "markup_refused" and "input" not in resp.json()["detail"][0]
        assert "<i>" not in resp.text and "alert(1)" not in resp.text
    db_session.rollback()
    # The refused edits wrote nothing; the old cell resent unchanged still saves.
    assert _table_counts(db_session) == before
    resp = client.patch(f"/offices/{office.id}", json={"subspecialty": db_session.get(Office, office.id).subspecialty},
                        headers=headers)
    assert resp.status_code == 200, resp.text


def test_the_tag_check_unit():
    class _O:
        subspecialty = "A<x>, B"

    markup_guard.check_office_fields({"subspecialty": "A<x>,B,C"}, current=[_O()])      # plain spaces ignored
    for value in ("A<x>, B, C>", "A<x>,\tB", "B, <z"):
        with pytest.raises(markup_guard.MarkupRefused):
            markup_guard.check_office_fields({"subspecialty": value}, current=[_O()])
    with pytest.raises(markup_guard.MarkupRefused):                                   # a new office: every tag
        markup_guard.check_office_fields({"subspecialty": "A<x>, B"})
    markup_guard.check_office_fields({"subspecialty": "Cardio, Rhythm"})


def test_saved_filter_strings_are_checked_when_they_change(client, db_session, seeded):
    headers = auth_headers(STAFF)
    ok = {"search_text": "BP < 120", "specialty": ["Cardiology"]}
    resp = client.post("/saved-filters", json={"name": "Mine", "filters": ok}, headers=headers)
    assert resp.status_code == 201, resp.text
    saved_id = resp.json()["id"]
    # Page code in a value, in a nested list, or as a key: refused, nothing echoed, nothing stored.
    for bad in ({"search_text": ZAP}, {"specialty": ["Cardiology", "<img src=x onerror=alert(1);>"]},
                {ZAP: "x"}, {"deep": {"a": [{"b": "</p>"}]}}):
        for resp in (client.post("/saved-filters", json={"name": "Other", "filters": bad}, headers=headers),
                     client.post("/saved-filters", json={"name": "mine", "filters": bad}, headers=headers),
                     client.patch(f"/saved-filters/{saved_id}", json={"filters": bad}, headers=headers)):
            assert resp.status_code == 422, (bad, resp.text)
            detail = resp.json()["detail"][0]
            assert detail["type"] == "markup_refused" and detail["loc"] == ["body", "filters"]
            assert "input" not in detail and "alert(1)" not in resp.text and "<script" not in resp.text
    listed = client.get("/saved-filters", headers=headers).json()
    assert [f["name"] for f in listed] == ["Mine"] and listed[0]["filters"] == ok
    # Ordinary text with a < still saves, on create and on edit.
    assert client.patch(f"/saved-filters/{saved_id}", json={"filters": {"search_text": "<5 years, a <= b"}},
                        headers=headers).status_code == 200
    assert client.post("/saved-filters", json={"name": "Second", "filters": {"x": "x <3"}},
                       headers=headers).status_code == 201


def test_a_legacy_saved_filter_resent_unchanged_saves(client, db_session, seeded):
    from app.models import SavedFilter

    staff = seeded["users"]["staff"]
    legacy = {"search_text": "Legacy <b>bold</b>", "specialty": ["Cardiology"]}
    row = SavedFilter(user_id=staff.id, name="Old", filters=legacy)
    db_session.add(row)
    db_session.commit()
    headers = auth_headers(STAFF)
    # Unchanged, with a new ordinary entry beside it, on edit and on save-over-the-same-name.
    more = {**legacy, "region": "Waukesha"}
    assert client.patch(f"/saved-filters/{row.id}", json={"filters": legacy}, headers=headers).status_code == 200
    assert client.patch(f"/saved-filters/{row.id}", json={"filters": more}, headers=headers).status_code == 200
    assert client.post("/saved-filters", json={"name": "old", "filters": more}, headers=headers).status_code == 201
    # A new page-code string beside the legacy one is refused.
    resp = client.patch(f"/saved-filters/{row.id}", json={"filters": {**more, "note": "<i>x</i>"}}, headers=headers)
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused"
    db_session.expire_all()
    assert db_session.get(SavedFilter, row.id).filters == more


def test_ui_prefs_strings_are_checked_when_they_change(client, db_session, seeded):
    headers = auth_headers(STAFF)
    ok = {"search_columns": ["phone", "website", "last_verified"], "note": "BP < 120"}
    resp = client.patch("/me", json={"ui_prefs": ok}, headers=headers)
    assert resp.status_code == 200, resp.text
    for bad in ({"search_columns": ["phone", ZAP]}, {ZAP: ["phone"]}, {"a": {"b": "<!-- x -->"}}):
        resp = client.patch("/me", json={"ui_prefs": bad, "display_name": "Fine Name"}, headers=headers)
        assert resp.status_code == 422, (bad, resp.text)
        detail = resp.json()["detail"][0]
        assert detail["type"] == "markup_refused" and detail["loc"] == ["body", "ui_prefs"] and "input" not in detail
        assert "alert(1)" not in resp.text and "<script" not in resp.text
    db_session.rollback()
    db_session.expire_all()
    staff = seeded["users"]["staff"]
    assert db_session.get(User, staff.id).ui_prefs == ok and db_session.get(User, staff.id).display_name != "Fine Name"
    assert client.get("/me", headers=headers).json()["ui_prefs"] == ok
    # Clearing still works.
    assert client.patch("/me", json={"ui_prefs": None}, headers=headers).status_code == 200


def test_legacy_ui_prefs_resent_unchanged_save(client, db_session, seeded):
    staff = seeded["users"]["staff"]
    legacy = {"search_columns": ["phone"], "label": "Legacy <b>x</b>"}
    staff.ui_prefs = legacy
    db_session.commit()
    headers = auth_headers(STAFF)
    assert client.patch("/me", json={"ui_prefs": legacy}, headers=headers).status_code == 200
    more = {**legacy, "search_columns": ["phone", "fax"]}
    assert client.patch("/me", json={"ui_prefs": more}, headers=headers).status_code == 200
    resp = client.patch("/me", json={"ui_prefs": {**more, "other": "<u>new</u>"}}, headers=headers)
    assert resp.status_code == 422 and resp.json()["detail"][0]["type"] == "markup_refused"
    db_session.rollback()
    db_session.expire_all()
    assert db_session.get(User, staff.id).ui_prefs == more


def test_json_text_unit():
    markup_guard.check_json_text("x", {"a": ["b", {"c": "BP < 120"}]})
    markup_guard.check_json_text("x", {"a": "<b>old"}, {"a": "<b>old", "z": 1})
    with pytest.raises(markup_guard.MarkupRefused):
        markup_guard.check_json_text("x", {"a": "<b>old", "k": "</p>"}, {"a": "<b>old"})
    with pytest.raises(markup_guard.MarkupRefused):
        markup_guard.check_json_text("x", {"<img": 1})
    markup_guard.check_json_text("x", {"n": 5, "t": True, "u": None})
