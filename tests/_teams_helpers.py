"""Shared builders for the tickets-teams tests. Every name
here is synthetic; no health center is ever named."""
from __future__ import annotations

import itertools
from datetime import datetime, timezone

from app import ticket_flow
from app.models import Organization, Role, Team, TeamMember, TicketRoute, User

_seq = itertools.count(1)


def now():
    return datetime.now(timezone.utc)


def make_org(db, name: str | None = None) -> Organization:
    n = next(_seq)
    org = Organization(name=name or f"Synthetic Clinic {n}", slug=f"synthetic-clinic-{n}")
    db.add(org)
    db.flush()
    return org


def make_user(db, org, role, username: str | None = None, display_name: str | None = None, **kw) -> User:
    n = next(_seq)
    username = username or f"person{n}"
    email = f"{username}@synthetic-{n}.example.org"
    user = User(org_id=org.id, username=username, email=email, auth_email=email, role=Role(role),
                display_name=display_name if display_name is not None else f"Person {n}", **kw)
    db.add(user)
    db.flush()
    return user


def make_team(db, org, name: str | None = None, ceiling: str = "staff", kind: str = "team") -> Team:
    n = next(_seq)
    team = Team(org_id=org.id, kind=kind, name=name if name is not None else f"Team {n}",
                description="", ceiling=None if kind == "master_triage" else ceiling,
                created_at=now(), updated_at=now())
    db.add(team)
    db.flush()
    return team


def add_member(db, team, user, lead: bool = False) -> TeamMember:
    row = TeamMember(org_id=team.org_id, team_id=team.id, user_id=user.id, team_kind=team.kind,
                     is_lead=lead, added_at=now())
    db.add(row)
    db.flush()
    return row


def set_route(db, org, category: str, team) -> TicketRoute:
    row = db.get(TicketRoute, (org.id, category))
    if row is None:
        row = TicketRoute(org_id=org.id, category=category, team_id=team.id, updated_at=now())
        db.add(row)
    else:
        row.team_id = team.id
    db.flush()
    return row


def triage(db, org) -> Team:
    return ticket_flow.ensure_clinic_structure(db, org.id)


def headers(user) -> dict:
    return {"X-Dev-User-Email": user.email}


def clinic(db, name: str | None = None) -> dict:
    """A clinic on teams: Master triage; Referrals (Advanced) with Priya
    (Advanced, lead) and Dev (Basic); Prior auth (Basic) with Luis (Basic);
    Site B front desk (Lite) with Rosa (Lite); Maureen (Master), a second
    Master, and an Advanced person, Ben, whose only team goes up to Basic.
    `data_problem` and `question` route to Referrals, `prior_auth` to
    Prior auth."""
    org = make_org(db, name)
    tri = triage(db, org)
    referrals = make_team(db, org, "Referrals", "steward")
    prior_auth = make_team(db, org, "Prior auth", "staff")
    front = make_team(db, org, "Site B front desk", "lite")
    site_a = make_team(db, org, "Site A front desk", "staff")
    people = {
        "maureen": make_user(db, org, "owner", display_name="Maureen"),
        "mia": make_user(db, org, "owner", display_name="Mia"),
        "priya": make_user(db, org, "steward", display_name="Priya"),
        "dev": make_user(db, org, "staff", display_name="Dev"),
        "luis": make_user(db, org, "staff", display_name="Luis"),
        "rosa": make_user(db, org, "lite", display_name="Rosa"),
        "ben": make_user(db, org, "steward", display_name="Ben"),
        "ana": make_user(db, org, "steward", display_name="Ana"),
    }
    add_member(db, referrals, people["priya"], lead=True)
    add_member(db, referrals, people["dev"])
    add_member(db, prior_auth, people["luis"])
    add_member(db, front, people["rosa"])
    add_member(db, site_a, people["ben"])
    add_member(db, referrals, people["ana"])
    add_member(db, site_a, people["ana"])
    set_route(db, org, "data_problem", referrals)
    set_route(db, org, "question", referrals)
    set_route(db, org, "prior_auth", prior_auth)
    db.commit()
    return {"org": org, "triage": tri, "referrals": referrals, "prior_auth": prior_auth,
            "front": front, "site_a": site_a, **people}
