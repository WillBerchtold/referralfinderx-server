"""A stored `javascript:` website could reach an `href` in the app. Every API write path that stores a value a
page may render as a link must keep it an http or https address (app/link_scheme.py, one rule).

Each path is driven through its real route with the repo's own fixtures. A refusal is the route's usual answer for a
bad value: 422 for clinic and steward posts; "" where the path already blanks a bad cell (a clinic list). Good values
(https, http, a bare host where the path takes one, "") still work. Fictional data only.
"""
from __future__ import annotations

import re
import typing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm.attributes import flag_modified

from app.models import ChangeRequest, Office

from .conftest import auth_headers

TYPED_PHONE = "262-555-0177"
STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")

BAD = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    " javascript:alert(1)",
    "\tjavascript:alert(1)",
    "\njavascript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html,hello",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
]
GOOD = ["https://example.org/x", "http://example.org"]


def _ids(values):
    return [repr(v) for v in values]


# --- the shared rule ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", BAD, ids=_ids(BAD))
def test_the_rule_refuses_every_non_web_scheme(value):
    from app import link_scheme

    assert link_scheme.refused(value)


@pytest.mark.parametrize("value", GOOD + ["", "example.org", "example.org/a:b", "example.org:8080/x",
                                         "localhost:3000", "HTTPS://EXAMPLE.ORG", "//example.org/x"])
def test_the_rule_takes_web_addresses_bare_hosts_and_blank(value):
    from app import link_scheme

    assert not link_scheme.refused(value)


# --- office direct edit and create (PATCH /offices/{id}, POST /offices) ----------------------------------

@pytest.mark.parametrize("bad", BAD, ids=_ids(BAD))
def test_office_edit_refuses_a_non_web_website(client, db_session, seeded, bad):
    office = seeded["offices"]["cardio_pdvc"]
    resp = client.patch(f"/offices/{office.id}", json={"website": bad}, headers=STEWARD)
    assert resp.status_code == 422, resp.text
    assert "website" in resp.text and "alert" not in resp.text
    db_session.expire_all()
    assert (db_session.get(Office, office.id).website or "") == ""


@pytest.mark.parametrize("good,stored", [(g, g) for g in GOOD] + [("example.org", "https://example.org"), ("", "")])
def test_office_edit_takes_web_addresses(client, db_session, seeded, good, stored):
    office = seeded["offices"]["cardio_pdvc"]
    resp = client.patch(f"/offices/{office.id}", json={"website": good}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert (db_session.get(Office, office.id).website or "") == stored


@pytest.mark.parametrize("bad", BAD, ids=_ids(BAD))
def test_office_create_refuses_a_non_web_website(client, db_session, seeded, bad):
    body = {"provider_name": "Scheme Example Clinic", "specialty": "Cardiology", "location": "Waukesha",
            "website": bad}
    resp = client.post("/offices", json=body, headers=STEWARD)
    assert resp.status_code == 422, resp.text
    db_session.expire_all()
    assert db_session.query(Office).filter_by(provider_name="Scheme Example Clinic").count() == 0


@pytest.mark.parametrize("good", GOOD + [""])
def test_office_create_takes_web_addresses(client, seeded, good):
    body = {"provider_name": "Scheme Example Clinic", "specialty": "Cardiology", "location": "Waukesha",
            "website": good}
    resp = client.post("/offices", json=body, headers=STEWARD)
    assert resp.status_code == 201, resp.text


# --- change requests: update, add_office, add_offices sites, group_website, bulk_update -------------------

def _submit(client, change_type, payload, office_ids=None, office_id=None):
    body = {"change_type": change_type, "payload": payload}
    if office_id is not None:
        body["office_id"] = office_id
    if office_ids is not None:
        body["office_ids"] = office_ids
    return client.post("/change-requests", json=body, headers=STAFF)


def _bodies(seeded, site):
    o1, o2 = seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id
    return {
        "update": ("update", {"website": site}, None, o1),
        "add_office": ("add_office", {"provider_name": "Scheme New Clinic", "location": "Waukesha",
                                      "website": site}, None, None),
        "add_offices_site": ("add_offices", {"provider_name": "Scheme New Clinic", "locations": [
            {"location": "Waukesha", "region": "Waukesha County", "website": site}]}, None, None),
        "group_website": ("update", {"phone": TYPED_PHONE, "group_website": site}, None, o1),
        "bulk_update": ("bulk_update", {"website": site}, [o1, o2], None),
    }


CR_KINDS = ["update", "add_office", "add_offices_site", "group_website", "bulk_update"]


@pytest.mark.parametrize("kind", CR_KINDS)
@pytest.mark.parametrize("bad", BAD, ids=_ids(BAD))
def test_a_change_request_with_a_non_web_website_is_422_and_nothing_filed(client, db_session, seeded, kind, bad):
    change_type, payload, ids, oid = _bodies(seeded, bad)[kind]
    resp = _submit(client, change_type, payload, ids, oid)
    assert resp.status_code == 422, (kind, resp.text)
    assert "alert" not in resp.text and "passwd" not in resp.text
    db_session.expire_all()
    assert db_session.query(ChangeRequest).count() == 0


@pytest.mark.parametrize("kind", CR_KINDS)
@pytest.mark.parametrize("good", GOOD)
def test_a_change_request_with_a_web_website_is_filed(client, seeded, kind, good):
    change_type, payload, ids, oid = _bodies(seeded, good)[kind]
    resp = _submit(client, change_type, payload, ids, oid)
    assert resp.status_code == 201, (kind, resp.text)


def test_a_bulk_update_that_clears_the_website_is_filed(client, seeded):
    change_type, payload, ids, oid = _bodies(seeded, "")["bulk_update"]
    assert _submit(client, change_type, payload, ids, oid).status_code == 201


# --- approve: a request filed before the rule (a stored payload) never copies a non-web website ---------

def _plant(db_session, request_id, kind, bad):
    cr = db_session.get(ChangeRequest, request_id)
    payload = dict(cr.payload)
    if kind == "add_offices_site":
        payload["locations"] = [dict(payload["locations"][0], website=bad)]
    else:
        payload["website"] = bad
    cr.payload = payload
    flag_modified(cr, "payload")
    db_session.commit()


@pytest.mark.parametrize("kind", ["update", "add_office", "add_offices_site", "bulk_update"])
@pytest.mark.parametrize("bad", ["javascript:alert(1)", " JaVaScRiPt:alert(1)", "data:text/html,hello"],
                         ids=_ids(["javascript:alert(1)", " JaVaScRiPt:alert(1)", "data:text/html,hello"]))
def test_approve_refuses_a_stored_non_web_website_and_writes_nothing(client, db_session, seeded, kind, bad):
    change_type, payload, ids, oid = _bodies(seeded, "https://example.org")[kind]
    filed = _submit(client, change_type, payload, ids, oid)
    assert filed.status_code == 201, filed.text
    rid = filed.json()["id"]
    _plant(db_session, rid, kind, bad)
    offices_before = db_session.query(Office).count()
    resp = client.post(f"/change-requests/{rid}/approve", headers=STEWARD)
    assert resp.status_code == 422, (kind, resp.text)
    assert "alert" not in resp.text
    db_session.expire_all()
    assert db_session.query(Office).count() == offices_before
    assert {o.website or "" for o in db_session.query(Office)} == {""}
    assert db_session.get(ChangeRequest, rid).status == "Pending"


@pytest.mark.parametrize("kind", ["update", "add_office", "add_offices_site", "bulk_update"])
def test_approve_still_saves_a_web_website(client, db_session, seeded, kind):
    change_type, payload, ids, oid = _bodies(seeded, "https://example.org/x")[kind]
    filed = _submit(client, change_type, payload, ids, oid)
    assert filed.status_code == 201, filed.text
    resp = client.post(f"/change-requests/{filed.json()['id']}/approve", headers=STEWARD)
    assert resp.status_code == 200, (kind, resp.text)
    db_session.expire_all()
    assert "https://example.org/x" in {o.website for o in db_session.query(Office)}


# --- the clinic list (read, then added to the clinic's own directory): a bad cell is blanked ----------------

def _list_rows(site):
    return [["Scheme List Example", "Cardiology", "", "Caledonia", "WI", "262-555-0122", "", "", "", "",
             "817 Gatewood Road", "53108", site]]


def _list_added(db_session, seeded, rows):
    """The list read (app/list_import.parse_list), matched and added (app/list_import_add) for the seeded clinic."""
    from app import list_import, list_import_add
    from app.models import Town

    from .test_list_import import WITH_NEW

    org = seeded["org"]
    db_session.add(Town(org_id=org.id, name="Caledonia", state="WI", county="Racine"))
    db_session.commit()
    leads = list_import.leads_from_rows(list_import.parse_list(WITH_NEW, rows).rows)
    report = list_import_add.match(db_session, org, leads)
    list_import_add.add_list_offices(db_session, org, report.excluded_leads, ["WI"],
                                     at=datetime.now(timezone.utc))
    db_session.commit()
    return org.id


@pytest.mark.parametrize("bad", BAD, ids=_ids(BAD))
def test_a_clinic_list_website_that_is_not_web_is_left_blank(db_session, seeded, bad):
    from app import list_import

    from .test_list_import import WITH_NEW

    if any(ch in bad.strip() for ch in "\t\n\r"):
        # A control character inside a cell: the list's own rule already refuses the whole list.
        with pytest.raises(list_import.ListRefused):
            list_import.parse_list(WITH_NEW, _list_rows(bad))
        return
    org_id = _list_added(db_session, seeded, _list_rows(bad))
    db_session.expire_all()
    office = db_session.query(Office).filter_by(org_id=org_id, provider_name="Scheme List Example").one()
    assert (office.website or "") == ""


@pytest.mark.parametrize("good,stored", [(g, g) for g in GOOD] + [("example.org", "https://example.org"), ("", "")])
def test_a_clinic_list_web_website_is_kept(db_session, seeded, good, stored):
    org_id = _list_added(db_session, seeded, _list_rows(good))
    db_session.expire_all()
    office = db_session.query(Office).filter_by(org_id=org_id, provider_name="Scheme List Example").one()
    assert (office.website or "") == stored


# --- the guard: no request field that may hold a link goes unchecked -----------------------------------

# Request fields whose link value is checked by the route itself (the route's own 422), not by a pydantic validator,
# because a value the office already holds, resent unchanged, must still save (app/routers/offices.py
# `_office_website_rule`, the shared `lead_keys.clean_website` -> `link_scheme.check`).
ROUTE_CHECKED = {
    # The routes' bodies are the typed-town subclasses of OfficeCreate and
    # OfficeUpdate (same field, same rule).
    ("app.schemas", "OfficeCreateGeo", "website"): "app/routers/offices.py:_office_website_rule",
    ("app.schemas", "OfficeUpdateGeo", "website"): "app/routers/offices.py:_office_website_rule",
}
# Bot traps: never stored, never shown (the two public forms that had them are gone).
HONEYPOTS: set = set()


def _body_models():
    from route_audit import _endpoint_routes

    from app.main import app

    seen: set = set()

    def walk(ann):
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            if ann in seen:
                return
            seen.add(ann)
            yield ann
            for f in ann.model_fields.values():
                yield from walk(f.annotation)
        for arg in typing.get_args(ann):
            yield from walk(arg)

    for route in _endpoint_routes(app.routes):
        stack = [getattr(route, "dependant", None)]
        while stack:
            dep = stack.pop()
            if dep is None:
                continue
            stack.extend(dep.dependencies)
            for param in dep.body_params:
                yield from walk(param.field_info.annotation)


def _validated(model, name):
    from app import link_scheme

    for dec in model.__pydantic_decorators__.field_validators.values():
        func = getattr(dec.func, "__func__", dec.func)
        if func is link_scheme.pydantic_value and name in dec.info.fields:
            return True
    return False


def test_every_request_field_named_like_a_link_is_checked():
    from app import link_scheme

    found = {(m.__module__, m.__name__, n) for m in _body_models() for n in m.model_fields
             if link_scheme.LINK_NAME.search(n)}
    assert set(ROUTE_CHECKED) | HONEYPOTS <= found, "the walk no longer sees the known link fields"
    missing = []
    for model in _body_models():
        for name in model.model_fields:
            if not link_scheme.LINK_NAME.search(name):
                continue
            key = (model.__module__, model.__name__, name)
            if key in HONEYPOTS or key in ROUTE_CHECKED or _validated(model, name):
                continue
            missing.append(".".join(key))
    assert not missing, ("a request field that may hold a link has no link_scheme check: add "
                         "`field_validator(<name>)(link_scheme.pydantic_value)` or route-check it and list it in "
                         f"ROUTE_CHECKED: {missing}")


_FIELD_LINE = re.compile(r"^\s{4}(\w+)\s*:\s*(?:Optional\[str\]|str(?:\s*\|\s*None)?)\b")
_CLASS_LINE = re.compile(r"^class (\w+)\(")


def test_the_schema_sources_hold_no_unchecked_link_field_in_a_request_model():
    """The same guard read off the source (a grep): a `website`/`*_url`/`*link*` text field in any class of a
    schemas module or a router that is not a response shape must be validated or listed above."""
    from app import link_scheme

    root = Path(__file__).resolve().parent.parent / "app"
    files = sorted(root.glob("*schemas*.py")) + sorted((root / "routers").glob("*.py"))
    listed = {(k[1], k[2]) for k in ROUTE_CHECKED} | {(k[1], k[2]) for k in HONEYPOTS}
    request_models = {(m.__name__, n) for m in _body_models() for n in m.model_fields}
    unchecked = []
    for path in files:
        cls = None
        for no, line in enumerate(path.read_text().splitlines(), 1):
            m = _CLASS_LINE.match(line)
            if m:
                cls = m.group(1)
                continue
            m = _FIELD_LINE.match(line)
            if not (m and cls and link_scheme.LINK_NAME.search(m.group(1))):
                continue
            if (cls, m.group(1)) not in request_models or (cls, m.group(1)) in listed:
                continue
            module = path.relative_to(root.parent).with_suffix("").as_posix().replace("/", ".")
            model = next((x for x in _body_models() if x.__name__ == cls and x.__module__ == module), None)
            if model is None or not _validated(model, m.group(1)):
                unchecked.append(f"{path.name}:{no} {cls}.{m.group(1)}")
    assert not unchecked, unchecked
