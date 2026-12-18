"""On real Postgres: a vendor request opened by another connection inside send_to_vendor's window.

A competing open request inserted with raw SQL, skipping the API's ticket lock, between
`ticket_flow.send_to_vendor`'s open-request check and its insert would hit uq_vendor_requests_open_ticket (23505)
and the route would answer 500. The insert runs in a savepoint and
a collision answers as a second press does: the open request, `created` False (the route's 200).

Two real connections on a throwaway database: the flow's session, and a second connection that opens the competing
request inside the window -- committed before the flow's insert, or still uncommitted so the insert waits on the
unique index and fails once the other side commits. Skipped unless RFX_TEST_PG_URL names a local Postgres.
"""
from __future__ import annotations

import os
import secrets
import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, event, insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ._schema_template import create_schema

pytestmark = pytest.mark.pg

RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")


@pytest.fixture(scope="module")
def pg():
    if not RFX_TEST_PG_URL:
        pytest.skip("set RFX_TEST_PG_URL to a local Postgres server")
    import db_url_guard

    from app.db import Base

    assert db_url_guard.classify_url(RFX_TEST_PG_URL) == db_url_guard.LOCAL_POSTGRES
    name = f"rfx_avocet_vendor_race_{secrets.token_hex(3)}"
    admin = create_engine(RFX_TEST_PG_URL, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(make_url(RFX_TEST_PG_URL).set(database=name).render_as_string(hide_password=False))
        create_schema(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.mark.parametrize("other_commits", ["before_the_insert", "while_the_insert_waits"])
def test_a_request_opened_by_another_connection_in_the_window_is_answered_as_open(pg, other_commits):
    from app import ticket_flow
    from app.models import TicketEvent, User, VendorRequest

    from ._teams_helpers import clinic

    with Session(bind=pg) as setup:
        c = clinic(setup)
        t = ticket_flow.file_ticket(setup, org_id=c["org"].id, raiser=c["rosa"], category="bug",
                                    subject="SYNTHETIC subject Qqrace", body="SYNTHETIC body Qqrace")
        setup.commit()
        ticket = {"id": t.id, "org": t.org_id, "number": t.number or 0, "maureen": c["maureen"].id}

    competing_id = f"synthetic-competing-{other_commits}"
    other = pg.connect()
    other_tx = other.begin()
    committer = None
    fired = []
    db = Session(bind=pg)

    def _open_one_inside_the_window(state):
        froms = state.statement.get_final_froms() if state.is_select else []
        if fired or VendorRequest.__table__ not in froms:
            return None
        fired.append(True)
        frozen = state.invoke_statement().freeze()
        assert frozen().all() == []  # the check saw nothing open
        now = datetime.now(timezone.utc)
        other.execute(insert(VendorRequest.__table__).values(
            id=competing_id, org_id=ticket["org"], ticket_id=ticket["id"], ticket_number=ticket["number"],
            category="bug", ticket_state="open", sent_by_id=ticket["maureen"], sent_at=now, status="sent",
            owner_note="", updated_at=now))
        if other_commits == "before_the_insert":
            other_tx.commit()
        else:
            nonlocal committer
            committer = threading.Timer(0.5, other_tx.commit)
            committer.start()
        return frozen()

    event.listen(db, "do_orm_execute", _open_one_inside_the_window)
    try:
        maureen = db.get(User, ticket["maureen"])
        req, created = ticket_flow.send_to_vendor(db, maureen, ticket["id"])
        assert fired, "the window was never exercised"
        assert (req.id, created) == (competing_id, False)
        # The outer transaction is still usable after the savepoint's rollback: it commits.
        db.commit()
    finally:
        event.remove(db, "do_orm_execute", _open_one_inside_the_window)
        if committer is not None:
            committer.join()
        db.close()
        other.close()

    with Session(bind=pg) as check:
        open_rows = check.query(VendorRequest).filter(VendorRequest.ticket_id == ticket["id"],
                                                      VendorRequest.closed_at.is_(None)).all()
        assert [r.id for r in open_rows] == [competing_id]
        assert check.query(TicketEvent).filter(TicketEvent.ticket_id == ticket["id"],
                                               TicketEvent.type == "sent_to_vendor").count() == 0
