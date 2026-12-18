"""Teams and the acting role.

A person keeps one granted role (`users.role`). Two values are derived on
every request and never stored or cached:

    acting_role(user)     = user.role, unchanged   for a support-identity row
                          = Master                 if user.role is owner
                          = lower of (user.role, highest ceiling among the
                            user's active teams of kind team or all_staff)
                          = Lite                   if on no such team

    team_role(user, team) = none                   for a support-identity row
                          = Master                 if user.role is owner
                          = lower of (user.role, team.ceiling)
                                                   for a member of the active team
                          = none                   otherwise (the triage row included)

**One chokepoint.** `role_at_least` and `people_acting_at_least` are the
only role comparisons outside `app/auth.py`; `tests/test_no_stray_rank_reads.py`
fails the build on any other. `require_role` calls `role_at_least`.

**Clinics not yet on teams.** A clinic that has no team of kind `team` or
`all_staff` at all -- one the teams migration never reached, and every
organization the test suite builds by hand -- is "not yet on teams": its
people act at their granted role there. All staff is never deleted, so a
clinic that has one leaves this state once and never returns. Without it every test fixture
that builds a clinic by hand would act as Lite. `clinic_uses_teams` is the
one switch; deleting its call in `acting_role` makes every person on no team
act as Lite.

Every roster here reads `clinic_people` (app/clinic_people.py): a
support-identity row is never a worker, never counted, never listed.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from .clinic_people import clinic_people
from .models import ROLE_LABELS, Role, Team, TeamMember, User

# Comparison order only. The one copy outside `app/auth.py`, which this module
# is allowed to hold (see "One chokepoint" in the module docstring).
_RANK = {Role.lite: 0, Role.staff: 1, Role.steward: 2, Role.owner: 3}
_BY_RANK = {v: k for k, v in _RANK.items()}

# The ceilings a team may carry (Master is never a ceiling, so a clinic can
# never lock itself out of its own setup).
CEILING_ROLES = {"lite": Role.lite, "staff": Role.staff, "steward": Role.steward}

WORKING_KINDS = ("team", "all_staff")


def _role(value) -> Role:
    return value if isinstance(value, Role) else Role(str(value))


def rank(value) -> int:
    return _RANK[_role(value)]


def rank_at_least(role, floor) -> bool:
    """A pure comparison of two given role values. Used where a caller
    already holds the acting role (or, for a helper, whatever role it was
    handed); never a substitute for `role_at_least`,
    which is what derives the acting role from a person."""
    return rank(role) >= rank(floor)


def lower(a, b) -> Role:
    return _BY_RANK[min(rank(a), rank(b))]


def label(role) -> str:
    return ROLE_LABELS[_role(role).value]


def is_master(user: User) -> bool:
    """A clinic Master (granted `Role.owner`), never capped. The one place
    ticket code asks it."""
    if user is None:
        return False
    return _role(user.role) == Role.owner


def master_clause(org_id: str):
    """The SQL form of `is_master` for a query over `users`: a Master of
    `org_id` (`Role.owner`). Keep word for word with
    `is_master` above."""
    return and_(
        User.org_id == org_id,
        User.role == Role.owner,
    )


def clinic_uses_teams(db: Session, org_id: str) -> bool:
    """Whether this clinic has ever had a team of kind team or all_staff,
    archived or not. See the module docstring."""
    return db.query(Team.id).filter(
        Team.org_id == org_id, Team.kind.in_(WORKING_KINDS),
    ).first() is not None


def _active_memberships(db: Session, user: User):
    """(team, member row) for every active team of kind team/all_staff the
    person is on, in their own clinic."""
    return (
        db.query(Team, TeamMember)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .filter(
            TeamMember.user_id == user.id,
            Team.org_id == user.org_id,
            Team.archived_at.is_(None),
            Team.kind.in_(WORKING_KINDS),
        )
        .order_by(Team.id)
        .all()
    )


def acting_role(db: Session, user: User) -> Role:
    role = _role(user.role)
    if role == Role.owner:
        return Role.owner
    # One query per request: every working team of the clinic, with the
    # person's membership row when they have one. No row at all means the
    # clinic is not on teams yet (see the module docstring).
    rows = (
        db.query(Team.ceiling, Team.archived_at, TeamMember.user_id)
        .outerjoin(TeamMember, (TeamMember.team_id == Team.id) & (TeamMember.user_id == user.id))
        .filter(Team.org_id == user.org_id, Team.kind.in_(WORKING_KINDS))
        .all()
    )
    if not rows:
        return role
    ceilings = [CEILING_ROLES[c] for c, archived, member in rows
                if member is not None and archived is None and c in CEILING_ROLES]
    if not ceilings:
        return Role.lite
    best = max(ceilings, key=rank)
    return lower(role, best)


def team_role(db: Session, user: User, team: Team) -> Role | None:
    if team is None:
        return None
    role = _role(user.role)
    if team.org_id != user.org_id:
        return None
    if role == Role.owner:
        return Role.owner
    if team.kind not in WORKING_KINDS or team.archived_at is not None:
        return None
    member = db.get(TeamMember, (team.id, user.id))
    if member is None or team.ceiling not in CEILING_ROLES:
        return None
    return lower(role, CEILING_ROLES[team.ceiling])


def role_at_least(db: Session, user: User, role: Role) -> bool:
    """The chokepoint: does this person act at `role` or above? A ceiling
    never raises, so a granted role below `role` is refused without a query,
    and Lite is everyone's floor."""
    if _role(role) == Role.lite:
        return True
    if rank(user.role) < rank(role):
        return False
    return rank(acting_role(db, user)) >= rank(role)


def people_acting_at_least(db: Session, org_id: str, role: Role, *, include_disabled: bool = False) -> list[User]:
    """The set form of `role_at_least`, built on `clinic_people` (so never the
    support identity). Enabled accounts only unless asked, since every caller
    is a recipient list."""
    q = clinic_people(db, org_id)
    if not include_disabled:
        q = q.filter(User.disabled_at.is_(None))
    people = q.order_by(User.id).all()
    if not people:
        return []
    floor = rank(role)
    if floor <= rank(Role.lite):
        return people
    uses_teams = clinic_uses_teams(db, org_id)
    best: dict[str, int] = {}
    rows = (
        db.query(TeamMember.user_id, Team.ceiling)
        .join(Team, Team.id == TeamMember.team_id)
        .filter(Team.org_id == org_id, Team.archived_at.is_(None), Team.kind.in_(WORKING_KINDS))
        .all()
    )
    for user_id, ceiling in rows:
        if ceiling in CEILING_ROLES:
            best[user_id] = max(best.get(user_id, 0), rank(CEILING_ROLES[ceiling]))
    out = []
    for person in people:
        granted = rank(person.role)
        if granted >= rank(Role.owner):
            acting = granted
        elif person.id in best:
            acting = min(granted, best[person.id])
        else:
            acting = granted if not uses_teams else rank(Role.lite)
        if acting >= floor:
            out.append(person)
    return out


def refusal_message(db: Session, user: User, needed: Role) -> str:
    """"Needs Advanced. You act as Basic because your teams go up to Basic.
    Ask a Master." When nothing caps the person, the plain wording
    stays."""
    granted = _role(user.role)
    acting = acting_role(db, user)
    if rank(acting) >= rank(granted):
        return (f"Needs {label(needed)}. Your account is {label(granted)}. "
                "Ask a Master user if you need it.")
    if not any(True for _ in _active_memberships(db, user)):
        return (f"Needs {label(needed)}. You act as Lite because you are on no team. "
                "Ask a Master.")
    return (f"Needs {label(needed)}. You act as {label(acting)} because your teams go up to "
            f"{label(acting)}. Ask a Master.")


# --- queues -------------------------------------------------------------------


def is_active_queue(team: Team | None) -> bool:
    if team is None:
        return False
    if team.kind == "master_triage":
        return True
    return team.kind in WORKING_KINDS and team.archived_at is None


def queue_workers(db: Session, team: Team) -> list[User]:
    """Who can work this queue right now: for Master triage every enabled
    Master; for a team every enabled member whose team role is Basic or
    above (a Master member included). Never the support identity."""
    if team is None:
        return []
    if team.kind == "master_triage":
        return people_acting_at_least(db, team.org_id, Role.owner)
    if not is_active_queue(team) or team.ceiling not in ("staff", "steward"):
        return []
    # One statement: the member rows joined to the people, rather than the
    # member ids first and the people second.
    people = (
        clinic_people(db, team.org_id)
        .join(TeamMember, TeamMember.user_id == User.id)
        .filter(TeamMember.team_id == team.id, User.disabled_at.is_(None))
        .order_by(User.id)
        .all()
    )
    return [p for p in people if rank(p.role) >= rank(Role.staff)]


def can_work_tickets(db: Session, team: Team | None, preloaded: ClinicTeams | None = None) -> bool:
    """Master triage always; an active team of kind team or all_staff
    with ceiling Basic or Advanced and at least one enabled member whose
    team role is Basic or above. With `preloaded` (a `ClinicTeams` holding
    this team) it reads that and runs no query."""
    if team is None:
        return False
    if team.kind == "master_triage":
        return True
    if preloaded is not None:
        return bool(preloaded.queue_workers(team))
    return bool(queue_workers(db, team))


def queue_leads(db: Session, team: Team) -> list[User]:
    """The team's working leads (enabled, still Basic or above there)."""
    if team is None or team.kind == "master_triage":
        return []
    lead_ids = [m.user_id for m in db.query(TeamMember).filter(
        TeamMember.team_id == team.id, TeamMember.is_lead.is_(True)).all()]
    if not lead_ids:
        return []
    workers = queue_workers(db, team)
    return [w for w in workers if w.id in set(lead_ids)]


def is_worker(db: Session, user: User, team: Team | None) -> bool:
    """Whether `user` works this queue: enabled, and team role Basic or above
    (every enabled Master works Master triage and every queue)."""
    if team is None or user.disabled_at is not None:
        return False
    tr = team_role(db, user, team)
    if team.kind == "master_triage":
        return tr == Role.owner
    return tr is not None and rank(tr) >= rank(Role.staff)


def teams_of(db: Session, user: User) -> list[tuple[Team, TeamMember]]:
    """The person's active teams (kind team or all_staff), for /me."""
    return list(_active_memberships(db, user))


def bulk_acting_roles(db: Session, org_id: str, user_ids: Iterable[str]) -> dict[str, Role]:
    """acting_role for several people of one clinic in two queries."""
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        return {}
    people = clinic_people(db, org_id).filter(User.id.in_(ids)).all()
    uses_teams = clinic_uses_teams(db, org_id)
    best: dict[str, int] = {}
    for user_id, ceiling in (
        db.query(TeamMember.user_id, Team.ceiling)
        .join(Team, Team.id == TeamMember.team_id)
        .filter(TeamMember.user_id.in_(ids), Team.org_id == org_id,
                Team.archived_at.is_(None), Team.kind.in_(WORKING_KINDS))
        .all()
    ):
        if ceiling in CEILING_ROLES:
            best[user_id] = max(best.get(user_id, 0), rank(CEILING_ROLES[ceiling]))
    out: dict[str, Role] = {}
    for p in people:
        granted = rank(p.role)
        if granted >= rank(Role.owner):
            out[p.id] = Role.owner
        elif p.id in best:
            out[p.id] = _BY_RANK[min(granted, best[p.id])]
        else:
            out[p.id] = _role(p.role) if not uses_teams else Role.lite
    return out


# --- one clinic's teams, loaded once -----------------------------------------------
#
# Asking the per-team questions above team by team costs about eight
# statements a team (members, people, ceilings, `clinic_uses_teams`, the
# open-ticket count), over 150 for a clinic of twenty, each one a round trip
# to the database. `ClinicTeams` loads what those
# questions read in two statements for any number of teams and answers them
# from memory, with the same rules, word for word, as `team_role`,
# `is_worker`, `queue_workers` and `bulk_acting_roles`
# (tests/test_teams_me_statements_and_key_cache.py compares the output byte for byte).


def team_role_of_member(person: User, team: Team) -> Role | None:
    """`team_role` for a person already known to have a member row on
    `team`: the same rules without the member lookup."""
    if team is None:
        return None
    role = _role(person.role)
    if team.org_id != person.org_id:
        return None
    if role == Role.owner:
        return Role.owner
    if team.kind not in WORKING_KINDS or team.archived_at is not None:
        return None
    if team.ceiling not in CEILING_ROLES:
        return None
    return lower(role, CEILING_ROLES[team.ceiling])


def is_worker_member(person: User, team: Team) -> bool:
    """`is_worker` for a person already known to have a member row on `team`."""
    if team is None or person.disabled_at is not None:
        return False
    tr = team_role_of_member(person, team)
    if team.kind == "master_triage":
        return tr == Role.owner
    return tr is not None and rank(tr) >= rank(Role.staff)


class ClinicTeams:
    """The member rows of `teams` and the clinic people on them, loaded in two
    statements whatever the number of teams.

    `all_teams` says `teams` is every team of the clinic, archived ones
    included (the Master's `GET /teams`); only then can `acting_roles`
    answer, since a person's acting role reads every active team they are on.
    """

    def __init__(self, org_id: str, teams: list[Team], members: list[TeamMember],
                 people: dict[str, User], all_teams: bool):
        self.org_id = org_id
        self.teams = list(teams)
        self.all_teams = all_teams
        self.people = people
        self.members: dict[str, list[TeamMember]] = {t.id: [] for t in self.teams}
        for m in members:
            self.members.setdefault(m.team_id, []).append(m)

    @classmethod
    def load(cls, db: Session, org_id: str, teams: list[Team], *, all_teams: bool = False) -> ClinicTeams:
        team_ids = [t.id for t in teams]
        if not team_ids:
            return cls(org_id, [], [], {}, all_teams)
        members = db.query(TeamMember).filter(TeamMember.team_id.in_(team_ids)).all()
        people: dict[str, User] = {}
        if members:
            on_these_teams = select(TeamMember.user_id).where(TeamMember.team_id.in_(team_ids))
            people = {p.id: p for p in clinic_people(db, org_id).filter(User.id.in_(on_these_teams)).all()}
        return cls(org_id, teams, members, people, all_teams)

    def member_rows(self, team: Team) -> list[TeamMember]:
        return self.members.get(team.id, [])

    def queue_workers(self, team: Team) -> list[User]:
        """`queue_workers` from the loaded rows."""
        if team is None:
            return []
        if team.kind == "master_triage":
            raise ValueError("Master triage's workers are the clinic's Masters; ask queue_workers(db, team)")
        if not is_active_queue(team) or team.ceiling not in ("staff", "steward"):
            return []
        people = [self.people[m.user_id] for m in self.member_rows(team) if m.user_id in self.people]
        return sorted((p for p in people if p.disabled_at is None and rank(p.role) >= rank(Role.staff)),
                      key=lambda p: p.id)

    def acting_roles(self, user_ids: Iterable[str]) -> dict[str, Role]:
        """`bulk_acting_roles` from the loaded rows (needs `all_teams`)."""
        if not self.all_teams:
            raise ValueError("acting_roles needs every team of the clinic loaded")
        ids = list(dict.fromkeys(user_ids))
        uses_teams = any(t.kind in WORKING_KINDS for t in self.teams)
        best: dict[str, int] = {}
        for t in self.teams:
            if t.archived_at is not None or t.kind not in WORKING_KINDS or t.ceiling not in CEILING_ROLES:
                continue
            for m in self.member_rows(t):
                best[m.user_id] = max(best.get(m.user_id, 0), rank(CEILING_ROLES[t.ceiling]))
        out: dict[str, Role] = {}
        for uid in ids:
            p = self.people.get(uid)
            if p is None:
                continue
            granted = rank(p.role)
            if granted >= rank(Role.owner):
                out[uid] = Role.owner
            elif uid in best:
                out[uid] = _BY_RANK[min(granted, best[uid])]
            else:
                out[uid] = _role(p.role) if not uses_teams else Role.lite
        return out
