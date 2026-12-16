"""Every GitHub Action our workflows use is pinned to a full commit, never a tag or branch.

A tag can be moved to other code by whoever controls the action's repository; a scheduled workflow here can hand a
database address to its steps. A pinned commit cannot change under us.
"""
import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)", re.M)
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _uses():
    for f in sorted(WORKFLOWS.glob("*.y*ml")):
        for m in USES.finditer(f.read_text()):
            yield f.name, m.group(1)


def test_there_are_workflows_to_check():
    assert list(_uses())


def test_every_action_is_pinned_to_a_full_commit():
    loose = [f"{name}: {ref}" for name, ref in _uses() if not ref.startswith("./") and not PINNED.match(ref)]
    assert not loose, "pin these to a full commit sha: " + ", ".join(loose)


def test_the_pin_check_refuses_a_tag():
    assert not PINNED.match("actions/checkout@v4")
    assert not PINNED.match("actions/checkout@main")
    assert PINNED.match("actions/checkout@11d5960a326750d5838078e36cf38b85af677262")


def test_ci_keeps_credentials_out_of_the_checkout_and_local_service():
    workflow = (WORKFLOWS / "ci.yml").read_text()
    checkouts = workflow.split("uses: actions/checkout@")[1:]
    assert checkouts
    for step in checkouts:
        assert "persist-credentials: false" in step.split("\n      - ", 1)[0]
    assert "POSTGRES_HOST_AUTH_METHOD: trust" in workflow
    assert "127.0.0.1:5432:5432" in workflow
    assert "POSTGRES_PASSWORD" not in workflow and "PGPASSWORD" not in workflow
    assert not re.search(r"postgres(?:ql)?://[^/@\s]+:[^/@\s]+@", workflow)
