"""A ZAP false positive on the catalog create routes: rule 40018 (SQL Injection).

A ZAP scan raised rule 40018 (SQL Injection, High, Medium confidence) on the
three catalog create routes:

- POST /catalog/insurance-plans, parameter `name`;
- POST /catalog/custom-columns, parameter `name`;
- POST /catalog/locations, parameter `town`.

ZAP sent `ZAP AND 1=1` and `ZAP AND 1=2` and saw different answers. The
difference was the duplicate check: the original value and the "true" value
already existed (409 "already exists", the same body), the "false" value was
new (201). A duplicate now answers with the stored row, whose id differs from
every other row's, so the original's and the true variant's bodies no longer
match (tests/test_catalog_duplicate_create.py runs ZAP's whole sequence). That
answer is a 201 with `X-Add-Result: existing` (rule 10104,
tests/test_ticket_filters_and_add_result.py). These tests pin the storage: the
payload is stored as one row holding the literal text, a repeat answers with
that same row, and the text never reaches a SQL statement except as a bound
parameter.
"""
import pytest
from sqlalchemy import event

from app.models import CustomColumn, InsurancePlan, LocationMapping

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")

# (route, body field, model, model column) for each of the three alerts.
ROUTES = [
    # POST /catalog/insurance-plans no longer stores a typed name (a name off the
    # list answers 409, the same body every time); its ZAP sequences are pinned in
    # tests/test_insurance_options.py (test_zap_*).
    ("/catalog/custom-columns", "name", CustomColumn, CustomColumn.name),
    # POST /catalog/locations is gone (the town list is GET /catalog/places).
]


def _body(field, value):
    # /catalog/locations also needs a region; ZAP's import sent "John Doe".
    return {field: value, "region": "John Doe"} if field == "town" else {field: value}


def _rows(db, model, column, org_id, value):
    return db.query(model).filter(model.org_id == org_id, column == value).all()


@pytest.mark.parametrize("route,field,model,column", ROUTES)
def test_zap_and_1_equals_1_is_stored_once_as_its_literal_text(client, seeded, db_session, route, field, model, column):
    org_id = seeded["org"].id
    payload = "ZAP AND 1=1"
    before = db_session.query(model).filter(model.org_id == org_id).count()

    resp = client.post(route, json=_body(field, payload), headers=STEWARD)
    assert resp.status_code == 201
    assert resp.json()[field] == payload

    db_session.expire_all()
    rows = _rows(db_session, model, column, org_id, payload)
    assert len(rows) == 1
    assert getattr(rows[0], column.key) == payload
    # Exactly one new row: the payload did not widen or narrow any query.
    assert db_session.query(model).filter(model.org_id == org_id).count() == before + 1


@pytest.mark.parametrize("route,field,model,column", ROUTES)
def test_a_repeat_of_the_same_payload_answers_existing_with_the_same_row(client, seeded, db_session, route,
                                                                          field, model, column):
    org_id = seeded["org"].id
    payload = "ZAP AND 1=1"

    first = client.post(route, json=_body(field, payload), headers=STEWARD)
    assert first.status_code == 201
    repeat = client.post(route, json=_body(field, payload), headers=STEWARD)
    assert repeat.status_code == 201 and repeat.headers["X-Add-Result"] == "existing"
    assert repeat.json() == first.json()

    db_session.expire_all()
    assert len(_rows(db_session, model, column, org_id, payload)) == 1


@pytest.mark.parametrize("route,field,model,column", ROUTES)
def test_the_false_condition_is_simply_a_different_new_name(client, seeded, db_session, route, field, model, column):
    """The pair ZAP compared: `1=1` after it exists answers its own row
    (`existing`), `1=2` is a new value and answers a new row (`created`). Two literal rows,
    each stored once, each with its own id."""
    org_id = seeded["org"].id
    true_first = client.post(route, json=_body(field, "ZAP AND 1=1"), headers=STEWARD)
    assert true_first.status_code == 201
    true_again = client.post(route, json=_body(field, "ZAP AND 1=1"), headers=STEWARD)
    assert true_again.status_code == 201 and true_again.headers["X-Add-Result"] == "existing"
    assert true_again.json()["id"] == true_first.json()["id"]
    false = client.post(route, json=_body(field, "ZAP AND 1=2"), headers=STEWARD)
    assert false.status_code == 201 and false.headers["X-Add-Result"] == "created"
    assert false.json()["id"] != true_first.json()["id"]

    db_session.expire_all()
    assert len(_rows(db_session, model, column, org_id, "ZAP AND 1=1")) == 1
    assert len(_rows(db_session, model, column, org_id, "ZAP AND 1=2")) == 1


@pytest.mark.parametrize("route,field,model,column", ROUTES)
def test_the_payload_reaches_sql_only_as_a_bound_parameter(client, seeded, db_session, route, field, model, column):
    payload = "ZAP AND 1=1"
    seen = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, parameters))

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        resp = client.post(route, json=_body(field, payload), headers=STEWARD)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    assert resp.status_code == 201

    assert seen, "the listener saw no statement; the check proves nothing"
    assert not [s for s, _ in seen if "1=1" in s], "the payload appeared in SQL text"
    assert any(payload in (p if isinstance(p, (tuple, list)) else tuple((p or {}).values())) for _, p in seen), \
        "the payload was not passed as a bound parameter"
