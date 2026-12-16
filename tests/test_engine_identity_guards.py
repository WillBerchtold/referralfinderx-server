"""The data hygiene engine's account is refused by every route that takes a person id:
403 `engine_identity`, nothing changed. These cover the team routes; the user routes have their own tests."""
import pytest

from app import engine_user
from app.models import Role, TeamMember

from ._teams_helpers import clinic, headers


def _engine(db, c):
    eid = engine_user.get_or_create(db, c["maureen"].org_id)
    db.commit()
    return eid


@pytest.mark.parametrize("body", [{}, {"is_lead": True}])
def test_put_team_member_refuses_the_engine_account(client, db_session, body):
    c = clinic(db_session)
    eid = _engine(db_session, c)
    resp = client.put(f"/teams/{c['referrals'].id}/members/{eid}", json=body, headers=headers(c["maureen"]))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "engine_identity"
    assert db_session.query(TeamMember).filter(TeamMember.user_id == eid).count() == 0


def test_delete_team_member_refuses_the_engine_account(client, db_session):
    c = clinic(db_session)
    eid = _engine(db_session, c)
    n = db_session.query(TeamMember).count()
    resp = client.delete(f"/teams/{c['referrals'].id}/members/{eid}", headers=headers(c["maureen"]))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "engine_identity"
    assert db_session.query(TeamMember).count() == n
