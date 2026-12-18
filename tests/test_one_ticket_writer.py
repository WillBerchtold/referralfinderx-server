"""One writer for tickets.

Parses every `.py` file under `app/`, and the top-level scripts -- never
`tests/`, whose fixtures build
tickets directly and are not writers. Anywhere but `app/ticket_flow.py` it
fails on:
- a call constructing `SupportTicket`, `TicketMessage` or `TicketEvent`;
- an `insert()`, `update()` or `delete()` statement, or a `Query.update` or
  `Query.delete`, whose target is one of those three classes or tables;
- an assignment to `.status`, `.team_id`, `.assignee_id` or `.resolved_at`
  on a name the same function bound to a `SupportTicket` (a constructor,
  `db.get(SupportTicket, ...)`, or a query or loop over `SupportTicket`).
It pins no exception.
"""
import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
TICKET_CLASSES = {"SupportTicket", "TicketMessage", "TicketEvent"}
TICKET_TABLES = {"support_tickets", "ticket_messages", "ticket_events"}
STATE_ATTRS = {"status", "team_id", "assignee_id", "resolved_at"}
ALLOWED = {"app/ticket_flow.py"}


def _files():
    for path in sorted((BACKEND / "app").rglob("*.py")):
        yield path
    yield from sorted(BACKEND.glob("*.py"))
    # The maintenance scripts in tools/. The fuzz seed is left out: it fills a throwaway local database
    # for the fuzz run and is never pointed at a clinic's data.
    yield from sorted(p for p in (BACKEND / "tools").glob("*.py") if p.name != "api_fuzz_seed.py")


def _names_ticket(node) -> bool:
    """Whether `node` spells one of the three classes or tables."""
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in TICKET_CLASSES:
            return True
        if isinstance(n, ast.Constant) and n.value in TICKET_TABLES:
            return True
        if isinstance(n, ast.Attribute) and n.attr in TICKET_CLASSES:
            return True
    return False


def _callee(call: ast.Call) -> str:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _ticket_bound_names(func: ast.AST) -> set[str]:
    bound = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            call = node.value
            src = ast.unparse(call)
            if _callee(call) == "SupportTicket" or (
                    "SupportTicket" in src and _callee(call) in ("get", "first", "one", "one_or_none", "scalar")):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        bound.add(t.id)
        if isinstance(node, (ast.For, ast.comprehension)):
            it = node.iter
            if "SupportTicket" in ast.unparse(it):
                target = node.target
                for n in ast.walk(target):
                    if isinstance(n, ast.Name):
                        bound.add(n.id)
    return bound


def offenders_in(source: str) -> list[tuple[str, int]]:
    tree = ast.parse(source)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _callee(node)
            if name in TICKET_CLASSES:
                out.append(("construct " + name, node.lineno))
            elif name in ("insert", "update", "delete") and isinstance(node.func, ast.Name) and any(
                    _names_ticket(a) for a in node.args):
                out.append((f"{name}() statement", node.lineno))
            elif name in ("update", "delete") and isinstance(node.func, ast.Attribute) and _names_ticket(node.func.value):
                out.append((f"Query.{name}", node.lineno))
            elif name in ("insert", "update", "delete") and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "__table__" \
                    and _names_ticket(node.func.value):
                out.append((f"Table.{name}", node.lineno))
    for func in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        bound = _ticket_bound_names(func)
        if not bound:
            continue
        for node in ast.walk(func):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            for t in targets:
                if isinstance(t, ast.Attribute) and t.attr in STATE_ATTRS and isinstance(t.value, ast.Name) \
                        and t.value.id in bound:
                    out.append((f"assign .{t.attr}", node.lineno))
    return out


def test_only_ticket_flow_writes_a_ticket_row():
    found = {}
    for path in _files():
        rel = path.relative_to(BACKEND).as_posix()
        if rel in ALLOWED:
            continue
        hits = offenders_in(path.read_text(encoding="utf-8-sig"))
        if hits:
            found[rel] = hits
    assert found == {}, f"ticket rows written outside app/ticket_flow.py: {found}"


def test_the_walk_catches_every_shape():
    src = '''
def a(db):
    t = SupportTicket(org_id=1)
    db.add(TicketMessage(ticket_id=1))
    db.add(TicketEvent(type="x"))
def b(db):
    db.query(SupportTicket).filter(SupportTicket.id == 1).update({"status": "open"})
    db.query(TicketMessage).filter(TicketMessage.id == 1).delete()
    db.execute(update(SupportTicket).values(status="x"))
    db.execute(insert(TicketEvent).values(type="x"))
    db.execute(SupportTicket.__table__.update().values(status="x"))
def c(db):
    t = db.get(SupportTicket, "x")
    t.status = "open"
    for u in db.query(SupportTicket).all():
        u.assignee_id = None
def d(rule):
    rule.status = "published"
def e(route):
    route.team_id = "x"
'''
    kinds = [k for k, _ in offenders_in(src)]
    assert kinds.count("construct SupportTicket") == 1
    assert "construct TicketMessage" in kinds and "construct TicketEvent" in kinds
    assert "Query.update" in kinds and "Query.delete" in kinds
    assert "update() statement" in kinds and "insert() statement" in kinds
    assert kinds.count("Query.update") == 2  # Query.update and Table.update() alike
    assert "assign .status" in kinds and "assign .assignee_id" in kinds
    # A rule's status and a route's team_id are not tickets.
    assert len([k for k in kinds if k.startswith("assign")]) == 2
