"""A duplicate catalog create answers 201 with the existing row.

The three catalog create routes used to answer a duplicate with 409. A
security scanner read that as two alerts that were never real:

- the SQL injection rule: the "original" value and the "true" variant both
  already existed (409, same body once the value is stripped), the "false"
  variant was new (201), so original == true != false;
- the path traversal rule: its "does not exist" probe got a 409 on a later
  pass, so it went on, and the URL's last segment was a new name (201).

Now a duplicate (the same match rule as before) answers with the stored row,
a new name with a new row. Every body carries the row's own id, so no two
different names can ever give the same body, and the "does not exist" probe
gets a 2xx every time.

A user-agent fuzzer compares every replay's status with the first create's
201, so a duplicate answers 201 too. The contract the app builds against is
the header: `X-Add-Result: created` = a new row was stored; `existing` = the
stored row, nothing stored.
"""
import pytest
from sqlalchemy import event, insert

from app.main import app
from app.models import CustomColumn, InsurancePlan, LocationMapping

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")

# The "true" suffixes a SQL injection scan rule appends, and its "false"
# counterpart.
SQLI_AND_TRUE_SUFFIXES = (" AND 1=1 -- ", "' AND '1'='1' -- ", '" AND "1"="1" -- ',
                          " AND 1=1", "' AND '1'='1", '" AND "1"="1', "%", "%'  --", '%"  --')
SQLI_AND_FALSE_SUFFIX = " AND 1=2"

# The value a scanner's OpenAPI import puts in every string field.
ORIGINAL = "John Doe"

# (route, body field, model, model column) for each create route.
ROUTES = [
    # POST /catalog/insurance-plans does not store a typed name (a name off the
    # list answers 409, the same body every time); its scanner sequences are
    # pinned in tests/test_insurance_options.py (test_zap_*).
    ("/catalog/custom-columns", "name", CustomColumn, CustomColumn.name),
    # POST /catalog/locations is gone (the town list is GET /catalog/places).
]
IDS = ["custom-columns"]


def _body(field, value, region="John Doe"):
    return {field: value, "region": region} if field == "town" else {field: value}


def _count(db, model, org_id):
    return db.query(model).filter(model.org_id == org_id).count()


def _rows(db, model, column, org_id, value):
    return db.query(model).filter(model.org_id == org_id, column == value).all()


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_the_same_name_twice_answers_created_then_existing_with_the_same_row(client, seeded, db_session, route,
                                                                           field, model, column):
    org_id = seeded["org"].id
    first = client.post(route, json=_body(field, "Procedures Z"), headers=STEWARD)
    assert first.status_code == 201 and first.headers["X-Add-Result"] == "created"
    before = _count(db_session, model, org_id)

    again = client.post(route, json=_body(field, "Procedures Z"), headers=STEWARD)
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "existing"
    # The existing row, in the route's own body shape: same keys, same id.
    assert again.json() == first.json()
    assert again.json()["id"] == first.json()["id"]

    db_session.expire_all()
    assert _count(db_session, model, org_id) == before, "a duplicate stored a second row"
    assert len(_rows(db_session, model, column, org_id, "Procedures Z")) == 1


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_a_trimmed_duplicate_matches_the_stored_row(client, seeded, route, field, model, column):
    """The match rule is unchanged: the name is trimmed by the schema, then
    compared exactly, so padding finds the stored row."""
    first = client.post(route, json=_body(field, "Trim Me"), headers=STEWARD)
    padded = client.post(route, json=_body(field, "  Trim Me  "), headers=STEWARD)
    assert (first.status_code, padded.status_code) == (201, 201)
    assert (first.headers["X-Add-Result"], padded.headers["X-Add-Result"]) == ("created", "existing")
    assert padded.json() == first.json()


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_zaps_boolean_sequence_never_gives_the_original_body_twice(client, seeded, db_session, route, field,
                                                                    model, column):
    """The SQL injection rule compares the original's answer with the "true" variant's and
    the "false" variant's. The original is already stored (an earlier pass
    added it): the existing row (`existing`). Each variant is a new literal
    name: a new row with its own id (`created`). No variant's body equals the
    original's; all are 201, and the rule compares bodies only."""
    org_id = seeded["org"].id
    stored = client.post(route, json=_body(field, ORIGINAL), headers=STEWARD)
    assert stored.status_code == 201

    original = client.post(route, json=_body(field, ORIGINAL), headers=STEWARD)
    assert original.status_code == 201 and original.headers["X-Add-Result"] == "existing"
    assert original.json() == stored.json()

    seen_ids = {original.json()["id"]}
    variants = [ORIGINAL + s for s in SQLI_AND_TRUE_SUFFIXES] + [ORIGINAL + SQLI_AND_FALSE_SUFFIX]
    for value in variants:
        resp = client.post(route, json=_body(field, value), headers=STEWARD)
        assert resp.status_code == 201, f"{value!r} answered {resp.status_code}"
        assert resp.headers["X-Add-Result"] == "created", value
        got = resp.json()
        assert got[field] == value.strip(), "the variant was not stored as its literal text"
        assert got["id"] not in seen_ids, f"{value!r} reused an existing row's id"
        seen_ids.add(got["id"])
        assert got != original.json()
        assert resp.text != original.text

    db_session.expire_all()
    for value in variants:
        assert len(_rows(db_session, model, column, org_id, value.strip())) == 1


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_a_second_pass_of_the_true_variant_matches_only_itself(client, seeded, route, field, model, column):
    """On the scanner's next pass the "true" variant is a duplicate too: its own row
    (`existing`), still a different body from the original's."""
    original = client.post(route, json=_body(field, ORIGINAL), headers=STEWARD).json()
    true_value = ORIGINAL + " AND 1=1"
    first_true = client.post(route, json=_body(field, true_value), headers=STEWARD)
    again_true = client.post(route, json=_body(field, true_value), headers=STEWARD)
    assert (first_true.status_code, again_true.status_code) == (201, 201)
    assert again_true.headers["X-Add-Result"] == "existing"
    assert again_true.json() == first_true.json()
    assert again_true.json()["id"] != original["id"]


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_a_row_the_clinic_already_had_answers_existing(client, seeded, db_session, route, field, model, column):
    """A row stored before this request (not by the API under test) is found
    the same way: `existing`, its own id, nothing added."""
    org_id = seeded["org"].id
    if model is CustomColumn:
        db_session.add(CustomColumn(org_id=org_id, name="Procedures"))
        db_session.commit()
    value = {InsurancePlan: "Ashcombe Health", CustomColumn: "Procedures", LocationMapping: "Waukesha"}[model]
    stored = _rows(db_session, model, column, org_id, value)[0]
    before = _count(db_session, model, org_id)

    resp = client.post(route, json=_body(field, value), headers=STEWARD)
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    assert resp.json()["id"] == stored.id
    assert resp.json()[field] == value
    db_session.expire_all()
    assert _count(db_session, model, org_id) == before


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_another_clinics_name_is_new_here(client, tenant_pair, db_session, route, field, model, column):
    """Tenancy is unchanged: the match is within the caller's clinic, so a
    name only clinic B holds is a new row (201) in clinic A, and B's row is
    neither returned nor touched."""
    key = {InsurancePlan: "plan", CustomColumn: "column", LocationMapping: "location"}[model]
    b_row = tenant_pair["b"][key]
    b_value = getattr(b_row, column.key)

    resp = client.post(route, json=_body(field, b_value), headers=STEWARD)
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "created"
    assert resp.json()["id"] != b_row.id
    db_session.expire_all()
    assert len(_rows(db_session, model, column, tenant_pair["b"]["org"].id, b_value)) == 1
    assert len(_rows(db_session, model, column, tenant_pair["a"]["org"].id, b_value)) == 1


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_a_staff_duplicate_is_still_refused(client, seeded, route, field, model, column):
    """The role check comes first: a staff account gets 403 for a duplicate as
    for a new name, never the stored row."""
    value = {InsurancePlan: "Ashcombe Health", CustomColumn: "Any", LocationMapping: "Waukesha"}[model]
    resp = client.post(route, json=_body(field, value), headers=auth_headers("staff@example.org"))
    assert resp.status_code == 403


@pytest.mark.parametrize("route", [r[0] for r in ROUTES], ids=IDS)
def test_openapi_documents_201_with_the_add_result_header(route):
    """201 is the one documented success (a duplicate is a 201 too),
    with the row's schema and the `X-Add-Result` header; no 200, no 409."""
    responses = app.openapi()["paths"][route]["post"]["responses"]
    assert "201" in responses
    assert responses["201"]["content"]["application/json"]["schema"]
    assert responses["201"]["headers"]["X-Add-Result"]["schema"]["enum"] == ["created", "existing"]
    assert "200" not in responses
    assert "409" not in responses


@pytest.mark.parametrize("route,field,model,column", ROUTES, ids=IDS)
def test_a_racing_duplicate_answers_existing_not_500(client, seeded, db_session, route, field, model, column):
    """Two identical creates at the same moment can both pass the duplicate
    check; the second insert then hits the unique constraint
    (uq_insurance_plan_org_name, uq_custom_column_org_name, uq_location_org_town).
    That loser must answer like any duplicate: 201 `existing` with the
    winner's row, not 500. Simulated by committing the winner's row from another connection
    between this request's check and its insert."""
    org_id = seeded["org"].id
    value = "Race Winner"
    values = {"org_id": org_id, column.key: value}
    if model is LocationMapping:
        values["region"] = "Racine County"
    fired = []

    def _winner_commits_first(session, _flush_context, _instances):
        if fired:
            return
        fired.append(True)
        with session.get_bind().connect() as other:
            other.execute(insert(model.__table__).values(**values))
            other.commit()

    event.listen(db_session, "before_flush", _winner_commits_first)
    try:
        resp = client.post(route, json=_body(field, value), headers=STEWARD)
    finally:
        event.remove(db_session, "before_flush", _winner_commits_first)

    assert fired, "the race was not staged"
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    db_session.expire_all()
    rows = _rows(db_session, model, column, org_id, value)
    assert len(rows) == 1
    assert resp.json()["id"] == rows[0].id
    assert resp.json()[field] == value
    if model is LocationMapping:
        assert resp.json()["region"] == "Racine County", "the winner's stored row, not the loser's body"

    # The session is usable after the rollback: a fresh name still adds.
    after = client.post(route, json=_body(field, "After The Race"), headers=STEWARD)
    assert after.status_code == 201
