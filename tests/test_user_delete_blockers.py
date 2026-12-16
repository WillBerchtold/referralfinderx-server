"""DELETE /users/{id}: every foreign key onto users that would block the
delete is either settled first or refused first, with plain words, never a 500.

A synthetic seed can make an Org A account the assignee of tickets in Org B,
and `before_person_delete` releases only the clinic's own tickets, so the
delete would hit a ForeignKeyViolation on `support_tickets_assignee_id_fkey`.
Production cannot hold that row (its foreign key is the composite (org_id,
assignee_id), ON DELETE SET NULL), but a database built from the models
(SQLite) can, so the route refuses it before anything is deleted.

`teams.created_by_id` and `team_members.added_by_id` do NOT block:
`ticket_flow.before_person_delete` clears both before the delete. The tests
below pin that too.
"""
import pytest

from ._auth_providers import dev_sign_in_supabase_accounts
import httpx
from app.db import Base
from app.models import SupportTicket, Team, TeamMember, User
from app.routers import users as users_module

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")

# Every foreign key onto users whose ON DELETE action would refuse the delete,
# and what deals with it before the row goes. A new one fails
# test_every_blocking_foreign_key_onto_users_is_accounted_for until it is
# cleared in before_person_delete or refused in delete_user (and listed here).
HANDLED = {
    ("teams", ("created_by_id",)): "cleared by ticket_flow.before_person_delete",
    ("team_members", ("added_by_id",)): "cleared by ticket_flow.before_person_delete",
    ("team_members", ("org_id", "user_id")): "rows removed by ticket_flow.before_person_delete",
    ("support_tickets", ("assignee_id",)): "own clinic's released by before_person_delete; "
                                           "another clinic's refused (HELD_ELSEWHERE_DELETE)",
}


def _blocking_fks():
    found = set()
    for table in Base.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            if fk.referred_table.name != "users":
                continue
            if (fk.ondelete or "NO ACTION").upper() in ("NO ACTION", "RESTRICT"):
                found.add((table.name, tuple(c.name for c in fk.columns)))
    return found


def test_every_blocking_foreign_key_onto_users_is_accounted_for():
    assert _blocking_fks() == set(HANDLED)


def _live_supabase(monkeypatch) -> list:
    """The Supabase branch really reachable, every call recorded: a refusal
    must come before any of them."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    calls = []

    class _Resp:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"id": "some-auth-subject", "users": []}

    def _make(name):
        def _call(*args, **kwargs):
            calls.append(name)
            return _Resp()
        return _call

    for name in ("get", "post", "put", "delete"):
        monkeypatch.setattr(httpx, name, _make(name))
    return calls


def test_a_person_who_set_up_a_team_and_added_a_member_is_deleted_not_500(client, db_session, seeded):
    org, users = seeded["org"], seeded["users"]
    creator, member = users["steward"], users["lite"]
    team = Team(org_id=org.id, kind="team", name="Billing", ceiling="staff", created_by_id=creator.id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(org_id=org.id, team_id=team.id, user_id=member.id, team_kind="team",
                              added_by_id=creator.id))
    db_session.commit()
    team_id, creator_id, member_id = team.id, creator.id, member.id

    r = client.delete(f"/users/{creator_id}", headers=OWNER)
    assert r.status_code == 204, r.text
    db_session.expire_all()
    assert db_session.get(User, creator_id) is None
    assert db_session.get(Team, team_id).created_by_id is None
    assert db_session.get(TeamMember, (team_id, member_id)).added_by_id is None


def test_a_team_member_is_deleted_and_their_membership_goes(client, db_session, seeded):
    org, users = seeded["org"], seeded["users"]
    team = Team(org_id=org.id, kind="team", name="Front desk", ceiling="staff", created_by_id=users["owner"].id)
    db_session.add(team)
    db_session.flush()
    db_session.add(TeamMember(org_id=org.id, team_id=team.id, user_id=users["staff"].id, team_kind="team"))
    db_session.commit()
    staff_id, team_id = users["staff"].id, team.id

    assert client.delete(f"/users/{staff_id}", headers=OWNER).status_code == 204
    db_session.expire_all()
    assert db_session.get(TeamMember, (team_id, staff_id)) is None


def test_own_clinics_held_ticket_is_released_not_500(client, db_session, seeded):
    org, staff = seeded["org"], seeded["users"]["staff"]
    t = SupportTicket(org_id=org.id, user_id=seeded["users"]["lite"].id, category="data_problem",
                      subject="Fax bounces", assignee_id=staff.id, status="in_progress")
    db_session.add(t)
    db_session.commit()
    tid = t.id

    assert client.delete(f"/users/{staff.id}", headers=OWNER).status_code == 204
    db_session.expire_all()
    assert db_session.get(SupportTicket, tid).assignee_id is None


def test_a_ticket_held_in_another_clinic_refuses_409_before_any_supabase_call(
        client, db_session, seeded, tenant_pair, monkeypatch):
    # The scan seed's shape: an Org A account named as the holder of an Org B
    # ticket. Before this fix: ForeignKeyViolation, 500.
    lite = seeded["users"]["lite"]
    lite.auth_subject = "lite-auth-subject"
    org_b_owner = db_session.query(User).filter(User.username == "b-owner").one()
    t = SupportTicket(org_id=org_b_owner.org_id, user_id=org_b_owner.id, category="data_problem",
                      subject="Other clinic", assignee_id=lite.id, status="in_progress")
    db_session.add(t)
    db_session.commit()
    lite_id, tid = lite.id, t.id
    calls = _live_supabase(monkeypatch)

    r = client.delete(f"/users/{lite_id}", headers=OWNER)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == users_module.HELD_ELSEWHERE_DELETE
    assert calls == []
    db_session.expire_all()
    assert db_session.get(User, lite_id) is not None
    assert db_session.get(SupportTicket, tid).assignee_id == lite_id  # nothing moved


def test_the_refusal_names_no_other_clinic(client, db_session, seeded, tenant_pair):
    text = users_module.HELD_ELSEWHERE_DELETE
    assert "Second Tenant" not in text and "second-tenant" not in text
    assert text.endswith(".") and "500" not in text


@pytest.mark.parametrize("detail_name", ["HELD_ELSEWHERE_DELETE"])
def test_delete_refusals_are_plain_sentences(detail_name):
    text = getattr(users_module, detail_name)
    assert text[0].isupper() and text.endswith(".")
    assert "_" not in text
