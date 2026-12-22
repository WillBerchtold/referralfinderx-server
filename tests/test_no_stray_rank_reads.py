"""One chokepoint for role comparisons.

`teams_access.role_at_least` and `people_acting_at_least` are the only role
comparisons outside `app/auth.py` and `app/teams_access.py`. This fails on any
`ROLE_RANK[`, any `.role ==`, `.role !=`, `.role in` or `.role not in`, and
any `User.role` inside a filter, anywhere in `app/` outside those two
files -- except the sites pinned below by file and symbol, each with its
reason. A pin that no longer matches a site fails too.
"""
import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "app"
EXEMPT_FILES = {"auth.py", "teams_access.py"}

PINNED = {
    ("alerts.py", "_org_masters"): "selects Master recipients; a Master is never capped",
    ("alerts.py", "_owner_recipients"): "the Python re-check of the same Master recipient list",
    ("alerts.py", "_advanced_recipients"): "Advanced recipients of a server-side recovery alert when the clinic "
                                           "has no other enabled Master",
    ("admin/recovery.py", "masters_status"): "the clinic's Masters (or Advanced people) for the admin command's "
                                             "status read; it lists the levels accounts hold",
    ("admin/bootstrap.py", "prepare"): "refuses a second first Master: any account holding the Master role",
    ("phi_sweep.py", "_masters"): "Master recipients of a sweep notice; a Master is never capped",
    ("snapshots.py", "_masters"): "Master recipients of a snapshot notice; a Master is never capped",
    ("routers/users.py", "update_user"): "the self-demotion guard and the change detection compare requested "
                                         "values, not what the caller may do",
}


def _is_role_attr(node) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "role"


def _sites(tree: ast.AST):
    """(symbol, kind) for every role comparison in a module."""
    out = []

    def visit(node, symbol):
        for child in ast.iter_child_nodes(node):
            sym = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else symbol
            if isinstance(child, ast.Compare):
                operands = [child.left, *child.comparators]
                if any(_is_role_attr(o) for o in operands) and any(
                        isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for op in child.ops):
                    out.append((sym, "compare"))
            if isinstance(child, ast.Subscript):
                target = child.value
                name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", None)
                if name == "ROLE_RANK":
                    out.append((sym, "ROLE_RANK["))
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) \
                    and child.func.attr in ("filter", "filter_by", "where"):
                for arg in ast.walk(child):
                    if isinstance(arg, ast.Attribute) and arg.attr == "role" and isinstance(arg.value, ast.Name) \
                            and arg.value.id == "User":
                        out.append((sym, "User.role in a filter"))
                        break
            visit(child, sym)

    visit(tree, "<module>")
    return out


def _all_sites():
    found = {}
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        if rel in EXEMPT_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for symbol, kind in _sites(tree):
            found.setdefault((rel, symbol), set()).add(kind)
    return found


def test_no_role_comparison_outside_the_chokepoint():
    stray = {site: kinds for site, kinds in _all_sites().items() if site not in PINNED}
    assert stray == {}, (
        "Role comparisons outside app/auth.py and app/teams_access.py. Call "
        f"teams_access.role_at_least / people_acting_at_least, or pin the site here with its reason: {stray}")


def test_no_pin_is_stale():
    sites = _all_sites()
    stale = sorted(site for site in PINNED if site not in sites)
    assert stale == [], f"pinned sites that no longer compare a role: {stale}"


def test_the_scan_catches_every_shape():
    src = '''
def a(user):
    return user.role == Role.owner
def b(user):
    return ROLE_RANK[user.role] > 1
def c(db):
    return db.query(User).filter(User.role == "owner").all()
def d(user):
    return user.role in (Role.owner,)
def e(user):
    return user.role not in (Role.lite,)
def f(user):
    return user.role != Role.owner
'''
    kinds = {sym for sym, _k in _sites(ast.parse(src))}
    assert kinds == {"a", "b", "c", "d", "e", "f"}


def test_tickets_router_keeps_none_of_its_old_rank_helpers():
    source = (APP / "routers" / "tickets.py").read_text(encoding="utf-8")
    for gone in ("_is_owner", "_is_reviewer", "_may_work", "ROLE_RANK"):
        assert gone not in source, gone
