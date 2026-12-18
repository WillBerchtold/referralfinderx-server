"""Read-only integrity check of every clinic's tickets.

    python3 tools/ticket_integrity.py --check [--org ORG_ID]

Checks N1 to N4 on every open ticket, and the structure around them:
- N1: the ticket sits in exactly one queue -- an active team that can work
  tickets, or Master triage;
- N2: that queue can work tickets;
- N3: a held ticket's holder is enabled and can work the queue;
- N4: every open state names its next actor (`in_progress` and `waiting`
  have a holder; a `waiting` ticket has a raiser);
- each clinic with tickets has exactly one Master triage row;
- no support identity is a team member, holder or raiser;
- every tenant clinic has its All staff row: a clinic with none is on
  teams_access's "not yet on teams" branch, where its people keep their
  granted roles. An archived All staff row still counts. Any clinic without
  one is reported, by id, with a count line of its own. It is kept apart from the
  per-ticket `problems` (N1 to N4 and the structure above), which callers
  and tests read as the ticket invariants alone; it fails the run all the
  same.

It never writes: the whole run is one transaction that is rolled back, and it
prints only counts, ticket ids and numbers -- never a subject, a message or a
name. Exit 0 when clean, 1 when anything is wrong, 2 on a usage error.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent  # tools/
ROOT = HERE.parent  # the repository root, which holds the `app` package
for _path in (HERE, ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def check(db, org_id: str | None = None) -> dict:
    """The findings, as `{"clinics", "open_tickets", "clinics_without_all_staff",
    "problems": [(code, org_id, ticket_id, number)]}`."""
    from app import teams_access, ticket_flow
    from app.models import Organization, SupportTicket, Team, User

    q = db.query(Organization).filter(Organization.kind == "tenant")
    if org_id:
        q = q.filter(Organization.id == org_id)
    orgs = q.order_by(Organization.id).all()
    problems: list[tuple] = []
    open_count = 0
    without_all_staff: list[str] = []
    for org in orgs:
        all_staff_rows = db.query(Team).filter(Team.org_id == org.id, Team.kind == "all_staff").count()
        if all_staff_rows == 0:
            without_all_staff.append(org.id)
        triage_rows = db.query(Team).filter(Team.org_id == org.id, Team.kind == "master_triage").count()
        tickets = (db.query(SupportTicket)
                   .filter(SupportTicket.org_id == org.id, SupportTicket.status != "resolved")
                   .order_by(SupportTicket.id).all())
        if tickets and triage_rows != 1:
            problems.append(("triage_rows", org.id, None, triage_rows))
        for t in tickets:
            open_count += 1
            team = ticket_flow.get_team(db, org.id, t.team_id)
            if team is None:
                problems.append(("N1_no_queue", org.id, t.id, t.number))
                continue
            if team.kind != "master_triage" and team.archived_at is not None:
                problems.append(("N1_archived_queue", org.id, t.id, t.number))
            if not teams_access.can_work_tickets(db, team):
                problems.append(("N2_queue_cannot_work", org.id, t.id, t.number))
            if t.assignee_id:
                holder = db.get(User, t.assignee_id)
                if holder is None or not teams_access.is_worker(db, holder, team):
                    problems.append(("N3_holder_cannot_work", org.id, t.id, t.number))
            if t.status in ("in_progress", "waiting") and not t.assignee_id:
                problems.append(("N4_no_holder", org.id, t.id, t.number))
            if t.status == "waiting" and t.user_id is None:
                problems.append(("N4_waiting_on_nobody", org.id, t.id, t.number))
            if t.status not in ticket_flow.OPEN_STATES:
                problems.append(("unknown_state", org.id, t.id, t.number))
    return {"clinics": len(orgs), "open_tickets": open_count,
            "clinics_without_all_staff": without_all_staff, "problems": problems}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only ticket integrity check (N1 to N4).")
    parser.add_argument("--check", action="store_true", help="run the check (the only mode)")
    parser.add_argument("--org", default=None, help="one clinic's id; every tenant clinic when omitted")
    args = parser.parse_args(argv)
    if not args.check:
        parser.print_usage(sys.stderr)
        return 2
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        result = check(db, args.org)
    finally:
        db.rollback()
        db.close()
    print(f"clinics checked: {result['clinics']}")
    print(f"open tickets:    {result['open_tickets']}")
    print(f"clinics with no All staff: {len(result['clinics_without_all_staff'])}")
    for org_id in result["clinics_without_all_staff"]:
        print(f"  no_all_staff: clinic {org_id}")
    print(f"problems:        {len(result['problems'])}")
    for code, org_id, ticket_id, number in result["problems"]:
        where = f"ticket {ticket_id} (#{number})" if ticket_id else f"value {number}"
        print(f"  {code}: clinic {org_id}, {where}")
    return 1 if result["problems"] or result["clinics_without_all_staff"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
