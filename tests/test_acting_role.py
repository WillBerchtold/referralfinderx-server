"""The acting role, as a table.

acting_role(user)     = user.role for an owner-account principal (read mode,
                        maintenance); Master if user.role is owner; the lower
                        of the granted role and the highest ceiling among the
                        user's active teams of kind team or all_staff; Lite if
                        on no such team.
team_role(user, team) = none for either owner-account principal; Master for a
                        Master (the triage row included); the lower of role
                        and ceiling for a member of the active team; none
                        otherwise, and for any non-Master on the triage row.
"""
import itertools

import pytest

from app import teams_access
from app.models import Role, User

from ._teams_helpers import add_member, clinic, headers, make_org, make_team, make_user, triage

ROLES = [Role.lite, Role.staff, Role.steward, Role.owner]
CEILINGS = ["lite", "staff", "steward"]
RANK = {Role.lite: 0, Role.staff: 1, Role.steward: 2, Role.owner: 3}
C2R = {"lite": Role.lite, "staff": Role.staff, "steward": Role.steward}


def _expected(role, ceilings):
    if role == Role.owner:
        return Role.owner
    if not ceilings:
        return Role.lite
    best = max((C2R[c] for c in ceilings), key=RANK.get)
    return min(role, best, key=RANK.get)


@pytest.fixture()
def structured(db_session):
    org = make_org(db_session)
    triage(db_session, org)
    make_team(db_session, org, "Somebody else's team", "steward")  # the clinic is on teams
    db_session.commit()
    return org


def _team_sets():
    yield ()
    for c in CEILINGS:
        yield (c,)
    for pair in itertools.combinations(CEILINGS, 2):
        yield pair
    yield tuple(CEILINGS)


def test_acting_role_table(db_session, structured):
    """Every granted role against no team, one team, several teams at every
    ceiling gives the table's result (one database, every combination --
    a fresh schema per case would cost the suite a minute)."""
    for role in ROLES:
        for ceilings in _team_sets():
            person = make_user(db_session, structured, role)
            teams = []
            for c in ceilings:
                team = make_team(db_session, structured, None, c)
                add_member(db_session, team, person)
                teams.append(team)
            db_session.commit()
            assert teams_access.acting_role(db_session, person) == _expected(role, ceilings), (role, ceilings)
            for team in teams:
                tr = teams_access.team_role(db_session, person, team)
                want = Role.owner if role == Role.owner else min(role, C2R[team.ceiling], key=RANK.get)
                assert tr == want, (role, ceilings, team.ceiling)


def test_a_ceiling_never_raises(db_session, structured):
    person = make_user(db_session, structured, "lite")
    add_member(db_session, make_team(db_session, structured, None, "steward"), person)
    db_session.commit()
    assert teams_access.acting_role(db_session, person) == Role.lite


def test_master_is_never_capped(db_session, structured):
    master = make_user(db_session, structured, "owner")
    add_member(db_session, make_team(db_session, structured, None, "lite"), master)
    db_session.commit()
    assert teams_access.acting_role(db_session, master) == Role.owner
    assert teams_access.role_at_least(db_session, master, Role.owner)


def test_no_team_is_lite(db_session, structured):
    person = make_user(db_session, structured, "steward")
    db_session.commit()
    assert teams_access.acting_role(db_session, person) == Role.lite
    assert not teams_access.role_at_least(db_session, person, Role.staff)


def test_an_archived_team_counts_for_nothing(db_session, structured):
    person = make_user(db_session, structured, "steward")
    team = make_team(db_session, structured, None, "steward")
    add_member(db_session, team, person)
    from datetime import datetime, timezone
    team.archived_at = datetime.now(timezone.utc)
    db_session.commit()
    assert teams_access.acting_role(db_session, person) == Role.lite


def test_triage_is_never_a_team_role_for_a_non_master(db_session, structured):
    tri = triage(db_session, structured)
    for role in (Role.lite, Role.staff, Role.steward):
        person = make_user(db_session, structured, role)
        assert teams_access.team_role(db_session, person, tri) is None
    master = make_user(db_session, structured, "owner")
    assert teams_access.team_role(db_session, master, tri) == Role.owner


def test_another_clinics_team_is_no_team_role(db_session, structured):
    other = make_org(db_session)
    team = make_team(db_session, other, None, "steward")
    person = make_user(db_session, structured, "steward")
    assert teams_access.team_role(db_session, person, team) is None


def test_the_contract_table_of_people(db_session):
    """The worked table of people: Ben, Ana, Luis, Rosa, Maureen."""
    c = clinic(db_session)
    assert teams_access.acting_role(db_session, c["ben"]) == Role.staff
    assert teams_access.acting_role(db_session, c["ana"]) == Role.steward
    assert teams_access.team_role(db_session, c["ana"], c["referrals"]) == Role.steward
    assert teams_access.team_role(db_session, c["ana"], c["site_a"]) == Role.staff
    assert teams_access.acting_role(db_session, c["luis"]) == Role.staff
    assert teams_access.acting_role(db_session, c["rosa"]) == Role.lite
    assert teams_access.acting_role(db_session, c["maureen"]) == Role.owner


# --- people_acting_at_least, the set form -----------------------------------------


def test_people_acting_at_least_matches_the_single_form(db_session):
    c = clinic(db_session)
    db_session.commit()
    for role in ROLES:
        got = {u.id for u in teams_access.people_acting_at_least(db_session, c["org"].id, role)}
        want = {u.id for u in db_session.query(User).filter(User.org_id == c["org"].id).all()
                if teams_access.role_at_least(db_session, u, role)}
        assert got == want, role


def test_people_acting_at_least_leaves_out_the_disabled(db_session):
    from datetime import datetime, timezone
    c = clinic(db_session)
    c["priya"].disabled_at = datetime.now(timezone.utc)
    db_session.commit()
    ids = {u.id for u in teams_access.people_acting_at_least(db_session, c["org"].id, Role.steward)}
    assert c["priya"].id not in ids


# --- the refusal names the cause, and /me carries it -------------------------------


def test_refusal_names_the_ceiling(db_session):
    c = clinic(db_session)
    msg = teams_access.refusal_message(db_session, c["ben"], Role.steward)
    assert msg == "Needs Advanced. You act as Basic because your teams go up to Basic. Ask a Master."


def test_refusal_for_no_team(db_session, structured):
    person = make_user(db_session, structured, "staff")
    db_session.commit()
    msg = teams_access.refusal_message(db_session, person, Role.staff)
    assert "You act as Lite because you are on no team" in msg


def test_refusal_uncapped_keeps_todays_words(db_session):
    c = clinic(db_session)
    msg = teams_access.refusal_message(db_session, c["dev"], Role.steward)
    assert msg == "Needs Advanced. Your account is Basic. Ask a Master user if you need it."


def test_me_carries_granted_and_acting_role_and_teams(client, db_session):
    c = clinic(db_session)
    body = client.get("/me", headers=headers(c["ana"])).json()
    assert body["role"] == "steward"
    assert body["acting_role"] == "steward"
    by_name = {t["name"]: t for t in body["teams"]}
    assert set(by_name) == {"Referrals", "Site A front desk"}
    assert by_name["Referrals"]["team_role"] == "steward"
    assert by_name["Site A front desk"]["team_role"] == "staff"
    assert by_name["Referrals"]["has_queue"] is True
    ben = client.get("/me", headers=headers(c["ben"])).json()
    assert (ben["role"], ben["acting_role"]) == ("steward", "staff")
    rosa = client.get("/me", headers=headers(c["rosa"])).json()
    assert rosa["teams"][0]["has_queue"] is False


def test_a_clinic_not_on_teams_keeps_granted_roles(db_session):
    """A clinic with no team of kind team or all_staff at all acts at granted
    roles (see the teams_access docstring)."""
    org = make_org(db_session)
    person = make_user(db_session, org, "steward")
    triage(db_session, org)  # a triage row alone does not put a clinic on teams
    db_session.commit()
    assert teams_access.acting_role(db_session, person) == Role.steward
    make_team(db_session, org, None, "staff")
    db_session.commit()
    assert teams_access.acting_role(db_session, person) == Role.lite
