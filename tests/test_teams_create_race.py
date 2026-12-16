"""POST /teams under a race.

Two creates of the same active name at the same moment can both pass the
duplicate check (`_active_named`); the second insert then hits the unique
index `uq_teams_name` (org_id, lower(name)) WHERE archived_at IS NULL AND
name <> ''. That loser must answer like any repeat -- 201, `X-Add-Result:
existing`, the winner's stored team -- not 500, the same contract the catalog
creates keep (tests/test_catalog_duplicate_create.py,
`test_a_racing_duplicate_answers_existing_not_500`).

Simulated by committing the winner's row from a second connection between
this request's check and its own flush.
"""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, insert

from app.models import Team, UsageEvent

from ._teams_helpers import clinic, headers


@pytest.fixture
def c(db_session):
    return clinic(db_session)


def _active_named(db, org_id, name):
    db.expire_all()
    return [t for t in db.query(Team).filter(Team.org_id == org_id, Team.archived_at.is_(None)).all()
            if t.name.lower() == name.lower()]


def test_a_racing_repeat_team_name_answers_existing_not_500(client, db_session, c):
    org_id = c["org"].id
    winner_id = str(uuid4())
    now = datetime.now(timezone.utc)
    fired = []

    def _winner_commits_first(session, _flush_context, _instances):
        if fired or not any(isinstance(o, Team) and o.name == "Race Winner" for o in session.new):
            return
        fired.append(True)
        with session.get_bind().connect() as other:
            other.execute(insert(Team.__table__).values(
                id=winner_id, org_id=org_id, kind="team", name="RACE WINNER", description="The winner's words",
                ceiling="staff", created_at=now, updated_at=now))
            other.commit()

    audits_before = db_session.query(UsageEvent).filter(UsageEvent.event_type == "team.created").count()
    event.listen(db_session, "before_flush", _winner_commits_first)
    try:
        resp = client.post("/teams", json={"name": "Race Winner", "description": "Loser", "ceiling": "lite"},
                           headers=headers(c["maureen"]))
    finally:
        event.remove(db_session, "before_flush", _winner_commits_first)

    assert fired, "the race was not staged"
    assert resp.status_code == 201, resp.text
    assert resp.headers["X-Add-Result"] == "existing"
    assert resp.json()["id"] == winner_id
    assert resp.json()["description"] == "The winner's words", "the winner's stored team, not the loser's body"
    assert [t.id for t in _active_named(db_session, org_id, "race winner")] == [winner_id]
    assert db_session.query(UsageEvent).filter(UsageEvent.event_type == "team.created").count() == audits_before

    # The session is usable after the rollback: a fresh name still adds.
    after = client.post("/teams", json={"name": "After The Race", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert after.status_code == 201 and after.headers["X-Add-Result"] == "created"


def test_an_integrity_error_with_no_stored_match_is_not_swallowed(client, db_session, c):
    """Any other integrity error at the flush (no active team of that name
    found afterwards) is re-raised unchanged, never turned into `existing`:
    the app's database-error handler then answers its 500 as before."""
    from sqlalchemy.exc import IntegrityError

    def _boom(session, _flush_context, _instances):
        if any(isinstance(o, Team) and o.name == "Broken" for o in session.new):
            raise IntegrityError("INSERT INTO teams", {}, Exception("some other constraint"))

    event.listen(db_session, "before_flush", _boom)
    try:
        resp = client.post("/teams", json={"name": "Broken", "ceiling": "staff"}, headers=headers(c["maureen"]))
    finally:
        event.remove(db_session, "before_flush", _boom)
    assert resp.status_code == 500 and "X-Add-Result" not in resp.headers
    assert _active_named(db_session, c["org"].id, "broken") == []


def test_a_racing_rename_to_a_taken_name_answers_409_not_500(client, db_session, c):
    """PATCH /teams/{id} under a race.
    A create of the same name commits between the rename's `_name_taken` check
    and its flush; the rename hits `uq_teams_name` and must answer the check's
    own 409, not 500, and leave its team's name as it was."""
    org_id = c["org"].id
    made = client.post("/teams", json={"name": "Before Rename", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert made.status_code == 201, made.text
    team_id = made.json()["id"]
    winner_id = str(uuid4())
    now = datetime.now(timezone.utc)
    fired = []

    def _winner_commits_first(session, _flush_context, _instances):
        if fired or not any(isinstance(o, Team) and o.name == "Race Rename" for o in session.dirty):
            return
        fired.append(True)
        with session.get_bind().connect() as other:
            other.execute(insert(Team.__table__).values(
                id=winner_id, org_id=org_id, kind="team", name="RACE RENAME", description="",
                ceiling="staff", created_at=now, updated_at=now))
            other.commit()

    audits_before = db_session.query(UsageEvent).filter(UsageEvent.event_type == "team.updated").count()
    event.listen(db_session, "before_flush", _winner_commits_first)
    try:
        resp = client.patch(f"/teams/{team_id}", json={"name": "Race Rename"}, headers=headers(c["maureen"]))
    finally:
        event.remove(db_session, "before_flush", _winner_commits_first)

    assert fired, "the race was not staged"
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "A team with that name already exists."
    assert [t.id for t in _active_named(db_session, org_id, "race rename")] == [winner_id]
    assert [t.id for t in _active_named(db_session, org_id, "before rename")] == [team_id]
    assert db_session.query(UsageEvent).filter(UsageEvent.event_type == "team.updated").count() == audits_before

    # The session is usable after the rollback: a free name still renames.
    after = client.patch(f"/teams/{team_id}", json={"name": "After The Rename"}, headers=headers(c["maureen"]))
    assert after.status_code == 200, after.text


def test_a_rename_integrity_error_with_no_taken_name_is_not_swallowed(client, db_session, c):
    """Any other integrity error at the rename's flush (the name is still free
    afterwards) is re-raised unchanged, never turned into the 409."""
    from sqlalchemy.exc import IntegrityError

    made = client.post("/teams", json={"name": "Rename Source", "ceiling": "staff"}, headers=headers(c["maureen"]))
    team_id = made.json()["id"]

    def _boom(session, _flush_context, _instances):
        if any(isinstance(o, Team) and o.name == "Broken Rename" for o in session.dirty):
            raise IntegrityError("UPDATE teams", {}, Exception("some other constraint"))

    event.listen(db_session, "before_flush", _boom)
    try:
        resp = client.patch(f"/teams/{team_id}", json={"name": "Broken Rename"}, headers=headers(c["maureen"]))
    finally:
        event.remove(db_session, "before_flush", _boom)
    assert resp.status_code == 500
    assert _active_named(db_session, c["org"].id, "broken rename") == []
