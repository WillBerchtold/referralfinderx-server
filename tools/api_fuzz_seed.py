"""
Builds the throwaway Postgres database the fuzz run attacks, and prints nothing secret.

Schemathesis reads the app's own openapi.json and sends unexpected input to
every route; the CI job fails on any 500. Postgres, not SQLite, because a
whole bug class (GET /offices?offset=2**63 -> Postgres 22003 -> 500) exists
only on Postgres.

What it builds: the schema, by the same revisions a new installation runs
(`app.migrations.upgrade`, what `python -m app.admin db upgrade` does), so the
API's own start-up check (`app.migrations.check_at_head`) passes on it.

What it seeds: the test suite's own two-tenant shape (tests/conftest.py,
`tenant_pair` + `_seed_tenant`), so every route has rows to find in either
organization. Each account gets a fixed `auth_subject` (sha256 of its email,
the same rule mint_token below uses), so a minted token resolves to it.

Refuses anything but a local Postgres (db_url_guard.LOCAL_POSTGRES).

    DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/rfx_fuzz python tools/api_fuzz_seed.py seed
    DATABASE_URL=... python tools/api_fuzz_seed.py reset     (the seeded accounts back as seeded)
    SUPABASE_JWT_SECRET=... python tools/api_fuzz_seed.py token owner@example.org
"""
import hashlib
import uuid
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def fixed_sub(email: str) -> str:
    return hashlib.sha256(email.lower().encode()).hexdigest()[:32]


def fixed_user_id(email: str) -> str:
    """A seeded account's row id, fixed so an account removed by one pass comes back as the same row (and the same
    id in every list the next pass reads)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "rfx-fuzz:" + email.lower()))


def reach_rows(db, org, users) -> None:
    """Rows at the identifiers Schemathesis's coverage phase sends first, so the routes that answered only 404 for want
    of a row reach their code (the row named here is the one each `seed gap` route needs).

    Integer ids are 0: the coverage phase sends 0 to every integer path parameter, and a sequence never hands out 0,
    so a row the API creates during the run cannot collide with these. String ids are "0", its first string.
    """
    from app.models import (DirectoryGroup, Facility, InsurancePlan, Office, Provider, Snapshot, Specialty,
                            Subspecialty)
    from app.snapshots import build_snapshot_payload

    # reach: GET /directory/groups/{group_id}, /directory/places/{facility_id}, /directory/people/{provider_id}
    db.add(DirectoryGroup(id=0, org_id=org.id, name="Synthetic Reach Group"))
    db.add(Facility(id=0, org_id=org.id, group_id=0, name="Synthetic Reach Place"))
    db.add(Provider(id=0, org_id=org.id, full_name="Synthetic Reach Person"))
    # reach: GET /snapshots/{snapshot_id}, POST /snapshots/{snapshot_id}/restore
    db.flush()
    db.add(Snapshot(id="0", org_id=org.id, action="reach_row", description="reach row",
                    payload=build_snapshot_payload(db, org.id), created_by=users["owner"].id))
    # reach: DELETE /specialties/{value}, PATCH /specialties/rename, PATCH /subspecialties/rename
    specialty = Specialty(org_id=org.id, name="0")
    db.add(specialty)
    db.flush()
    db.add(Subspecialty(org_id=org.id, name="0", specialty_id=specialty.id))
    # reach: PATCH /catalog/insurance-plans/{plan_id}, at the id the coverage phase sends first
    db.add(InsurancePlan(id=0, org_id=org.id, name="Synthetic Reach Plan"))
    db.flush()
    # reach: PATCH and DELETE /catalog/areas/{area_id} (steward and above), at the id the coverage phase sends first
    area_rows(db, org, region_id=0)
    # reach: GET /offices/points: the map switched on and a point on each office, so the pins
    # answer 2xx and are fuzzed past the switch (the other organization keeps the map off: its 404).
    org.map_view = True
    for i, each in enumerate(db.query(Office).filter(Office.org_id == org.id).order_by(Office.id)):
        each.lat, each.lon = round(41.80 + i * 0.001, 6), round(-71.40 - i * 0.001, 6)
    db.flush()


AREA_NAME = "Synthetic Reach Area"


def area_rows(db, org, region_id=None) -> None:
    """One area of the organization holding one filed town, so GET, PATCH and DELETE /catalog/areas/{area_id} reach a
    2xx for the Master account (an area holds only towns with a geoid, and towns.geoid points at geo_towns, which the fuzz
    database does not load: the first town of the vendored reference goes in with its county). `region_id` fixes the
    area's id (0, the integer the coverage phase sends first); the rows are found before they are made, so a pass
    that deleted the area gets it back."""
    from app import geo_reference
    from app.models import GeoCounty, GeoTown, Region, RegionTown, Town

    ref = geo_reference.reference()
    geoid = sorted(ref.towns)[0]
    row = ref.towns[geoid]
    county = ref.counties[row["county_id"]]
    if db.get(GeoCounty, county["id"]) is None:
        db.add(GeoCounty(id=county["id"], state=county["state"], name=county["name"]))
        db.flush()
    if db.get(GeoTown, geoid) is None:
        db.add(GeoTown(geoid=geoid, state=row["state"], name=row["name"], display=row["display"],
                       label=row["label"], kind=row["kind"], county_id=row["county_id"]))
        db.flush()
    town = db.query(Town).filter(Town.org_id == org.id, Town.geoid == geoid).first()
    if town is None:
        town = Town(org_id=org.id, name=row["name"], state=row["state"], county=county["name"], geoid=geoid,
                    is_active=True)
        db.add(town)
        db.flush()
    area = db.get(Region, region_id) if region_id is not None else \
        db.query(Region).filter(Region.org_id == org.id, Region.name == AREA_NAME).first()
    if area is None:
        area = Region(org_id=org.id, name=AREA_NAME, is_active=True)
        if region_id is not None:
            area.id = region_id
        db.add(area)
    area.is_active = True
    db.flush()
    if db.get(RegionTown, (area.id, town.id)) is None:
        db.add(RegionTown(org_id=org.id, region_id=area.id, town_id=town.id))
    db.flush()


TRIAGE_ID = "0"  # the id the coverage phase sends first, so a move's body names a real queue without a link
REACH_TICKET_ID = "0"


def reach_ticket_ids() -> tuple:
    """The ticket ids the coverage phase sends to the ticket routes: "0", its first string, and the Master account's
    sign-in subject, a string it captures from that account's own responses and sends as `ticket_id` (without a row
    there, most of its move requests answer 404)."""
    return (REACH_TICKET_ID, fixed_sub("owner@example.org"))
REACH_TEAM_NAME = "Synthetic Reach Team"


def fixed_team_id(org_key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rfx-fuzz:team:{org_key}"))


def queue_rows(db, org, users) -> None:
    """Before each pass (reset): organization A's two ticket queues, as seeded, so POST /tickets/{ticket_id}/move has
    somewhere to send a ticket (app/ticket_flow.py `move`: an active target queue other than the ticket's own, one
    that can work tickets, and an advanced viewer, which the Master account is).

    - Master triage at id "0" (it can always work tickets and can never be archived, so no pass can take it away);
      an earlier triage row of the clinic is kept, whatever its id (one per clinic).
    - one working team of ceiling Advanced, holding the staff and steward accounts (Basic and above there, so it can
      work tickets). Their acting role is unchanged by it: the lower of their granted role and Advanced. Lite stays
      on no team, so nothing the lite account may do changes, and the Master account needs none.
    - the Master account's open tickets at reach_ticket_ids(), in the working team: with the coverage phase's first team id
      ("0", triage) they make a move that succeeds. Every account's pass_rows ticket, in no queue, can move to either queue.
    A pass may rename, archive or empty the team, change its ceiling, or move, resolve or reassign the ticket; this
    puts them back. GET /teams lists both queues and GET /tickets the tickets, for the stateful phase's links.
    """
    from app.models import SupportTicket, Team, TeamMember

    now = datetime.now(timezone.utc)
    triage = db.query(Team).filter(Team.org_id == org.id, Team.kind == "master_triage").first()
    if triage is None:
        db.add(Team(id=TRIAGE_ID, org_id=org.id, kind="master_triage", name="Master triage", description="",
                    ceiling=None, updated_at=now))
    team_id = fixed_team_id("a")
    # A team a pass made may have taken the name in the meantime; it keeps its row under a moved name.
    for other in db.query(Team).filter(Team.org_id == org.id, Team.id != team_id, Team.archived_at.is_(None),
                                       Team.name.ilike(REACH_TEAM_NAME)).all():
        other.name = f"moved-{other.id[:8]}"
    team = db.get(Team, team_id)
    if team is None:
        team = Team(id=team_id, org_id=org.id, kind="team")
        db.add(team)
    team.name, team.description, team.ceiling, team.archived_at, team.updated_at = \
        REACH_TEAM_NAME, "", "steward", None, now
    db.flush()
    db.query(TeamMember).filter(TeamMember.team_id == team_id).delete(synchronize_session=False)
    for role in ("staff", "steward"):
        db.add(TeamMember(org_id=org.id, team_id=team_id, user_id=users[role].id, team_kind="team",
                          is_lead=role == "steward", added_at=now))
    fields = dict(org_id=org.id, user_id=users["owner"].id, category="data_problem", subject="Synthetic reach ticket",
                  status="open", team_id=team_id, assignee_id=None, escalated_at=None, escalated_by_id=None,
                  resolved_at=None)
    for ticket_id in reach_ticket_ids():
        ticket = db.get(SupportTicket, ticket_id)
        if ticket is None:
            db.add(SupportTicket(id=ticket_id, **fields))
        else:
            for name, value in fields.items():
                setattr(ticket, name, value)
    db.flush()


def pass_rows(db, org) -> None:
    """Before each pass (reset): every seeded account of organization A gets one more undismissed notification and
    one more open ticket of its own. A pass dismisses, withdraws, resolves or (with the account) deletes these, so the
    next pass would otherwise find none, and whether it did would depend on the order the run reached them in.
    GET /notifications and GET /tickets link their ids to the dismiss and ticket routes. Then the two ticket
    queues and the Master account's tickets a move needs (queue_rows), and one office's closing day (closure_rows)."""
    from app.models import Notification, SupportTicket, User

    users = {role: db.get(User, fixed_user_id(f"{role}@example.org")) for role in ("lite", "staff", "steward", "owner")}
    for user in users.values():
        db.add(Notification(user_id=user.id, type="change_request.approved", payload={"summary": "reach row"}))
        db.add(SupportTicket(org_id=org.id, user_id=user.id, category="data_problem",
                             subject="Synthetic reach ticket", status="open"))
    db.flush()
    area_rows(db, org, region_id=0)  # a pass may delete the area
    queue_rows(db, org, users)
    closure_rows(db, org, users)


def closure_rows(db, org, users) -> None:
    """Before each pass (reset): organization A's lowest-id open office holds a closing day 30 days ahead, so
    DELETE /offices/{office_id}/scheduled-closure (steward and above) has a row to cancel when the stateful phase
    sends that office's id from GET /offices. A pass that cancelled it gets it back; the office itself stays open."""
    from datetime import date
    from app.models import Office, OfficeScheduledClosure

    office = (db.query(Office).filter(Office.org_id == org.id, Office.is_closed.is_(False))
              .order_by(Office.id).first())
    if office is None or db.get(OfficeScheduledClosure, office.id) is not None:
        return
    db.add(OfficeScheduledClosure(office_id=office.id, org_id=org.id, effective_on=date.today() + timedelta(days=30),
                                  approved_by_id=users["owner"].id, approved_at=datetime.now(timezone.utc)))
    db.flush()


def seed() -> int:
    import db_url_guard

    url = os.environ.get("DATABASE_URL", "")
    if db_url_guard.classify_url(url) != db_url_guard.LOCAL_POSTGRES:
        raise SystemExit("Refusing: DATABASE_URL is not a local Postgres.")

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    # The test suite's two-tenant seed (tests/tenant_seed.py), plain functions over a session;
    # never tests/conftest.py, which sets AUTH_DEV_MODE.
    from tests.tenant_seed import _seed_tenant
    from app import migrations
    from app.models import Organization, Role, User

    engine = create_engine(url)
    for revision in migrations.upgrade(engine):
        print(f"--- {revision}", flush=True)
    db = sessionmaker(bind=engine)()
    try:
        orgs = {}
        for key, name, slug, domain in (("a", "Synthetic Community Health", "synthetic-community-health", "example.org"),
                                        ("b", "Second Tenant", "second-tenant", "second-tenant.test")):
            org = Organization(name=name, slug=slug)
            db.add(org)
            db.flush()
            users = {}
            for role in ("lite", "staff", "steward", "owner"):
                email = f"{role}@{domain}"
                users[role] = User(id=fixed_user_id(email), org_id=org.id, username=f"{key}-{role}", email=email,
                                   auth_email=email,
                                   auth_subject=fixed_sub(email), role=Role(role))
            db.add_all(users.values())
            db.flush()
            orgs[key] = (org, users)
        _seed_tenant(db, *orgs["a"], "ORGA-MARKER")
        _seed_tenant(db, *orgs["b"], "ORGB-MARKER")
        reach_rows(db, *orgs["a"])
        area_rows(db, orgs["b"][0])
        db.commit()
    finally:
        db.close()
        engine.dispose()
    print("seeded: 2 organizations, 8 accounts")
    return 0


SEEDED = [(key, role, f"{role}@{domain}") for key, domain in (("a", "example.org"), ("b", "second-tenant.test"))
          for role in ("lite", "staff", "steward", "owner")]


def reset_accounts() -> int:
    """Put the 8 seeded accounts back as seed() made them, before each account's pass.

    The Master account's pass runs first and may change any account in its clinic (role, disabled, expiry, the session
    cut-off) or remove it; without this the next pass is not the account it claims to be (the lite pass then reaches
    a different number of routes from run to run on one seed). A removed account is made again under
    its fixed id, and pass_rows() adds the rows a pass uses up.
    """
    import db_url_guard

    url = os.environ.get("DATABASE_URL", "")
    if db_url_guard.classify_url(url) != db_url_guard.LOCAL_POSTGRES:
        raise SystemExit("Refusing: DATABASE_URL is not a local Postgres.")
    from sqlalchemy import create_engine, or_
    from sqlalchemy.orm import sessionmaker
    from app.models import Organization, Role, User, TeamMember

    engine = create_engine(url)
    db = sessionmaker(bind=engine)()
    made = 0
    try:
        orgs = {"a": db.query(Organization).filter_by(slug="synthetic-community-health").one(),
                "b": db.query(Organization).filter_by(slug="second-tenant").one()}
        for key, role, email in SEEDED:
            sub, username = fixed_sub(email), f"{key}-{role}"
            user = db.get(User, fixed_user_id(email))
            # Another row may have taken the name, address or sign-in subject in the meantime (a Master's
            # POST or PATCH /users); it keeps its row under a moved name.
            others = db.query(User).filter(User.id != fixed_user_id(email), or_(
                User.username == username, User.email == email, User.auth_email == email, User.auth_subject == sub))
            for other in others.all():
                other.username = f"{other.username}-moved-{other.id[:8]}"
                other.email = other.auth_email = other.auth_subject = None
            db.flush()
            if user is None:
                user = User(id=fixed_user_id(email), org_id=orgs[key].id, username=username)
                db.add(user)
                made += 1
            user.org_id, user.username, user.email, user.auth_email, user.auth_subject = \
                orgs[key].id, username, email, email, sub
            user.role = Role(role)
            user.disabled_at = user.expires_at = user.sessions_valid_from = user.sessions_kept_session = None
            db.flush()
            # A team narrows what its members may do: every pass starts from no team, then pass_rows() puts the
            # staff and steward accounts back on organization A's one working team (queue_rows), at a ceiling that
            # leaves their acting role as granted.
            db.query(TeamMember).filter(TeamMember.user_id == user.id).delete(synchronize_session=False)
        pass_rows(db, orgs["a"])
        db.commit()
    finally:
        db.close()
        engine.dispose()
    print(f"accounts reset: {len(SEEDED)} ({made} made again)")
    return 0


def mint_token(email: str) -> int:
    import jwt

    secret = os.environ.get("SUPABASE_JWT_SECRET")
    if not secret:
        raise SystemExit("Refusing: SUPABASE_JWT_SECRET is not set.")
    now = datetime.now(timezone.utc)
    stamp = int(now.timestamp())
    # As a real Supabase user token: `session_id` and `amr` (password, then the second factor) too. The API refuses
    # a clinic token without them, which would leave every clinic route refused under the fuzz.
    claims = {"sub": fixed_sub(email), "email": email, "aud": "authenticated", "aal": "aal2",
              "iat": stamp, "exp": int((now + timedelta(hours=2)).timestamp()),
              "session_id": f"fuzz-{fixed_sub(email)}",
              "amr": [{"method": "totp", "timestamp": stamp}, {"method": "password", "timestamp": stamp}]}
    print(jwt.encode(claims, secret, algorithm="HS256"))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["seed"]:
        raise SystemExit(seed())
    if sys.argv[1:2] == ["reset"]:
        raise SystemExit(reset_accounts())
    if sys.argv[1:2] == ["token"] and len(sys.argv) == 3:
        raise SystemExit(mint_token(sys.argv[2]))
    raise SystemExit(__doc__)
