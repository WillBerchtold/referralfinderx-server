"""The fixed-date check, the dependency-audit pass list and the two-connection scan of the data tools.

Under test:
  tools/check_fixed_dates.py   a near-today date literal in a test file with no frozen clock is named.
  tools/audit_passes.json, tools/check_audit_passes.py   the time-limited passes for dependency-audit findings.
  The data tools at the repo root and in tools/: one that opens two connections needs a dropped-connection test.

Every name, id and time is synthetic. The fixed times sit far from any run date, so this file passes its own check.
"""
from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import check_audit_passes as cap  # noqa: E402
import check_fixed_dates as cfd  # noqa: E402

# Sat 8 Mar 2025, 6:30 pm Eastern (UTC-5 until 9 Mar): far from any run date of this file.
EVENING = datetime(2025, 3, 8, 23, 30, tzinfo=timezone.utc)
RUN_DAY = date(2031, 6, 15)  # the run date the fixed-date cases pretend it is


# === near-today dates in tests =====================================================================================


def _near(d: date) -> str:
    return d.isoformat()


def test_a_near_today_iso_date_in_an_unfrozen_test_is_named_with_file_and_line(tmp_path, capsys):
    # fails the light check, naming file and line
    f = tmp_path / "test_x.py"
    f.write_text("def test_x():\n    due = '" + _near(RUN_DAY + timedelta(days=3)) + "'\n")
    assert cfd.main(["--all", "--today", RUN_DAY.isoformat(), str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert f"{f}:2:" in out and _near(RUN_DAY + timedelta(days=3)) in out


def test_a_date_call_is_read_too(tmp_path):
    # date(Y, M, D) / datetime(Y, M, D, ...) literals count
    d = RUN_DAY + timedelta(days=10)
    f = tmp_path / "test_y.py"
    f.write_text(f"from datetime import datetime\nNOW = datetime({d.year}, {d.month}, {d.day}, 12, 0)\n")
    assert cfd.hits(f, RUN_DAY) == [(2, f"datetime({d.year}, {d.month}, {d.day}")]


@pytest.mark.parametrize("offset, flagged", [(-15, False), (-14, True), (0, True), (60, True), (61, False)])
def test_the_window_is_14_days_before_to_60_days_after(tmp_path, offset, flagged):
    # the window: 14 days before to 60 days after the run date
    f = tmp_path / "test_w.py"
    f.write_text("X = '" + _near(RUN_DAY + timedelta(days=offset)) + "'\n")
    assert bool(cfd.hits(f, RUN_DAY)) is flagged


@pytest.mark.parametrize("freeze", [
    'monkeypatch.setattr(mod, "_now", lambda: NOW)',
    "monkeypatch.setattr(mod, 'db_now', lambda db: NOW)",
    'monkeypatch.setattr("app.thing._now", lambda: NOW)',
    "monkeypatch.setattr(mod, \"datetime\", _FrozenDatetime)",
    "from freezegun import freeze_time",
])
def test_a_file_that_freezes_the_clock_passes(tmp_path, freeze):
    # a file that freezes the clock passes
    f = tmp_path / "test_f.py"
    f.write_text("X = '" + _near(RUN_DAY + timedelta(days=1)) + "'\ndef test(monkeypatch):\n    " + freeze + "\n")
    assert cfd.hits(f, RUN_DAY) == []


def test_a_comment_line_and_a_far_date_are_not_hits(tmp_path):
    f = tmp_path / "test_c.py"
    f.write_text("# written " + _near(RUN_DAY) + "\nX = '2019-01-01'\nY = '" + _near(RUN_DAY + timedelta(days=400))
                 + "'\n")
    assert cfd.hits(f, RUN_DAY) == []


def test_a_clean_tree_exits_0(tmp_path, capsys):
    (tmp_path / "test_ok.py").write_text("X = 1\n")
    assert cfd.main(["--all", "--today", RUN_DAY.isoformat(), str(tmp_path)]) == 0


def test_bad_arguments_exit_2(tmp_path):
    assert cfd.main(["--today", "someday", str(tmp_path)]) == 2


def _exe(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


# === the pass list =================================================================================================

LOCK_TEXT = "fastapi==1.0.0 \\\n    --hash=sha256:00\nstarlette==1.0.0 \\\n    --hash=sha256:00\n"


def entry(**over):
    base = {"id": "GHSA-abcd-efgh-jkmn", "package": "some-test-tool", "reason": "test tool only; no fix yet",
            "added": "2025-03-01", "ends": "2025-03-15"}
    base.update(over)
    return base


DEV_TEXT = "-r requirements.txt\nsome-test-tool==1.0.0\nother_tool==2.0  # a comment\n"
ADMIN_TEXT = "# admin only\nan-admin-tool==1.0.0\n"


def write_list(tmp_path: Path, passes) -> tuple[Path, Path]:
    lst, lock = tmp_path / "audit_passes.json", tmp_path / "requirements.lock"
    lst.write_text(json.dumps({"passes": passes}))
    lock.write_text(LOCK_TEXT)
    (tmp_path / "requirements-dev.txt").write_text(DEV_TEXT)
    (tmp_path / "requirements-admin.txt").write_text(ADMIN_TEXT)
    return lst, lock


def files(tmp_path: Path) -> list[str]:
    return ["--dev", str(tmp_path / "requirements-dev.txt"), "--admin", str(tmp_path / "requirements-admin.txt")]


def run_check(tmp_path, passes, *extra):
    lst, lock = write_list(tmp_path, passes)
    return cap.main(["check", "--list", str(lst), "--lock", str(lock), *files(tmp_path), *extra])


def test_the_shipped_list_is_valid_and_empty():
    data = json.loads((TOOLS / "audit_passes.json").read_text())
    assert data == {"passes": []}
    assert cap.main(["check", "--list", str(TOOLS / "audit_passes.json"),
                     "--lock", str(ROOT / "requirements.lock")]) == 0


def test_a_good_entry_and_exactly_14_days_are_accepted(tmp_path):
    assert run_check(tmp_path, [entry()]) == 0
    assert run_check(tmp_path, [entry(ends="2025-03-01")]) == 0


def test_an_entry_ending_more_than_14_days_after_it_was_added_is_refused(tmp_path, capsys):
    # an entry that ends more than 14 days after it was added is refused
    assert run_check(tmp_path, [entry(ends="2025-03-16")]) == 1
    assert "14 days" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["fastapi", "Starlette", "star_lette".replace("_", "")])
def test_an_entry_naming_a_package_that_ships_is_refused(tmp_path, capsys, name):
    # an entry naming a package that ships is refused (the runtime audit must stay clean)
    assert run_check(tmp_path, [entry(package=name)]) == 1
    assert "ships" in capsys.readouterr().out


@pytest.mark.parametrize("bad", [
    entry(extra=1), {k: v for k, v in entry().items() if k != "reason"}, entry(id="not-an-id"), entry(id=""),
    entry(package="Bad Name"), entry(reason=""), entry(reason="x" * 201), entry(reason="line\nbreak"),
    entry(added="2025-02-30"), entry(ends="soon"), entry(ends="2025-02-28"), "a string",
])
def test_an_entry_outside_its_shape_is_refused(tmp_path, bad):
    assert run_check(tmp_path, [bad]) == 1


def test_a_duplicate_entry_and_a_list_outside_its_shape_are_refused(tmp_path):
    assert run_check(tmp_path, [entry(), entry()]) == 1
    lst, lock = write_list(tmp_path, [])
    lst.write_text(json.dumps({"passes": [], "note": "x"}))
    assert cap.main(["check", "--list", str(lst), "--lock", str(lock), *files(tmp_path)]) == 1
    lst.write_text("{not json")
    assert cap.main(["check", "--list", str(lst), "--lock", str(lock), *files(tmp_path)]) == 1


def report(*deps):
    return {"dependencies": list(deps), "fixes": []}


def dep(name, *vulns, version="1.0.0"):
    return {"name": name, "version": version, "vulns": list(vulns)}


def vuln(vid="GHSA-abcd-efgh-jkmn", fix=(), aliases=()):
    return {"id": vid, "fix_versions": list(fix), "aliases": list(aliases), "description": "synthetic"}


def run_apply(tmp_path, passes, rep, today="2025-03-05"):
    lst, lock = write_list(tmp_path, passes)
    path = tmp_path / "audit.json"
    path.write_text(rep if isinstance(rep, str) else json.dumps(rep))
    return cap.main(["apply", str(path), "--list", str(lst), "--lock", str(lock), "--today", today, *files(tmp_path)])


def test_a_clean_audit_passes(tmp_path):
    assert run_apply(tmp_path, [], report(dep("fastapi"), {"name": "local-pkg", "skip_reason": "not on PyPI"})) == 0


def test_a_finding_on_a_package_that_ships_is_red_whatever_the_list_says(tmp_path, capsys):
    # the runtime audit must stay clean
    assert run_apply(tmp_path, [], report(dep("fastapi", vuln()))) == 1
    assert "fastapi" in capsys.readouterr().out


def test_a_listed_build_tool_finding_with_no_patched_release_passes_until_its_end(tmp_path, capsys):
    # a pass covers a build or test tool with no patched release, for up to 14 days
    rep = report(dep("some-test-tool", vuln()))
    assert run_apply(tmp_path, [entry()], rep) == 0
    assert "passed until 2025-03-15" in capsys.readouterr().out
    assert run_apply(tmp_path, [entry()], rep, today="2025-03-15") == 0
    assert run_apply(tmp_path, [entry()], rep, today="2025-03-16") == 1     # ended: no pass


def test_a_pass_matches_an_alias_too(tmp_path):
    rep = report(dep("some-test-tool", vuln(vid="PYSEC-2025-1", aliases=["GHSA-abcd-efgh-jkmn"])))
    assert run_apply(tmp_path, [entry()], rep) == 0


def test_a_listed_finding_that_has_a_patched_release_is_red(tmp_path, capsys):
    # a finding that has a patched release gets no pass
    assert run_apply(tmp_path, [entry()], report(dep("some-test-tool", vuln(fix=["1.0.1"])))) == 1
    assert "patched release 1.0.1" in capsys.readouterr().out


def test_an_unlisted_finding_or_another_package_is_red(tmp_path):
    assert run_apply(tmp_path, [entry()], report(dep("some-test-tool", vuln(vid="GHSA-zzzz-zzzz-zzzz")))) == 1
    assert run_apply(tmp_path, [entry()], report(dep("other-tool", vuln()))) == 1


@pytest.mark.parametrize("rep", ["", "{not json", json.dumps({"no": "dependencies"}), json.dumps([])])
def test_an_unreadable_audit_report_is_red(tmp_path, rep):
    assert run_apply(tmp_path, [], rep) == 1


def test_a_bad_list_makes_apply_red_before_it_reads_the_report(tmp_path):
    assert run_apply(tmp_path, [entry(ends="2025-04-30")], report()) == 1


def _fake_audit_python(tmp_path, payload: str | None, code: int) -> Path:
    py = tmp_path / "fakepy"
    write = "" if payload is None else (
        'while [[ $# -gt 0 ]]; do [[ "$1" == "-o" ]] && { shift; out="$1"; }; shift; done\n'
        f"cat > \"$out\" <<'EOF'\n{payload}\nEOF\n")
    _exe(py, write + f"exit {code}\n")
    return py


@pytest.mark.parametrize("payload, code, expected", [
    (json.dumps(report(dep("fastapi"))), 0, 0),              # clean
    (json.dumps(report(dep("fastapi", vuln()))), 1, 1),      # pip-audit found one (exit 1): red
    (None, 1, 1),                                           # pip-audit failed with no report: red
])
def test_audit_runs_pip_audit_on_the_lock_and_applies_the_list(tmp_path, payload, code, expected):
    lst, lock = write_list(tmp_path, [])
    py = _fake_audit_python(tmp_path, payload, code)
    assert cap.main(["audit", "--python", str(py), "-r", str(lock), "--list", str(lst), "--lock", str(lock)]) \
        == expected


def test_active_lists_the_passes_still_running(tmp_path, capsys):
    # the entries still running are printed as JSON until they end
    lst, lock = write_list(tmp_path, [entry(), entry(id="GHSA-wwww-wwww-wwww", added="2025-02-01",
                                                     ends="2025-02-10")])
    assert cap.main(["active", "--list", str(lst), "--lock", str(lock), "--today", "2025-03-05", *files(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"id": "GHSA-abcd-efgh-jkmn", "package": "some-test-tool", "ends": "2025-03-15"}]


# === data tools with two connections ===============================================================================


# A connection is opened by create_engine(, psycopg(2).connect( or the open_readonly_engine( /
# open_target_engine( helpers; a call on a code line counts (a comment or the helper's own `def` does not).
OPENER_RE = re.compile(r"\bcreate_engine\(|\bpsycopg2?\.connect\(|\bopen_(?:readonly|target)_engine\(")
WITH_IDLE_DROP_TEST: dict[str, str] = {}   # tool -> its dropped-connection test
# The repo-root data tools that hold two connections and have no idle-drop test yet.
KNOWN_SLICE_6 = {"tools/geo_before_after.py"}
ONE_PER_COMMAND = {
    "tools/api_fuzz_seed.py": "seed and reset each open the one local fuzz database, never two at once",
}


def openers(text: str) -> int:
    return sum(len(OPENER_RE.findall(ln)) for ln in text.splitlines()
               if not ln.lstrip().startswith(("#", "def ")))


def _data_tools() -> dict[str, int]:
    """{tool, as a path from the repo root: opener count} for every .py tool at the repo root and in tools/."""
    out = {}
    for path in sorted([*ROOT.glob("*.py"), *TOOLS.glob("*.py")]):
        out[str(path.relative_to(ROOT))] = openers(path.read_text(encoding="utf-8"))
    return out


def test_the_detector_counts_the_engine_helpers_and_comments_do_not():
    assert openers("a = ct.open_readonly_engine(u, r)\nb = ct.open_target_engine(u, r, read_only=True)\n") == 2
    assert openers("def open_readonly_engine(url):\n    return create_engine(url)\n") == 1
    assert openers("# create_engine(url) twice: create_engine(url)\nx = psycopg.connect(u)\n") == 1


def test_no_data_tool_opens_two_connections_without_its_idle_drop_test():
    # Any tool that opens two connections gets a dropped-connection test; the repo-root data tools are
    # scanned too. A new one fails here until it has its test (WITH_IDLE_DROP_TEST) or is listed.
    found = {name for name, n in _data_tools().items() if n >= 2}
    assert "tools/geo_before_after.py" in found      # the detector sees a two-engine tool
    listed = set(WITH_IDLE_DROP_TEST) | KNOWN_SLICE_6 | set(ONE_PER_COMMAND)
    assert found - listed == set(), f"two connections and no idle-drop test: {sorted(found - listed)}"
    assert listed - found == set(), f"listed but no longer found (drop from the list): {sorted(listed - found)}"
    for tool, test in WITH_IDLE_DROP_TEST.items():
        assert (ROOT / test).is_file(), (tool, test)


# === the fixed-date check on a branch ===============================================================================

# --- it reads only what the branch adds ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def date_repo(tmp_path, monkeypatch):
    """A temp repo: `rel` (the release branch) holds tests/test_old.py with a near-RUN_DAY date; HEAD is a branch."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text("")
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "rel")
    (repo / "tests" / "test_old.py").write_text("OLD = '" + _near(RUN_DAY + timedelta(days=2)) + "'\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "work")
    return repo


def _dates_main(repo: Path, *extra: str) -> int:
    return cfd.main(["--today", RUN_DAY.isoformat(), "--base", "rel", "--repo", str(repo), *extra])


def _commit(repo: Path, name: str, text: str) -> Path:
    path = repo / "tests" / name
    path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", name)
    return path


def test_a_near_today_date_the_branch_adds_is_red_naming_file_and_line(date_repo, capsys):
    path = _commit(date_repo, "test_new.py", "X = 1\nDUE = '" + _near(RUN_DAY + timedelta(days=5)) + "'\n")
    assert _dates_main(date_repo) == 1
    out = capsys.readouterr().out
    assert f"{path}:2:" in out and "test_old.py:" not in out
    assert "2 near-today date(s) in the whole tree (information only, never red)" in out


def test_existing_dates_are_information_only_never_red(date_repo, capsys):
    _commit(date_repo, "test_new.py", "X = 1\n")
    (date_repo / "tests" / "test_old.py").write_text(
        "# a comment added\nOLD = '" + _near(RUN_DAY + timedelta(days=2)) + "'\n")   # the date line itself is old
    _git(date_repo, "commit", "-qam", "edit")
    assert _dates_main(date_repo) == 0
    out = capsys.readouterr().out
    assert "1 near-today date(s) in the whole tree (information only" in out and "ok (no unfrozen date" in out


def test_all_makes_the_whole_tree_red(date_repo):
    # a --all run checks the whole tree
    assert _dates_main(date_repo, "--all") == 1


def test_an_uncommitted_change_and_an_untracked_file_count(date_repo, capsys):
    (date_repo / "tests" / "test_old.py").write_text(
        "OLD = '" + _near(RUN_DAY + timedelta(days=2)) + "'\nNEW = '" + _near(RUN_DAY) + "'\n")
    (date_repo / "tests" / "test_untracked.py").write_text("U = '" + _near(RUN_DAY - timedelta(days=1)) + "'\n")
    assert _dates_main(date_repo) == 1
    out = capsys.readouterr().out
    assert "test_old.py:2:" in out and "test_old.py:1:" not in out and "test_untracked.py:1:" in out


def test_an_added_date_in_a_file_that_really_freezes_the_clock_passes(date_repo):
    _commit(date_repo, "test_frozen.py", "from freezegun import freeze_time\nDUE = '" + _near(RUN_DAY) + "'\n")
    assert _dates_main(date_repo) == 0


@pytest.mark.parametrize("marker", ["# clock-frozen: dates feed a pure function", "# uses freezegun elsewhere",
                                    "# monkeypatch.setattr(mod, \"_now\", lambda: NOW)", "class _FrozenClock: pass"])
def test_no_comment_marker_and_no_frozen_class_alone_counts_as_a_freeze(date_repo, marker):
    # no comment marker counts as a freeze, only a real one
    _commit(date_repo, "test_marked.py", marker + "\nDUE = '" + _near(RUN_DAY) + "'\n")
    assert _dates_main(date_repo) == 1


def test_a_mock_patch_of_a_clock_is_a_real_freeze(tmp_path):
    f = tmp_path / "test_p.py"
    f.write_text("X = '" + _near(RUN_DAY) + "'\nwith mock.patch(\"app.thing._now\", return_value=NOW):\n    pass\n")
    assert cfd.hits(f, RUN_DAY) == []


def test_an_unreadable_added_file_counts_as_a_hit(date_repo, capsys):
    path = date_repo / "tests" / "test_bytes.py"
    path.write_bytes(b"X = '\xff\xfe'\n")
    _git(date_repo, "add", "-A")
    _git(date_repo, "commit", "-q", "-m", "bytes")
    assert _dates_main(date_repo) == 1
    assert f"{path}: cannot be read" in capsys.readouterr().out


def test_a_base_git_cannot_find_is_red(date_repo, capsys):
    assert cfd.main(["--today", RUN_DAY.isoformat(), "--base", "no-such-branch", "--repo", str(date_repo)]) == 1
    assert "RED: cannot read what this branch adds" in capsys.readouterr().out


def test_this_branch_adds_no_near_today_date(capsys):
    # The working tree's own changes (against HEAD, which every clone has) add no near-today date, today's date.
    # A pull request's check against its target branch belongs to CI, which knows that branch.
    assert cfd.main(["--base", "HEAD"]) == 0, capsys.readouterr().out


# --- the pass list names only build or test tools, never a later `added`, and notes ended entries ---------------


def test_a_package_not_named_in_requirements_dev_is_refused(tmp_path, capsys):
    assert run_check(tmp_path, [entry(package="not-a-dev-tool")]) == 1
    assert "not a build or test tool (not named in requirements-dev.txt)" in capsys.readouterr().out
    assert run_check(tmp_path, [entry(package="Other.Tool")]) == 0      # named, under another spelling


def test_a_package_reached_only_through_the_dev_files_include_is_refused(tmp_path):
    # `-r requirements.txt` is what ships; only the names requirements-dev.txt itself lists are build or test tools
    assert run_check(tmp_path, [entry(package="requirements.txt")]) == 1


def test_an_admin_tool_is_refused_even_when_dev_names_it(tmp_path, capsys):
    lst, lock = write_list(tmp_path, [entry(package="an-admin-tool")])
    (tmp_path / "requirements-dev.txt").write_text(DEV_TEXT + "an-admin-tool==1.0.0\n")
    assert cap.main(["check", "--list", str(lst), "--lock", str(lock), *files(tmp_path)]) == 1
    assert "an admin tool (requirements-admin.txt)" in capsys.readouterr().out


def test_added_later_than_today_is_refused(tmp_path, capsys):
    assert run_check(tmp_path, [entry(added="2025-03-02", ends="2025-03-10")], "--today", "2025-03-01") == 1
    assert "later than today" in capsys.readouterr().out
    assert run_check(tmp_path, [entry(added="2025-03-01", ends="2025-03-10")], "--today", "2025-03-01") == 0


def test_an_ended_entry_is_a_note_never_red(tmp_path, capsys):
    assert run_check(tmp_path, [entry()], "--today", "2025-03-20") == 0
    assert "note: GHSA-abcd-efgh-jkmn on some-test-tool ended 2025-03-15" in capsys.readouterr().out
    assert run_check(tmp_path, [entry()], "--today", "2025-03-10") == 0
    assert "note:" not in capsys.readouterr().out


def test_the_real_dev_and_admin_files_are_read():
    assert cap.canonical("pytest") in cap.named_in(ROOT / "requirements-dev.txt", missing_ok=False)
    assert cap.canonical("fastapi") not in cap.named_in(ROOT / "requirements-dev.txt", missing_ok=False)
    # No admin-only tools ship today, so the optional admin file is absent and reads as empty.
    assert not (ROOT / "requirements-admin.txt").exists()
    assert cap.named_in(ROOT / "requirements-admin.txt", missing_ok=True) == set()


@pytest.mark.parametrize("vid", ["MAL-2025-1234", "OSV-2025-77", "CVE-2025-1234567"])
def test_mal_osv_and_long_cve_ids_are_accepted_in_the_pass_list(tmp_path, vid):
    assert run_check(tmp_path, [entry(id=vid)]) == 0
