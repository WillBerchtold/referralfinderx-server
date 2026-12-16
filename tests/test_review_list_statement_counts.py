"""The review lists read a constant number of statements, whatever their length.

Reading ~11 statements per Pending request (the organization's known values, its plan list twice, the target
offices three times, the organization row) would hold a database connection for tens of seconds on a queue of
thousands, and a handful of such requests would empty the pool. The page reads those once. Fictional data only.
"""
from sqlalchemy import event

from app.models import ChangeRequest, Office
from app.new_values import pending_value_index
from app.routers import change_requests as cr_router

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")
STAFF = auth_headers("staff@example.org")


def _requests(db, seeded, n, start=0):
    org = seeded["org"]
    staff = seeded["users"]["staff"]
    offices = list(seeded["offices"].values())
    extra = [Office(org_id=org.id, provider_name=f"Example Office {start + i}", specialty="Cardiology",
                    location="Waukesha", region="Waukesha County") for i in range(3)]
    db.add_all(extra)
    db.flush()
    for i in range(start, start + n):
        office = (offices + extra)[i % (len(offices) + len(extra))]
        kind = i % 4
        if kind == 0:
            payload, ctype, oid, ids = {"phone": f"262-555-{i % 10000:04d}", "Ashcombe Health": "declined"}, "update", office.id, None
        elif kind == 1:
            payload, ctype, oid, ids = ({"specialty": f"Example Specialty {i}", "location": "Newtown",
                                         "website": "https://clinic.example"}, "update", office.id, None)
        elif kind == 2:
            payload, ctype, oid, ids = ({"fax": "262-555-0199"}, "bulk_update", None,
                                        [offices[0].id, offices[1].id, extra[0].id])
        else:
            payload = {"provider_name": f"Example Group {i}", "phone": "262-555-0198",
                       "locations": [{"location": "Fort Atkinson", "region": "Jefferson County"},
                                     {"location": "Jefferson", "region": "Jefferson County"}]}
            ctype, oid, ids = "add_offices", None, None
        db.add(ChangeRequest(org_id=org.id, submitted_by=staff.id, change_type=ctype, office_id=oid, office_ids=ids,
                             payload=payload, changes_summary="example", status="Pending"))
    db.commit()


def _count_statements(db, call):
    """The statements one call reads, after a first call has warmed the test's one shared session (so both counts
    are taken in the same state)."""
    call()
    db.expire_all()
    engine = db.get_bind()
    seen = []

    def _count(conn, cursor, statement, *args):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        resp = call()
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    return resp, len(seen)


def test_the_queue_reads_a_constant_number_of_statements_whatever_its_length(client, db_session, seeded):
    _requests(db_session, seeded, 4)
    small, small_n = _count_statements(db_session, lambda: client.get("/change-requests", headers=OWNER))
    assert small.status_code == 200 and len(small.json()) == 4
    _requests(db_session, seeded, 36, start=4)
    big, big_n = _count_statements(db_session, lambda: client.get("/change-requests", headers=OWNER))
    assert big.status_code == 200 and len(big.json()) == 40
    # Ten times the rows, the same statements: no read per request.
    assert big_n == small_n, (small_n, big_n)


def test_my_requests_read_a_constant_number_of_statements_whatever_their_length(client, db_session, seeded):
    _requests(db_session, seeded, 4)
    small, small_n = _count_statements(db_session, lambda: client.get("/change-requests/mine", headers=STAFF))
    assert small.status_code == 200 and len(small.json()) == 4
    _requests(db_session, seeded, 36, start=4)
    big, big_n = _count_statements(db_session, lambda: client.get("/change-requests/mine", headers=STAFF))
    assert big.status_code == 200 and len(big.json()) == 40
    assert big_n == small_n, (small_n, big_n)


def test_the_page_answers_exactly_what_each_request_answers_on_its_own(client, db_session, seeded):
    """Every row of the batched page equals that request serialized alone (the unbatched
    path, which reads everything itself), and the route answers the same rows."""
    _requests(db_session, seeded, 24)
    org_id = seeded["org"].id
    rows = (db_session.query(ChangeRequest).filter(ChangeRequest.org_id == org_id)
            .order_by(ChangeRequest.created_at.desc()).all())
    index = pending_value_index(db_session, org_id)
    page = cr_router._serialize_page(db_session, org_id, rows, index)
    alone = [cr_router._serialize(db_session, cr, index) for cr in rows]
    assert page == alone
    resp = client.get("/change-requests", headers=OWNER)
    assert resp.status_code == 200
    assert [r["id"] for r in resp.json()] == [r["id"] for r in alone]
    by_id = {r["id"]: r for r in resp.json()}
    for row in alone:
        got = by_id[row["id"]]
        for key in ("affected", "proposed_ages", "new_values", "changed_count", "offices"):
            assert got[key] == row[key], (key, got[key], row[key])
