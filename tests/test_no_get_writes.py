"""**No GET writes a row.**

OWASP ZAP's User Agent Fuzzer (rule 10104) reads each GET address 12 times and
calls any answer that differs from its base read a finding. A GET that writes
an audit row on every call (a log export, say) makes every read of /logs and
/analytics around it change between two reads, so such a route is a POST. This
test catches a "GET that writes" before a scan does.

Every GET route the application serves (the PA router mounted too, so its two
lookups are in the walk) is called once as a clinic's owner, with the kit's
default parameters: no optional query parameter, a required one filled with a
plain value, each path parameter filled with a real row of the caller's own
clinic where one exists (tests/test_tenant_isolation.py's OBJECT_ROUTES table,
the same fixture rows), else a probe value. The whole database -- every row of
every table -- must be byte-identical before and after each call.

Deliberate exceptions are named below, each with its reason. Nothing else may
join them without the same: a GET that has to record something is a POST.
"""
import hashlib
import re

import pytest
from route_audit import _endpoint_routes
from sqlalchemy import select

from app.db import Base
from app.main import app

from .conftest import auth_headers

# The tenant walk's own fixtures (a full parallel set of
# rows per clinic, directory rows included) and its object-route table, so the
# two walks fill a path with the same real row.
from .test_tenant_isolation import OBJECT_ROUTES, VALUE_ROUTES, tenant_pair  # noqa: F401  (fixture)

OWNER_A = auth_headers("owner@example.org")

# path -> why this GET may write. Each must stay a live GET route (checked).
KNOWN_WRITERS = {
    "/phi-review": (
        "The read itself is the audited act: a Master viewing other people's flagged personal notes writes "
        "`phi_review.viewed` (the documented exception to note privacy, routers/phi_review.py), and only "
        "when the page shows at least one flagged note. Master-only; the walked "
        "clinic holds no flagged note, so the GET pass sees no write."),
}

_PARAM = re.compile(r"\{([a-z_]+)\}")

# A path parameter's name -> the tenant bundle key holding a row of that kind,
# for the GET routes OBJECT_ROUTES does not list.
_PARAM_ROWS = {
    "office_id": "office", "request_id": "pending_request", "ticket_id": "shared_ticket", "team_id": "team",
    "snapshot_id": "snapshot", "user_id": "user_staff", "plan_id": "plan", "column_id": "column",
    "mapping_id": "location", "note_id": "note", "notification_id": "notification", "filter_id": "saved_filter",
    "group_id": "group", "facility_id": "facility", "provider_id": "provider",
    # A route that takes the clinic's organization id runs its body on the planted clinic (and proves it writes
    # nothing).
    "org_id": "org",
}
# Path parameters that are one fixed word or a two-letter state code, not a row.
_PARAM_WORDS = {"node": "backups", "state": "WI"}
# Path parameters that name a clinic and an account by slug and username, not by id.
_PARAM_ATTRS = {"org_slug": ("org", "slug"), "username": ("user_staff", "username")}


def _get_routes():
    rows = {}
    for route in _endpoint_routes(app.routes):
        if "GET" in getattr(route, "methods", ()):
            rows[route.path] = route
    return rows


def _fill_path(path: str, bundle) -> str:
    if ("GET", path) in OBJECT_ROUTES:
        key, _body = OBJECT_ROUTES[("GET", path)]
        params = _PARAM.findall(path)
        return path.replace("{" + params[0] + "}", str(bundle[key].id))
    if ("GET", path) in VALUE_ROUTES:
        return _PARAM.sub(lambda m: bundle["specialty"].name, path)

    def one(match):
        if match.group(1) in _PARAM_WORDS:
            return _PARAM_WORDS[match.group(1)]
        if match.group(1) in _PARAM_ATTRS:
            key, attr = _PARAM_ATTRS[match.group(1)]
            row = bundle.get(key)
            return str(getattr(row, attr)) if row is not None else "1"
        key = _PARAM_ROWS.get(match.group(1))
        row = bundle.get(key) if key else None
        return str(row.id) if row is not None else "1"

    return _PARAM.sub(one, path)


def _required_query(route) -> dict:
    """The kit's defaults: only what the route cannot answer without."""
    params = {}
    dependant = getattr(route, "dependant", None)  # a plain Starlette route has none
    for param in (dependant.query_params if dependant is not None else ()):
        if not param.field_info.is_required():
            continue
        annotation = getattr(param.field_info, "annotation", None)
        params[param.alias] = 1 if annotation is int else "1"
    return params


def _database_digest(db_session) -> dict[str, str]:
    """Every row of every table, as one digest per table (Core reads, so no
    autoflush; ordered by every column so the digest is stable)."""
    db_session.expire_all()
    out = {}
    for table in Base.metadata.sorted_tables:
        rows = db_session.execute(select(table).order_by(*table.columns)).all()
        out[table.name] = hashlib.sha256(repr([tuple(r) for r in rows]).encode()).hexdigest()
    return out


def test_the_known_writers_are_live_get_routes(client):
    routes = _get_routes()
    for path, reason in KNOWN_WRITERS.items():
        assert path in routes, f"{path} is no longer a GET route: remove it from KNOWN_WRITERS"
        assert len(reason) > 40


@pytest.mark.parametrize("path", ["/logs/export", "/list-export"])
def test_an_export_is_not_a_get(path):
    assert path not in _get_routes()
    assert path not in KNOWN_WRITERS


def test_no_get_route_writes_a_row(client, db_session, tenant_pair):
    bundle = tenant_pair["a"]
    routes = _get_routes()
    # A floor a few paths under the live count, so a lost router fails here.
    assert len(routes) > 50
    # The one write a
    # clinic GET may make is the first-sign-in stamp, one guarded
    # `UPDATE users SET first_signed_in_at ... WHERE first_signed_in_at IS
    # NULL` on an account's very first clinic request (app/auth.py
    # `_stamp_first_sign_in`), whichever GET that is. The Master signs in once
    # here, outside the walk: that sign-in writes `users` and nothing else, a
    # second sign-in writes nothing, and every GET of the walk below must then
    # leave the database byte-identical as before.
    for expected in (["users"], []):
        before = _database_digest(db_session)
        assert client.get("/me", headers=OWNER_A).status_code == 200
        db_session.rollback()
        after = _database_digest(db_session)
        assert sorted(t for t in before if before[t] != after[t]) == expected
    walked, writers = [], {}
    for path in sorted(routes):
        if path in KNOWN_WRITERS:
            continue
        url = _fill_path(path, bundle)
        before = _database_digest(db_session)
        resp = client.get(url, params=_required_query(routes[path]), headers=OWNER_A)
        db_session.rollback()
        after = _database_digest(db_session)
        changed = sorted(t for t in before if before[t] != after[t])
        if changed:
            writers[path] = (resp.status_code, changed)
        walked.append((path, resp.status_code))
    assert not writers, (
        "These GET routes wrote to the database (status, tables changed). A GET that has to record "
        f"something is a POST; or name it in KNOWN_WRITERS with the reason: {writers}")
    # The walk reached real answers, not only refusals: most GETs answer 200
    # to a clinic's owner with that clinic's own rows.
    ok = [p for p, status in walked if status == 200]
    assert len(ok) >= 50, walked
