"""
The API's dependency-audit pass list, and the audit that reads it.

A pass lets the audit pass one High advisory in a build or test tool, with no patched release, for up to 14 days. It
is data, not code: tools/audit_passes.json, {"passes": [{id, package, reason, added, ends}]}, changed only by a
reviewed pull request that edits the list and nothing else. This tool enforces the limits in code, so a
pass that breaks them fails the light checks:

  - an entry has exactly those five fields: an advisory id (GHSA / PYSEC / CVE / MAL / OSV), a package name, a
    reason (1 to 200 printable characters), and two dates, `added` no later than the run date, `ends` no earlier
    than `added` and at most 14 days after it;
  - the package does not ship: it is not pinned in requirements.lock (the runtime audit must stay clean);
  - the package is a build or test tool: it is named in requirements-dev.txt itself (not only through its
    `-r requirements.txt`), and not in requirements-admin.txt (an admin tool is not a build or test tool);
  - no advisory and package appear twice.
An entry that has ended is printed as a note (delete it); it passes nothing.
The audit reads requirements.lock, so the API's dev and test tools are not audited by default: a pass has nothing
to apply to until they are.

    python tools/check_audit_passes.py check  [--list F] [--lock F] [--dev F] [--admin F] [--today D]
        the list's own rules (offline; a light check).
    python tools/check_audit_passes.py apply REPORT [--list F] [--lock F] [--today D]
        judge a pip-audit JSON report: a finding on a package that ships is red whatever the list says; a finding
        on another package passes only while an entry names its id (or an alias) and package, the entry has not
        ended, and the finding has no patched release (a fix version makes it red: bump instead).
    python tools/check_audit_passes.py audit [--python PY] [-r REQ] [--list F] [--lock F] [--today D]
        run `PY -m pip_audit -r REQ -f json -o <temp>` (REQ default requirements.lock, the tree that ships) and
        apply the list to its report. A pip-audit that wrote no readable report is red.
    python tools/check_audit_passes.py active [--list F] [--lock F] [--today D]
        print the entries still running as JSON [{id, package, ends}], for a status display.

Exit: 0 green, 1 red (each reason named), 2 bad arguments.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_lock_hashes import logical_lines  # noqa: E402 (same folder)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIST = ROOT / "tools" / "audit_passes.json"
DEFAULT_LOCK = ROOT / "requirements.lock"
DEFAULT_DEV = ROOT / "requirements-dev.txt"
DEFAULT_ADMIN = ROOT / "requirements-admin.txt"
ENTRY_KEYS = frozenset({"id", "package", "reason", "added", "ends"})
ID_RE = re.compile(r"GHSA-[0-9a-z]{4}-[0-9a-z]{4}-[0-9a-z]{4}|PYSEC-[0-9]{4}-[0-9]{1,7}|CVE-[0-9]{4}-[0-9]{4,7}"
                   r"|MAL-[0-9]{4}-[0-9]{1,7}|OSV-[0-9]{4}-[0-9]{1,7}")  # a malicious-package id is never dropped
PACKAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
REASON_MAX = 200
MAX_DAYS = timedelta(days=14)


class Red(Exception):
    pass


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def shipped(lock: Path) -> set[str]:
    """The canonical names pinned in the lock: what ships."""
    try:
        text = lock.read_text(encoding="utf-8")
    except OSError as exc:
        raise Red(f"cannot read {lock}: {type(exc).__name__}") from None
    names = set()
    for _, line in logical_lines(text):
        spec = line.split(" --hash")[0].split(";")[0].strip()
        if "==" in spec:
            names.add(canonical(spec.split("==")[0].split("[")[0].strip()))
    if not names:
        raise Red(f"{lock} pins nothing")
    return names


def named_in(req: Path, *, missing_ok: bool) -> set[str]:
    """The canonical names a requirements file lists itself (its `-r` / `-c` includes and options are not read)."""
    try:
        text = req.read_text(encoding="utf-8")
    except OSError as exc:
        if missing_ok:
            return set()
        raise Red(f"cannot read {req}: {type(exc).__name__}") from None
    names = set()
    for _, line in logical_lines(text):
        spec = line.split("#")[0].split(" --hash")[0].split(";")[0].strip()
        if not spec or spec.startswith("-"):
            continue
        m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec)
        if m:
            names.add(canonical(m.group(0)))
    return names


def _day(value) -> date:
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ValueError
    return date.fromisoformat(value)


def load(path: Path, lock: Path, dev: Path = DEFAULT_DEV, admin: Path = DEFAULT_ADMIN,
         today: date | None = None) -> list[dict]:
    """The list's entries, each checked; Red naming every refused entry."""
    today = today or date.today()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Red(f"cannot read {path}: {type(exc).__name__}") from None
    if not isinstance(data, dict) or set(data) != {"passes"} or not isinstance(data["passes"], list):
        raise Red(f'{path}: the list must be exactly {{"passes": [...]}}')
    ships = shipped(lock)
    dev_tools, admin_tools = named_in(dev, missing_ok=False), named_in(admin, missing_ok=True)
    problems, seen, out = [], set(), []
    for n, e in enumerate(data["passes"], 1):
        where = f"{path.name} entry {n}"
        if not isinstance(e, dict) or set(e) != ENTRY_KEYS:
            problems.append(f"{where}: needs exactly the fields {sorted(ENTRY_KEYS)}")
            continue
        if not isinstance(e["id"], str) or not ID_RE.fullmatch(e["id"]):
            problems.append(f"{where}: id must be a GHSA, PYSEC, CVE, MAL or OSV id")
        if not isinstance(e["package"], str) or not PACKAGE_RE.fullmatch(e["package"]):
            problems.append(f"{where}: package must be a package name")
        elif canonical(e["package"]) in ships:
            problems.append(f"{where}: {e['package']} ships (pinned in {lock.name}); the runtime audit allows no pass")
        elif canonical(e["package"]) in admin_tools:
            problems.append(f"{where}: {e['package']} is an admin tool ({admin.name}), not a build or test tool")
        elif canonical(e["package"]) not in dev_tools:
            problems.append(f"{where}: {e['package']} is not a build or test tool (not named in {dev.name})")
        if (not isinstance(e["reason"], str) or not 1 <= len(e["reason"]) <= REASON_MAX
                or not e["reason"].isprintable()):
            problems.append(f"{where}: reason must be 1 to {REASON_MAX} printable characters")
        try:
            added, ends = _day(e["added"]), _day(e["ends"])
        except ValueError:
            problems.append(f"{where}: added and ends must be real dates, YYYY-MM-DD")
        else:
            if added > today:
                problems.append(f"{where}: added {added} is later than today ({today})")
            if ends < added:
                problems.append(f"{where}: ends before it was added")
            elif ends - added > MAX_DAYS:
                problems.append(f"{where}: ends {(ends - added).days} days after it was added; at most 14 days")
        key = (str(e["id"]), canonical(str(e["package"])))
        if key in seen:
            problems.append(f"{where}: {e['id']} on {e['package']} is listed twice")
        seen.add(key)
        out.append(e)
    if problems:
        raise Red("\n".join(problems))
    return out


def active(entries: list[dict], today: date) -> list[dict]:
    return [e for e in entries if _day(e["added"]) <= today <= _day(e["ends"])]


def ended_notes(entries: list[dict], today: date) -> list[str]:
    return [f"note: {e['id']} on {e['package']} ended {e['ends']}; it passes nothing (delete the entry)"
            for e in entries if _day(e["ends"]) < today]


def judge(report_path: Path, entries: list[dict], lock: Path, today: date) -> list[str]:
    """[lines]: each finding passed; Red naming every finding that is not."""
    try:
        data = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Red(f"the audit report cannot be read ({type(exc).__name__}): nothing is proven") from None
    if not isinstance(data, dict) or not isinstance(data.get("dependencies"), list):
        raise Red("the audit report has no dependencies list: nothing is proven")
    ships, running = shipped(lock), active(entries, today)
    red, passed = [], []
    for d in data["dependencies"]:
        if not isinstance(d, dict) or not isinstance(d.get("name"), str):
            raise Red("the audit report holds an entry with no package name")
        name = canonical(d["name"])
        for v in d.get("vulns") or []:
            ids = {v.get("id"), *(v.get("aliases") or [])}
            fixes = [str(f) for f in v.get("fix_versions") or []]
            what = f"{v.get('id')} on {d['name']} {d.get('version', '')}".rstrip()
            if name in ships:
                red.append(f"{what}: it ships, so no pass applies" + (f" (fix: {', '.join(fixes)})" if fixes else ""))
                continue
            entry = next((e for e in running if e["id"] in ids and canonical(e["package"]) == name), None)
            if entry is None:
                red.append(f"{what}: not on the pass list (or its pass has ended)")
            elif fixes:
                red.append(f"{what}: has a patched release {', '.join(fixes)}; bump it, the pass does not apply")
            else:
                passed.append(f"{what}: passed until {entry['ends']} ({entry['reason']})")
    if red:
        raise Red("\n".join(red + passed))
    return passed


def run_audit(python: str, req: Path, entries: list[dict], lock: Path, today: date) -> list[str]:
    fd, out = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        os.unlink(out)  # pip-audit writes it; a run that writes nothing leaves nothing to read
        proc = subprocess.run([python, "-m", "pip_audit", "-r", str(req), "-f", "json", "-o", out])
        if proc.returncode not in (0, 1) or not os.path.exists(out):
            raise Red(f"pip-audit exited {proc.returncode} with no report: nothing is proven")
        return judge(Path(out), entries, lock, today)
    finally:
        if os.path.exists(out):
            os.unlink(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "apply", "audit", "active"):
        p = sub.add_parser(name)
        p.add_argument("--list", default=str(DEFAULT_LIST))
        p.add_argument("--lock", default=str(DEFAULT_LOCK))
        p.add_argument("--dev", default=str(DEFAULT_DEV))
        p.add_argument("--admin", default=str(DEFAULT_ADMIN))
        p.add_argument("--today")
        if name == "apply":
            p.add_argument("report")
        if name == "audit":
            p.add_argument("--python", default=sys.executable)
            p.add_argument("-r", dest="req", default=str(DEFAULT_LOCK))
    args = ap.parse_args(argv)
    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
    except ValueError:
        print("check_audit_passes: --today must be YYYY-MM-DD", file=sys.stderr)
        return 2
    lock = Path(args.lock)
    try:
        entries = load(Path(args.list), lock, Path(args.dev), Path(args.admin), today)
        for note in ended_notes(entries, today):  # `active` prints JSON the Mac reads: its notes go to stderr
            print(note, file=sys.stderr if args.cmd == "active" else sys.stdout)
        if args.cmd == "check":
            print(f"check_audit_passes: ok ({len(entries)} pass(es), each within 14 days and outside what ships)")
        elif args.cmd == "active":
            print(json.dumps([{"id": e["id"], "package": e["package"], "ends": e["ends"]}
                              for e in active(entries, today)]))
        else:
            lines = (judge(Path(args.report), entries, lock, today) if args.cmd == "apply"
                     else run_audit(args.python, Path(args.req), entries, lock, today))
            for line in lines:
                print(line)
            print(f"check_audit_passes: audit green ({len(lines)} finding(s) passed by the list)")
    except Red as exc:
        print(str(exc))
        print("check_audit_passes: RED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
