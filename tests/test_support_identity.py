"""Every roster reads `clinic_people` (app/clinic_people.py), the one query
that lists a clinic's people (and never the data hygiene engine's account).
The scan below keeps every `users` query in the app on that path or on a
pinned site.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.clinic_people import clinic_people
from app.models import Organization, Role, User

from ._schema_template import create_schema

APP_DIR = Path(__file__).resolve().parent.parent / "app"


@pytest.fixture()
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/support.db", connect_args={"check_same_thread": False})
    create_schema(eng)
    return eng


@pytest.fixture()
def session(engine):
    Session = sessionmaker(bind=engine, autoflush=False)
    s = Session()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def org(session):
    o = Organization(name="Test Clinic", slug="test-clinic")
    session.add(o)
    session.commit()
    return o


def _iter_user_query_calls(tree: ast.AST):
    """Yields every ast.Call node that looks like `db.query(User` / `db.query(
    User, ...)` or `session.query(User...)` -- a conservative pattern match,
    not a type-checker, but enough to catch a bare roster query."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "query"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Name) and first.id == "User":
            yield node
        elif isinstance(first, ast.Attribute) and first.attr == "User":
            yield node


# Every `db.query(User)` site that is not `clinic_people` and not a plain
# lookup by id/subject/email/username, each with the reason it still leaves
# the support identity out. Keyed by (relative path, line number) so a *new*
# site anywhere else still fails the build.
#
# Robust to line shifts (an unrelated edit above a site moves it): a pin
# claims the nearest `query(User...)` call within PIN_DRIFT lines of its
# number that no other pin of the same file has claimed (`_claimed_lines`).
# That is no looser than an exact line: every call still needs a pin of its
# own or a lookup marker, so a new roster query that lands beside a pinned
# one is an unclaimed call and still fails; a pin with no call near it is
# still stale (test_every_pinned_site_is_a_user_query_on_its_line). Keep the
# numbers current when you touch a file anyway.
ALLOWED_SITES: dict[tuple[str, int], str] = {
    ("phi_sweep.py", 203): "role == Role.owner (Masters-only fallback): the clinic's Masters, never a roster",
    ("snapshots.py", 258): "role == Role.owner (Masters-only notification): the clinic's Masters, never a roster",
    # The sign-in lookup builds its filter in a variable, so the lookup shape is not recognized on this line.
    ("auth.py", 172): "the sign-in lookup by subject (a real token) or by the dev email (_account): "
                      "one account, never a roster",
    ("routers/logs.py", 71): "the Logs tab is the one screen allowed to show the support "
                              "identity's own events, labeled 'ReferralFinderX support'",
}


PIN_DRIFT = 15


def _claimed_lines(rel: str, call_lines) -> dict[int, tuple[str, int]]:
    """{call line: the pin that claims it} for one file. Pins are taken in
    line order; each claims the nearest call within PIN_DRIFT lines that no
    earlier pin claimed, so one pin never covers two calls."""
    free = sorted(set(call_lines))
    claimed: dict[int, tuple[str, int]] = {}
    for pin in sorted(k for k in ALLOWED_SITES if k[0] == rel):
        near = [line for line in free if abs(line - pin[1]) <= PIN_DRIFT]
        if not near:
            continue
        best = min(near, key=lambda line: (abs(line - pin[1]), line))
        claimed[best] = pin
        free.remove(best)
    return claimed


@pytest.mark.parametrize("py_file", sorted(APP_DIR.rglob("*.py")), ids=lambda p: p.relative_to(APP_DIR).as_posix())
def test_user_queries_go_through_clinic_people_or_a_pinned_site(py_file: Path):
    """Fails the build if a new `db.query(User)` roster query lands anywhere
    that is not `clinic_people.clinic_people`, a recognizable lookup by
    id/subject/email/username, or a line in `ALLOWED_SITES` with its reason.
    This is what keeps a roster added later from showing the support
    identity by accident."""
    rel = py_file.relative_to(APP_DIR).as_posix()
    if rel == "clinic_people.py":
        pytest.skip("this module IS clinic_people")
    # utf-8-sig: several files in this tree carry a BOM (e.g. routers/catalog.py),
    # which plain utf-8 fails to parse as Python at all.
    source = py_file.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(py_file))
    calls = list(_iter_user_query_calls(tree))
    if not calls:
        return
    # A call is a lookup, not a roster, when a narrowing equality or `.in_(`
    # on `.id`, `.auth_subject`, `.email`, `.auth_email` or `.username` sits
    # in the same statement, or when the statement already names
    # `clinic_people`.
    lines = source.splitlines()
    lookup_markers = (
        ".id ==", ".id.in_(", ".auth_subject ==", ".email ==", ".auth_email ==", ".username ==",
    )
    claimed = _claimed_lines(rel, [call.lineno for call in calls])
    for call in calls:
        line_no = call.lineno
        if line_no in claimed:
            continue
        window = "\n".join(lines[max(0, line_no - 1):line_no + 4])
        if "clinic_people" in window:
            continue
        if any(marker in window for marker in lookup_markers):
            continue
        pytest.fail(
            f"{rel}:{line_no} queries User directly, not through "
            f"clinic_people() and not recognizably a lookup "
            f"by id/subject/email/username -- route it through clinic_people, "
            f"or add it to this test's ALLOWED_SITES with its reason."
        )


def _user_query_lines(py_file: Path) -> set[int]:
    source = py_file.read_text(encoding="utf-8-sig")
    return {call.lineno for call in _iter_user_query_calls(ast.parse(source, filename=str(py_file)))}


@pytest.mark.parametrize("site", sorted(ALLOWED_SITES), ids=lambda s: f"{s[0]}:{s[1]}")
def test_every_pinned_site_is_a_user_query_on_its_line(site):
    """A pin that matches no query site is stale -- it
    would silently allow a new roster query that lands on its line later.
    Each pin names a file that exists and a line holding a `query(User...)`
    call."""
    rel, line_no = site
    py_file = APP_DIR / rel
    assert py_file.is_file(), f"pinned file {rel} does not exist"
    claimed = _claimed_lines(rel, _user_query_lines(py_file))
    assert site in claimed.values(), (
        f"{rel}:{line_no} is pinned in ALLOWED_SITES but claims no query(User) call within "
        f"{PIN_DRIFT} lines -- drop the pin, or move it to the site's new line"
    )


def test_a_pin_follows_its_site_a_few_lines_and_never_covers_two(monkeypatch):
    """A pin still claims its call after a small shift; one
    pin never claims two calls, so a new roster query beside a pinned one is
    left unclaimed; and a pin with no call near it claims nothing."""
    monkeypatch.setattr(sys.modules[__name__], "ALLOWED_SITES", {("x.py", 100): "a", ("x.py", 140): "b"})
    assert _claimed_lines("x.py", [101]) == {101: ("x.py", 100)}
    assert _claimed_lines("x.py", [99, 103]) == {99: ("x.py", 100)}
    assert _claimed_lines("x.py", [102, 141]) == {102: ("x.py", 100), 141: ("x.py", 140)}
    assert _claimed_lines("x.py", [100 + PIN_DRIFT + 1]) == {}
    assert _claimed_lines("y.py", [100]) == {}


def test_the_stale_pins_are_gone():
    """Three pins that once matched no query site stay out (alerts.py 319
    and 393; routers/users.py 348)."""
    for stale in (("alerts.py", 319), ("alerts.py", 393), ("routers/users.py", 348)):
        assert stale not in ALLOWED_SITES


def test_pins_are_posix_one_key_per_site():
    """The scan compares POSIX relative paths on every OS, so a
    pin spelled with a backslash could never match and would only hide a stale
    site. One key per site, POSIX form."""
    for rel, line_no in ALLOWED_SITES:
        assert "\\" not in rel, f"{rel}:{line_no} -- pin keys are POSIX paths"
    assert len({(r.replace("\\", "/"), n) for r, n in ALLOWED_SITES}) == len(ALLOWED_SITES)
