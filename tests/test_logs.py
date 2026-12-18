import pytest

from app.models import UsageEvent

from .conftest import auth_headers


def _seed_events(db_session, seeded):
    # The /events route is gone; the rows it wrote are inserted directly.
    users = seeded["users"]
    org_id = seeded["org"].id
    for who, kind, details in (("staff", "search", {"result_count": 1}),
                               ("steward", "search", {"result_count": 2}),
                               ("staff", "provider_view", {"office_id": 1})):
        db_session.add(UsageEvent(org_id=org_id, user_id=users[who].id, event_type=kind, details=details))
    db_session.commit()


def test_only_owner_can_list_logs(client, seeded, db_session):
    _seed_events(db_session, seeded)
    assert client.get("/logs", headers=auth_headers("staff@example.org")).status_code == 403
    assert client.get("/logs", headers=auth_headers("steward@example.org")).status_code == 403
    resp = client.get("/logs", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["total"] == 3


def test_filter_logs_by_event_type(client, seeded, db_session):
    _seed_events(db_session, seeded)
    resp = client.get("/logs", params={"event_type": "provider_view"}, headers=auth_headers("owner@example.org"))
    body = resp.json()
    assert body["total"] == 1
    assert body["rows"][0]["event_type"] == "provider_view"


def test_filter_logs_by_user(client, seeded, db_session):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    resp = client.get("/logs", params={"person": staff_id}, headers=auth_headers("owner@example.org"))
    body = resp.json()
    assert body["total"] == 2
    assert all(r["user_email"] == "staff@example.org" for r in body["rows"])


def test_event_types_lists_distinct_values(client, seeded, db_session):
    _seed_events(db_session, seeded)
    resp = client.get("/logs/event-types", headers=auth_headers("owner@example.org"))
    assert set(resp.json()) == {"search", "provider_view"}


def test_export_logs_returns_csv(client, seeded, db_session):
    _seed_events(db_session, seeded)
    resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    body = resp.text
    assert "timestamp,event_type,user_email,details" in body
    assert "staff@example.org" in body
    assert body.count("\n") >= 3  # header + 3 rows (allow trailing newline variance)


def test_export_logs_survives_a_user_with_no_email(client, seeded, db_session):
    # users.email is nullable (a username sign-in has none), so the export's
    # CSV sanitizer must not call .startswith on None -- that would be a 500
    # for the whole export as soon as one such user had an event. Their cell
    # is empty.
    _seed_events(db_session, seeded)
    staff = seeded["users"]["staff"]
    staff.email = None
    db_session.commit()
    resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    rows = [line.split(",") for line in resp.text.splitlines()[1:] if line]
    assert any(r[1] == "search" and r[2] == "" for r in rows)
    assert "steward@example.org" in resp.text


def test_export_is_itself_audited_with_filters_and_count(client, seeded, db_session):
    """The export carries staff email addresses out of the system, so it must
    leave a record: who exported, with which filters, and how many rows."""
    _seed_events(db_session, seeded)
    resp = client.post("/logs/export", params={"event_type": "search", "days": 30},
                      headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    # The rows are read before the event is recorded, so an export never
    # contains its own record.
    assert "logs.exported" not in resp.text

    logs = client.get("/logs", params={"event_type": "logs.exported"},
                      headers=auth_headers("owner@example.org")).json()
    assert logs["total"] == 1
    row = logs["rows"][0]
    assert row["user_email"] == "owner@example.org"
    assert row["details"] == {"filter_event_type": "search", "filter_user_id": None, "days": 30, "rows": 2}


# --- typed and bounded query parameters ------------------------------------
#
# Free strings and ints are exactly what a fuzzer (null bytes, oversized
# strings, absurd ranges) hits. Each must answer a clean 422, never a 500
# -- a crash on an untrusted query string is a denial of service.


def test_logs_rejects_malformed_person(client, seeded):
    resp = client.get("/logs", params={"person": "not-a-uuid"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_logs_rejects_overlong_event_type(client, seeded):
    resp = client.get("/logs", params={"event_type": "x" * 65}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_logs_accepts_event_type_at_the_boundary(client, seeded):
    # 64 characters is allowed; only 65+ is rejected. Not a match (none
    # seeded), so 200 with zero rows -- proves the boundary itself, not a hit.
    resp = client.get("/logs", params={"event_type": "x" * 64}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200


def test_logs_rejects_out_of_range_days(client, seeded):
    assert client.get("/logs", params={"days": 0}, headers=auth_headers("owner@example.org")).status_code == 422
    assert client.get("/logs", params={"days": -1}, headers=auth_headers("owner@example.org")).status_code == 422
    assert client.get("/logs", params={"days": 3651}, headers=auth_headers("owner@example.org")).status_code == 422


# --- bounded paging (limit/offset) -----------------------------------------
#
# `limit` and `offset` both have a lower bound: a negative limit must be a
# clean 422 (on SQLite a negative LIMIT means "no limit", quietly defeating
# the 2000 cap; on Postgres it is a DataError, a 500 through
# db_error_guard). Bounded the same way `days` is.

def test_logs_negative_limit_is_a_422(client, seeded):
    resp = client.get("/logs", params={"limit": -1}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_logs_zero_limit_is_a_422(client, seeded):
    resp = client.get("/logs", params={"limit": 0}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_logs_negative_offset_is_a_422(client, seeded):
    resp = client.get("/logs", params={"offset": -1}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_logs_limit_and_offset_at_the_boundary_still_work(client, seeded, db_session):
    _seed_events(db_session, seeded)
    resp = client.get("/logs", params={"limit": 1, "offset": 0}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert len(resp.json()["rows"]) == 1


def test_logs_filter_by_user_still_works_with_a_real_uuid(client, seeded, db_session):
    # The typed UUID param still has to do its job, not just reject bad input.
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    resp = client.get("/logs", params={"person": staff_id}, headers=auth_headers("owner@example.org"))
    body = resp.json()
    assert body["total"] == 2
    assert all(r["user_email"] == "staff@example.org" for r in body["rows"])


def test_export_logs_rejects_malformed_person(client, seeded):
    resp = client.post("/logs/export", params={"person": "not-a-uuid"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_export_logs_rejects_overlong_event_type(client, seeded):
    resp = client.post("/logs/export", params={"event_type": "x" * 65}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422


def test_export_logs_rejects_out_of_range_days(client, seeded):
    assert client.post("/logs/export", params={"days": 0}, headers=auth_headers("owner@example.org")).status_code == 422
    assert client.post("/logs/export", params={"days": 3651}, headers=auth_headers("owner@example.org")).status_code == 422


def test_export_logs_days_left_unset_still_exports_everything(client, seeded, db_session):
    # `days` on export defaults to None (no date filter, unlike /logs's
    # default 30) -- the bound must not force a value where none was asked.
    _seed_events(db_session, seeded)
    resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.text.count("\n") >= 3


# The old `user_id` name is a hidden alias.
def test_logs_still_accepts_the_old_user_id_name(client, seeded, db_session):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    resp = client.get("/logs", params={"user_id": staff_id}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["total"] == 2


def test_logs_export_still_accepts_the_old_user_id_name(client, seeded, db_session):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    resp = client.post("/logs/export", params={"user_id": staff_id}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert "staff@example.org" in resp.text and "steward@example.org" not in resp.text


# --- the export in short transactions ---------------------------------------
#
# A long export in one transaction can outlive Postgres's 60 s
# idle-in-transaction cutoff and have its connection cut, and the
# connections it holds push everyone else's wait up. The export reads in
# chunks, each in its own short transaction. Its output must not change by
# one byte.

import csv as _csv
import io as _io
from datetime import datetime as _dt
from datetime import timedelta as _td
from datetime import timezone as _tz

from sqlalchemy import event as _event

from app.models import Organization as _Org
from app.models import Role as _Role
from app.models import UsageEvent as _UsageEvent
from app.models import User as _User
from app.routers import logs as _logs


def _seed_export_rows(db_session, seeded, n=40):
    """`n` events with distinct times and every awkward cell: formula-shaped
    text, a user with no email, a deleted user (NULL), nested details, plus
    another organization's rows that must never appear."""
    org_id = seeded["users"]["owner"].org_id
    staff, steward = seeded["users"]["staff"], seeded["users"]["steward"]
    nomail = _User(org_id=org_id, username="nomail", role=_Role.staff)
    db_session.add(nomail)
    other = _Org(name="Other Synthetic Clinic", slug="other-synthetic-clinic")
    db_session.add(other)
    db_session.flush()
    base = _dt(2026, 9, 30, 8, 0, 0, tzinfo=_tz.utc)
    users = [staff.id, steward.id, nomail.id, None]
    kinds = ["search", "provider_view", "=HYPERLINK(1)", "+sum", "-x", "@cmd"]
    for i in range(n):
        db_session.add(_UsageEvent(
            org_id=org_id, user_id=users[i % 4], event_type=kinds[i % 6],
            details={"i": i, "q": "=1+1" if i % 5 == 0 else "plain", "nested": {"a": [i]}},
            created_at=base + _td(minutes=37 * i, microseconds=i)))
        db_session.add(_UsageEvent(org_id=other.id, event_type="search", details={"i": i},
                                   created_at=base + _td(minutes=37 * i)))
    db_session.commit()
    return org_id


def _reference_export(db_session, org_id, event_type=None, user_id=None, days=None, max_rows=50_000):
    """The export as written before it was chunked: one query, one transaction."""
    q = db_session.query(_UsageEvent).filter(_UsageEvent.org_id == org_id)
    if event_type:
        q = q.filter(_UsageEvent.event_type == event_type)
    if user_id:
        q = q.filter(_UsageEvent.user_id == user_id)
    if days:
        q = q.filter(_UsageEvent.created_at >= _dt.now(_tz.utc) - _td(days=days))
    rows = q.order_by(_UsageEvent.created_at.desc()).limit(max_rows).all()
    users = {u.id: u for u in db_session.query(_User).filter(_User.org_id == org_id).all()}
    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(["timestamp", "event_type", "user_email", "details"])
    for r in rows:
        writer.writerow([
            r.created_at.isoformat(),
            _logs._sanitize_csv_cell(r.event_type),
            _logs._sanitize_csv_cell(users[r.user_id].email if r.user_id in users else ""),
            _logs._sanitize_csv_cell(str(r.details or {})),
        ])
    db_session.rollback()
    return buf.getvalue(), len(rows)


@pytest.mark.parametrize("chunk", [7, 1000])
def test_the_export_file_is_byte_for_byte_what_it_was(client, seeded, db_session, monkeypatch, chunk):
    monkeypatch.setattr(_logs, "EXPORT_CHUNK_ROWS", chunk, raising=False)
    org_id = _seed_export_rows(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    # The formula-shaped rows are still exported and neutralized in the
    # unfiltered cases; filtering BY a formula-shaped type is refused (an
    # event type is a code, `logs.EVENT_TYPE_PATTERN`; asserted at the end),
    # so the combined case filters by a real one.
    cases = [{}, {"event_type": "search"}, {"person": staff_id}, {"days": 2},
             {"event_type": "provider_view", "person": staff_id}]
    for params in cases:
        expected, count = _reference_export(
            db_session, org_id, params.get("event_type"), params.get("person"), params.get("days"))
        resp = client.post("/logs/export", params=params, headers=auth_headers("owner@example.org"))
        assert resp.status_code == 200
        assert resp.headers["content-disposition"] == "attachment; filename=referralfinderx-logs.csv"
        assert resp.content == expected.encode(), params
        audit = client.get("/logs", params={"event_type": "logs.exported", "limit": 1},
                           headers=auth_headers("owner@example.org")).json()["rows"][0]
        assert audit["details"]["rows"] == count
    refused = client.post("/logs/export", params={"event_type": "=HYPERLINK(1)", "person": staff_id},
                          headers=auth_headers("owner@example.org"))
    assert refused.status_code == 422


def test_the_export_stops_at_its_row_ceiling_as_before(client, seeded, db_session, monkeypatch):
    """The ceiling is a named constant now, not an inline 50_000; the
    behavior (the newest rows, up to the ceiling) is the same."""
    monkeypatch.setattr(_logs, "EXPORT_CHUNK_ROWS", 7, raising=False)
    monkeypatch.setattr(_logs, "EXPORT_MAX_ROWS", 25, raising=False)
    org_id = _seed_export_rows(db_session, seeded)
    expected, count = _reference_export(db_session, org_id, max_rows=25)
    resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    assert count == 25
    assert resp.content == expected.encode()


def test_the_export_reads_each_chunk_in_its_own_short_transaction(client, seeded, db_session, monkeypatch):
    """No transaction may read more than one chunk of rows, so none lives as
    long as the export: the 60 s idle-in-transaction cutoff can never end
    one mid-stream, and the connection goes back to the pool between chunks."""
    monkeypatch.setattr(_logs, "EXPORT_CHUNK_ROWS", 7, raising=False)
    _seed_export_rows(db_session, seeded, n=20)
    engine = db_session.get_bind()
    txn = {"n": 0, "open": False}
    reads: list[int] = []

    def _begin(conn):
        txn["n"] += 1
        txn["open"] = True

    def _end(conn):
        txn["open"] = False

    def _statement(conn, cursor, statement, params, context, executemany):
        sql = " ".join(statement.split()).lower()
        if ("from usage_events" in sql and sql.startswith("select")
                and "count(" not in sql and "max(" not in sql):
            reads.append(txn["n"])

    _event.listen(engine, "begin", _begin)
    _event.listen(engine, "commit", _end)
    _event.listen(engine, "rollback", _end)
    _event.listen(engine, "before_cursor_execute", _statement)
    try:
        resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    finally:
        _event.remove(engine, "begin", _begin)
        _event.remove(engine, "commit", _end)
        _event.remove(engine, "rollback", _end)
        _event.remove(engine, "before_cursor_execute", _statement)
    assert resp.status_code == 200
    assert len(resp.text.splitlines()) == 21
    assert len(reads) >= 3, reads           # 20 rows in chunks of 7
    assert len(reads) == len(set(reads)), reads  # one row read per transaction
    assert not txn["open"]  # nothing left open once the file is sent


def test_the_export_survives_its_boundary_row_being_deleted_mid_stream(seeded, db_session, monkeypatch):
    """A prune between two chunks can delete the very row the next chunk
    starts after. The export must carry on from that row's time and send
    every row that is still there."""
    monkeypatch.setattr(_logs, "EXPORT_CHUNK_ROWS", 7)
    captured = {}
    monkeypatch.setattr(_logs, "StreamingResponse",
                        lambda content, **kw: captured.setdefault("gen", content))
    org_id = _seed_export_rows(db_session, seeded)
    expected, _count = _reference_export(db_session, org_id)
    boundary = (db_session.query(_UsageEvent).filter(_UsageEvent.org_id == org_id)
                .order_by(_UsageEvent.created_at.desc(), _UsageEvent.id.desc())
                .offset(6).first())  # the last row of the first chunk of 7
    boundary_id = boundary.id
    db_session.rollback()

    owner = seeded["users"]["owner"]
    _logs.export_logs(event_type=None, person=None, user_id=None, days=None,
                      db=db_session, user=owner)
    gen = captured["gen"]
    parts = [next(gen), next(gen)]  # the header, then the first chunk
    db_session.query(_UsageEvent).filter(_UsageEvent.id == boundary_id).delete()
    db_session.commit()
    parts.extend(gen)

    # The boundary row went out in the first chunk before it was deleted;
    # every row after it follows.
    assert "".join(parts) == expected


# --- the export is a POST ---------------------------------------------------
#
# It writes its own `logs.exported` audit row, and a GET that writes makes two
# reads of /logs and /analytics differ, which ZAP's User Agent Fuzzer (10104)
# reads as answers varying with the browser. There is no GET, and no alias.


def _exported_rows(db_session) -> int:
    db_session.expire_all()
    return db_session.query(_UsageEvent).filter(_UsageEvent.event_type == "logs.exported").count()


def test_the_export_is_a_post_with_the_same_file_and_one_audit_row(client, seeded, db_session):
    org_id = _seed_export_rows(db_session, seeded, n=12)
    expected, count = _reference_export(db_session, org_id)
    before = _exported_rows(db_session)
    resp = client.post("/logs/export", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert resp.content == expected.encode()
    assert _exported_rows(db_session) == before + 1
    row = (db_session.query(_UsageEvent).filter(_UsageEvent.event_type == "logs.exported")
           .order_by(_UsageEvent.id.desc()).first())
    assert row.details["rows"] == count
    assert row.user_id == seeded["users"]["owner"].id


def test_the_retired_get_answers_405_and_writes_nothing(client, seeded, db_session):
    _seed_events(db_session, seeded)
    before = _exported_rows(db_session)
    for params in ({}, {"event_type": "search"}, {"days": 30}):
        resp = client.get("/logs/export", params=params, headers=auth_headers("owner@example.org"))
        assert resp.status_code == 405, params
        assert "text/csv" not in resp.headers.get("content-type", "")
    assert _exported_rows(db_session) == before


def test_the_export_is_documented_as_a_post_only():
    from app.main import app

    path = app.openapi()["paths"]["/logs/export"]
    assert set(path) == {"post"}


def test_only_the_owner_may_export(client, seeded, db_session):
    before = _exported_rows(db_session)
    for who in ("staff@example.org", "steward@example.org"):
        assert client.post("/logs/export", headers=auth_headers(who)).status_code == 403
    assert _exported_rows(db_session) == before
