"""A ZAP false positive on the catalog create routes: rule 6 (Path Traversal).

A ZAP stress run raised rule 6 (Path Traversal, High, Low confidence, no
evidence) on the three catalog create routes:

- POST /catalog/custom-columns, parameter `name`, attack `custom-columns`;
- POST /catalog/insurance-plans, parameter `name`, attack `insurance-plans`;
- POST /catalog/locations, parameter `town`, attack `locations`.

The attack is the URL's own last path segment. ZAP's rule first sends
`thishouldnotexistandhopefullyitwillnot`; it goes on only when that answer is
not a 2xx (or says "error"), and then raises the alert when the URL's last
segment answers a 2xx. On a create route with a duplicate check, the first
value was a 409 once an earlier pass stored it, and the segment was a new name:
201. No file is involved. A duplicate now answers with the stored row (a 201
with `X-Add-Result: existing`, rule 10104,
tests/test_ticket_filters_and_add_result.py), so the "does not exist" value
gets a 2xx on every pass and the rule stops at its first probe. These tests
pin that reading: ZAP's sequence answers created, existing, created (all 201);
each value is stored and returned as its literal text; nothing in the answer
is file content; no file is opened for the request; and the path shapes the
API refuses (a `..`, a backslash, a leading slash) are refused before anything
is stored.
"""
import sys

import pytest

from app.models import CustomColumn, InsurancePlan, LocationMapping

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")

# ZAP's PathTraversalScanRule "does not exist" value (ascanrules release 78).
ZAP_NOT_A_FILE = "thishouldnotexistandhopefullyitwillnot"

# (route, body field, model, model column, the URL's last segment) for each alert.
ROUTES = [
    # POST /catalog/insurance-plans no longer stores a typed name (a name off the
    # list answers 409, the same body every time); its ZAP sequences are pinned in
    # tests/test_insurance_options.py (test_zap_*).
    ("/catalog/custom-columns", "name", CustomColumn, CustomColumn.name, "custom-columns"),
    # POST /catalog/locations is gone (the town list is GET /catalog/places).
]

# What a file read would put in an answer: the strings rule 6 itself looks
# for (/etc/passwd, system.ini, a directory listing, web.xml) and boot.ini.
FILE_CONTENT_MARKERS = ("root:", ":0:0", "[drivers]", "[boot loader]", "[fonts]", "</web-app>", "WEB-INF",
                        "Program Files", "/bin/bash", "/bin/sh")

# Path-shaped values the API stores as plain text: no `..`, no backslash, no
# leading slash, so the identifier rules (app/schemas.py) let them through.
STORED_LITERALLY = ["etc/passwd", "file:///etc/passwd", "c:/Windows/system.ini", "Windows/system.ini",
                    "WEB-INF/web.xml"]

# Path-shaped values the identifier rules refuse with 422.
REFUSED = ["../../../../etc/passwd", "..\\..\\windows\\win.ini", "/etc/passwd", "/custom-columns",
           "\\custom-columns", "c:\\Windows\\system.ini", "..%2f..%2fetc%2fpasswd/.."]


def _body(field, value):
    # /catalog/locations also needs a region; ZAP's import sent "John Doe".
    return {field: value, "region": "John Doe"} if field == "town" else {field: value}


def _rows(db, model, column, org_id, value):
    return db.query(model).filter(model.org_id == org_id, column == value).all()


def _no_file_content(resp, sent=""):
    """Markers of file content in the answer, once the echoed value itself is
    taken out (a stored name of `WEB-INF/web.xml` is echoed, not read)."""
    text = resp.text.replace(sent, "") if sent else resp.text
    return [m for m in FILE_CONTENT_MARKERS if m in text]


class _OpenWatch:
    """Records every file the interpreter opens while it is on, through the
    `open` audit event (builtins.open, io.open, os.open, Path.open alike).
    An audit hook cannot be removed, so it is installed once and switched."""

    def __init__(self):
        self.on = False
        self.paths = []
        sys.addaudithook(self._hook)

    def _hook(self, event, args):
        if self.on and event == "open":
            self.paths.append(str(args[0]))


_WATCH = _OpenWatch()


@pytest.mark.parametrize("route,field,model,column,segment", ROUTES)
def test_zaps_sequence_answers_created_then_existing_then_created(client, seeded, db_session, route, field, model,
                                                                   column, segment):
    """Pass 1 stores ZAP's "not a file" value (201, so the rule stops); pass 2
    now gets that same row (201 `existing`, a 2xx, so the rule stops again; it
    went on when this was a 409). The URL's last segment is a new name: 201, a
    stored label."""
    org_id = seeded["org"].id
    first = client.post(route, json=_body(field, ZAP_NOT_A_FILE), headers=STEWARD)
    assert first.status_code == 201
    again = client.post(route, json=_body(field, ZAP_NOT_A_FILE), headers=STEWARD)
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    assert again.json() == first.json()
    assert "error" not in again.text.lower()

    resp = client.post(route, json=_body(field, segment), headers=STEWARD)
    assert resp.status_code == 201
    expected = {field: segment, "region": "John Doe"} if field == "town" else {field: segment}
    got = resp.json()
    assert {k: got[k] for k in expected} == expected
    assert _no_file_content(resp) == []

    db_session.expire_all()
    rows = _rows(db_session, model, column, org_id, segment)
    assert len(rows) == 1 and getattr(rows[0], column.key) == segment


@pytest.mark.parametrize("route,field,model,column,segment", ROUTES)
def test_the_third_pass_gets_existing_and_the_slash_forms_422(client, seeded, route, field, model, column, segment):
    """The run's third pass raised nothing: the segment then already exists (now
    201 `existing` with its stored row), and the rule's "/" and "\\" forms are refused
    by the identifier rules."""
    first = client.post(route, json=_body(field, segment), headers=STEWARD)
    assert first.status_code == 201
    again = client.post(route, json=_body(field, segment), headers=STEWARD)
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    assert again.json() == first.json()
    assert client.post(route, json=_body(field, "/" + segment), headers=STEWARD).status_code == 422
    assert client.post(route, json=_body(field, "\\" + segment), headers=STEWARD).status_code == 422


@pytest.mark.parametrize("value", STORED_LITERALLY)
@pytest.mark.parametrize("route,field,model,column,segment", ROUTES)
def test_a_path_shaped_name_is_stored_and_returned_as_its_literal_text(client, seeded, db_session, route, field,
                                                                         model, column, segment, value):
    org_id = seeded["org"].id
    # FastAPI reads each endpoint's own source file once per process, for its
    # error messages (`fastapi.routing._extract_endpoint_context`, cached by
    # function): app/routers/catalog.py, not a file the request names. Under
    # `-n 4` this test can be a worker's first request to the route, so that
    # one read landed inside the watch. A refused value (422, nothing stored)
    # warms it first; the watched request must then open nothing at all.
    assert client.post(route, json=_body(field, "/" + segment), headers=STEWARD).status_code == 422
    _WATCH.paths.clear()
    _WATCH.on = True
    try:
        resp = client.post(route, json=_body(field, value), headers=STEWARD)
    finally:
        _WATCH.on = False
    assert resp.status_code == 201
    assert resp.json()[field] == value
    assert _no_file_content(resp, value) == []
    # No file was opened for the request: not the named one, not any other.
    assert _WATCH.paths == [], _WATCH.paths

    db_session.expire_all()
    rows = _rows(db_session, model, column, org_id, value)
    assert len(rows) == 1 and getattr(rows[0], column.key) == value


@pytest.mark.parametrize("value", REFUSED)
@pytest.mark.parametrize("route,field,model,column,segment", ROUTES)
def test_a_traversal_shaped_name_is_refused_and_nothing_is_stored(client, seeded, db_session, route, field, model,
                                                                   column, segment, value):
    org_id = seeded["org"].id
    before = db_session.query(model).filter(model.org_id == org_id).count()
    resp = client.post(route, json=_body(field, value), headers=STEWARD)
    assert resp.status_code == 422
    # FastAPI's 422 lists the refused input; take it out, as for a stored name.
    assert _no_file_content(resp, value.replace("\\", "\\\\")) == []

    db_session.expire_all()
    assert db_session.query(model).filter(model.org_id == org_id).count() == before


def test_the_open_watch_sees_a_real_open(tmp_path):
    """The no-file check above proves something only if the watch sees opens."""
    target = tmp_path / "probe.txt"
    _WATCH.paths.clear()
    _WATCH.on = True
    try:
        target.write_text("x", encoding="utf-8")
    finally:
        _WATCH.on = False
    assert any("probe.txt" in p for p in _WATCH.paths)
