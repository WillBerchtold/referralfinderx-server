"""Where the insurance tree roll-up (app/insurance_tree.py) meets the database: the office answer, the
`insurances` filter and the per-plan filter counts.

Each reader first asks for the clinic's node answers (`office_insurance_node_answers`, one statement per session and
clinic, kept on the session until it commits or rolls back). A clinic with none gets back exactly what it gave: the
office's own rows, the plain filter clause, the plain counts; nothing else is read, so every answer is unchanged.
Only a clinic that holds node answers reads the tree (one statement) and the rows of the offices those answers
touch. Never another clinic's answers: every read is scoped by org_id.
"""
from __future__ import annotations

from sqlalchemy import and_, event, or_
from sqlalchemy.orm import Session, object_session

from . import insurance_tree as tree_mod

_KEY = "insurance_tree_read"


@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _forget(session, *_args) -> None:
    session.info.pop(_KEY, None)


def _cache(db: Session) -> dict:
    return db.info.setdefault(_KEY, {})


def answers_for_org(db: Session, org_id: str) -> dict:
    """{office id: {node id: status}} of the clinic's node answers."""
    cache = _cache(db)
    key = ("answers", org_id)
    if key not in cache:
        from .models import OfficeInsuranceNodeAnswer as A

        out: dict = {}
        for office_id, node_id, status in db.query(A.office_id, A.node_id, A.status).filter(A.org_id == org_id):
            out.setdefault(office_id, {})[node_id] = status
        cache[key] = out
    return cache[key]


def tree(db: Session) -> tree_mod.Tree:
    cache = _cache(db)
    if "tree" not in cache:
        from .models import InsuranceNode

        cache["tree"] = tree_mod.Tree(db.query(InsuranceNode.id, InsuranceNode.parent_id).all())
    return cache["tree"]


def _shown_plans(db: Session, org_id: str) -> list:
    """[(id, name, line node id)] of the clinic's shown plans, in catalog order."""
    cache = _cache(db)
    key = ("plans", org_id)
    if key not in cache:
        from .models import InsurancePlan as P

        cache[key] = [tuple(r) for r in db.query(P.id, P.name, P.insurance_node_id)
                      .filter(P.org_id == org_id, P.hidden.is_(False)).order_by(P.sort_order, P.name)]
    return cache[key]


# ---------------------------------------------------------------------------
# The office answer (serializers).
# ---------------------------------------------------------------------------

def office_lines(office) -> tuple[dict, list]:
    """(insurance {plan name: status}, partial [plan names]) for one office: its own rows on shown plans, rolled up
    with its node answers. No node answers: the rows as stored, and no partial."""
    rows = {row.plan.name: row.status for row in office.insurance_statuses if not row.plan.hidden}
    db = object_session(office)
    if db is None:
        return rows, []
    answers = answers_for_org(db, office.org_id).get(office.id)
    if not answers:
        return rows, []
    plans = [(name, node) for _id, name, node in _shown_plans(db, office.org_id)]
    return tree_mod.roll_office(tree(db), plans, rows, answers)


# ---------------------------------------------------------------------------
# The `insurances` filter and the per-plan counts.
# ---------------------------------------------------------------------------

def _touched(db: Session, org_id: str, plans) -> tuple[dict, tree_mod.Tree | None, list]:
    """(the clinic's node answers, the tree or None, the offices whose answers reach one of `plans`)."""
    by_office = answers_for_org(db, org_id)
    if not by_office:
        return by_office, None, []
    t = tree(db)
    reach: set = set()
    for _id, _name, node in plans:
        reach |= t.related(node)
    return by_office, t, sorted(o for o, answers in by_office.items() if reach & set(answers))


def _rows(db: Session, office_ids, plan_ids) -> dict:
    from .models import OfficeInsuranceStatus as S

    if not office_ids or not plan_ids:
        return {}
    return {(o, p): status for o, p, status in db.query(S.office_id, S.plan_id, S.status)
            .filter(S.office_id.in_(office_ids), S.plan_id.in_(plan_ids))}


def widen_filter(db: Session, org_id: str, plan_names, show_unknown: bool, clause):
    """`clause` (the plain `insurances` filter, routers/offices.py) with the roll-up applied: offices whose node
    answers reach one of the named plans are decided here, every other office by `clause` as before. No answer
    reaches them: `clause` itself."""
    from .models import InsurancePlan as P
    from .models import Office

    if not answers_for_org(db, org_id):
        return clause
    plans = [tuple(r) for r in db.query(P.id, P.name, P.insurance_node_id)
             .filter(P.org_id == org_id, P.name.in_(list(plan_names)))]
    by_office, t, touched = _touched(db, org_id, plans)
    if not touched:
        return clause
    rows = _rows(db, touched, [p for p, _n, _node in plans])
    found = [o for o in touched if any(
        tree_mod.matches(*tree_mod.roll_line(t, node, rows.get((o, pid)), by_office[o]), show_unknown)
        for pid, _name, node in plans)]
    kept = and_(Office.id.notin_(touched), clause)
    return or_(kept, Office.id.in_(found)) if found else kept


def adjust_counts(db: Session, org_id: str, base_ids, show_unknown: bool, rows: list) -> list:
    """`rows` ([(plan name, n)] from filter_counts._insurance_counts: n = accepted rows, or with "show unknown" the
    declined rows) moved by the roll-up for offices in scope whose node answers reach a plan. No answers: `rows`."""
    from .models import Office, Status

    if not answers_for_org(db, org_id):
        return rows
    plans = _shown_plans(db, org_id)
    by_office, t, touched = _touched(db, org_id, plans)
    if not touched:
        return rows
    in_scope = [o for (o,) in db.query(Office.id).filter(Office.id.in_(touched), Office.id.in_(base_ids))]
    if not in_scope:
        return rows
    status_rows = _rows(db, in_scope, [p for p, _n, _node in plans])
    delta: dict = {}
    for pid, name, node in plans:
        moved = 0
        for o in in_scope:
            row = status_rows.get((o, pid))
            status, part = tree_mod.roll_line(t, node, row, by_office[o])
            if show_unknown:      # n counts the offices the filter leaves out
                moved += (not tree_mod.matches(status, part, True)) - (row == Status.declined)
            else:
                moved += tree_mod.accepting(status, part) - (row == Status.accepted)
        delta[name] = moved
    return [(name, n + delta.get(name, 0)) for name, n in rows]
