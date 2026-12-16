"""
A light check: a test whose date literal sits near today goes red the day the calendar reaches it. The check refuses a near-today date literal (from 14 days before to 60 days
after the run date) that the branch ADDS, in a test file that does not freeze the clock, naming file and line.

What the branch adds: the lines `git diff <merge base>` shows as added, where the merge base is HEAD's with the
release branch (--base, default origin/master), working-tree changes included, plus every line of a new untracked
test file. The whole tree's count of near-today dates in unfrozen files is printed as information, never red;
`--all` makes the whole tree red instead.

Date literals read: an ISO date "YYYY-MM-DD" anywhere on a line that is not only a comment, and date(Y, M, D) /
datetime(Y, M, D ...) calls. A file freezes the clock only by a real freeze on a code line (never a comment, so no
comment marker counts): freezegun or time_machine, or a monkeypatch / mock.patch of a clock name (now, _now, utcnow,
_utc_now, db_now, today, today_eastern, clock, _clock, datetime, date, time, monotonic) by attribute or dotted string.
A file that cannot be read counts as a hit (fail closed), and so does a git that cannot name the added lines.

    python tools/check_fixed_dates.py [--today YYYY-MM-DD] [--base REF] [--repo DIR] [--all] [ROOT ...]
        (default ROOT: tests)
Exit: 0 none added, 1 a near-today date added in a file with no frozen clock (each named), or git could not read
the branch, 2 bad arguments.
Other repositories may keep their own copy of this file (a copy, not an import).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

BEFORE = timedelta(days=14)
AFTER = timedelta(days=60)
DEFAULT_BASE = "origin/master"
REPO = Path(__file__).resolve().parents[1]

ISO_RE = re.compile(r"(?<![0-9])(20[0-9]{2})-([01][0-9])-([0-3][0-9])(?![0-9])")
CALL_RE = re.compile(r"\b(?:date|datetime)\(\s*(20[0-9]{2})\s*,\s*([0-9]{1,2})\s*,\s*([0-9]{1,2})\b")
CLOCK_NAMES = r"(?:_?now|_?utcnow|_utc_now|db_now|_?today|today_eastern|_?clock|datetime|date|time|monotonic)"
FREEZE_MARKERS = (
    re.compile(r"\bfreeze_time\b|\bfreezegun\b|\btime_machine\b"),
    re.compile(r"monkeypatch\.setattr\(\s*[\w.]+\s*,\s*[\"']" + CLOCK_NAMES + r"[\"']"),
    re.compile(r"monkeypatch\.setattr\(\s*[\"'][\w.]+\." + CLOCK_NAMES + r"[\"']"),
    re.compile(r"\bpatch(?:\.object)?\(\s*[\"'][\w.]+\." + CLOCK_NAMES + r"[\"']"),
    re.compile(r"\bpatch\.object\(\s*[\w.]+\s*,\s*[\"']" + CLOCK_NAMES + r"[\"']"),
)
HUNK_RE = re.compile(r"^@@ -[0-9,]+ \+([0-9]+)(?:,([0-9]+))? @@")


class GitError(Exception):
    pass


def _code_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]


def freezes_clock(text: str) -> bool:
    """A real freeze on a code line; a comment never counts."""
    code = "\n".join(_code_lines(text))
    return any(m.search(code) for m in FREEZE_MARKERS)


def _dates(line: str):
    for rx in (ISO_RE, CALL_RE):
        for m in rx.finditer(line):
            try:
                yield m.group(0), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue  # not a real date (2026-13-40): not a calendar literal


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def hits(path: Path, today: date, only: set[int] | None = None) -> list[tuple[int, str]]:
    """[(line number, literal)] of the dates near `today` in a file that does not freeze the clock; `only` limits
    them to those line numbers (the added lines). An unreadable file is one hit at line 0."""
    text = _read(path)
    if text is None:
        return [(0, "(the file cannot be read)")]
    if freezes_clock(text):
        return []
    lo, hi = today - BEFORE, today + AFTER
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if (only is not None and n not in only) or line.lstrip().startswith("#"):
            continue
        for literal, d in _dates(line):
            if lo <= d <= hi:
                out.append((n, literal))
    return out


def _files(roots: list[Path]) -> list[Path]:
    out = []
    for root in roots:
        out.extend([root] if root.is_file() else sorted(root.rglob("*.py")))
    return out


def scan(roots: list[Path], today: date) -> list[tuple[Path, int, str]]:
    """The whole tree's hits (information, or red with --all)."""
    return [(p, n, lit) for p in _files(roots) for n, lit in hits(p, today)]


def _git(repo: Path, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace",
                              timeout=60)  # a file's bytes need not be UTF-8: the file itself is read (and named) below
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]}: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def added_lines(repo: Path, base: str, roots: list[str]) -> dict[Path, set[int]]:
    """{file: added line numbers} since the merge base of HEAD and `base`, working tree included, for .py files under
    `roots`; a new untracked file counts whole."""
    mb = _git(repo, "merge-base", "HEAD", base).strip()
    diff = _git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=AMR", mb, "--", *roots)
    out: dict[Path, set[int]] = {}
    current: Path | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[4:]
            current = None if name == "/dev/null" else repo / (name[2:] if name.startswith("b/") else name)
        elif current is not None and (m := HUNK_RE.match(line)):
            start, count = int(m.group(1)), int(m.group(2) or 1)
            out.setdefault(current, set()).update(range(start, start + count))
    for name in _git(repo, "ls-files", "--others", "--exclude-standard", "--", *roots).splitlines():
        path = repo / name
        text = _read(path)
        out[path] = set(range(1, (len(text.splitlines()) if text is not None else 0) + 1))
    return {p: ns for p, ns in out.items() if p.suffix == ".py" and ns}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--today", help="the run date (default: this machine's date)")
    ap.add_argument("--base", default=DEFAULT_BASE, help=f"the release branch (default {DEFAULT_BASE})")
    ap.add_argument("--repo", default=str(REPO), help="the checkout (default: the one holding this tool)")
    ap.add_argument("--all", action="store_true", help="every near-today date in the tree is red")
    ap.add_argument("roots", nargs="*", default=["tests"])
    args = ap.parse_args(argv)
    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
    except ValueError:
        print("check_fixed_dates: --today must be YYYY-MM-DD", file=sys.stderr)
        return 2
    repo = Path(args.repo)
    roots = [Path(r) if Path(r).is_absolute() else repo / r for r in args.roots]
    whole = scan(roots, today)
    if args.all:
        found = whole
    else:
        print(f"check_fixed_dates: {len(whole)} near-today date(s) in the whole tree (information only, never red)")
        try:
            added = added_lines(repo, args.base, [str(r) for r in roots])
        except GitError as exc:
            print(f"check_fixed_dates: RED: cannot read what this branch adds since {args.base}: {exc}")
            return 1
        found = [(p, n, lit) for p, ns in sorted(added.items()) for n, lit in hits(p, today, ns)]
    for path, n, literal in found:
        if n == 0:
            print(f"{path}: cannot be read, so its dates cannot be checked")
        else:
            print(f"{path}:{n}: date {literal} is within 14 days before to 60 days after {today}, "
                  f"and the file does not freeze the clock")
    scope = "in the tree" if args.all else f"added since {args.base}"
    if found:
        print(f"check_fixed_dates: {len(found)} near-today date(s) {scope}; freeze the clock in the file "
              f"(freezegun, time_machine or a monkeypatched clock) or move the date", file=sys.stderr)
        return 1
    print(f"check_fixed_dates: ok (no unfrozen date near {today} {scope})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
