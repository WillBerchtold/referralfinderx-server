"""
The `pinned-hashes` CI check: requirements.lock pins every package exactly, and its hashes, when it carries them,
are the ones PyPI publishes for that exact version.

Fails, naming the package, on:
  - a package line that is not `name==version` (an optional `; marker` is kept), a direct URL or VCS reference, an
    editable install, or an extra or replaced package index;
  - hashes on some lines and not on others (pip's hash mode is all or nothing);
  - a hash that is not one of the files PyPI lists for that name and version (a hash left from another version);
  - with --require-hashes, any line without a hash.

Why PyPI's own file list and not `pip install --dry-run --require-hashes`: pip checks only the one file it would
install on this machine, so a stale hash for another platform's wheel passes it; PyPI's JSON lists every file's
sha256 for the version. --offline skips that lookup (the pin and all-or-nothing checks still run).

    python tools/check_lock_hashes.py requirements.lock [--require-hashes] [--offline]
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9,._-]+\])?==([A-Za-z0-9.+!_-]+)$")
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
FORBIDDEN_OPTIONS = ("-e", "--editable", "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
                     "--trusted-host")


def logical_lines(text: str):
    """(first line number, joined text) for every requirement, comments dropped, `\\` continuations joined."""
    buf, start = "", None
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if start is None:
            start = n
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        if buf.strip():
            yield start, " ".join(buf.split())
        buf, start = "", None
    if buf.strip():
        yield start, " ".join(buf.split())


def pypi_digests(name: str, version: str, pauses=(2, 8)) -> set:
    """PyPI's sha256 list for this version. A timeout or a server fault is asked again after each pause; an answer
    such as 404 is final."""
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    for pause in (*pauses, None):
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 (fixed https host)
                data = json.load(resp)
            break
        except OSError as exc:  # URLError, HTTPError and a timeout are all OSErrors
            if pause is None or (isinstance(exc, urllib.error.HTTPError) and exc.code < 500):
                raise
            time.sleep(pause)
    return {f["digests"]["sha256"] for f in data.get("urls", []) if f.get("digests", {}).get("sha256")}


def check(text: str, fetch=pypi_digests, require_hashes: bool = False, offline: bool = False):
    """(ok, report lines)."""
    failures, packages = [], []
    for n, line in logical_lines(text):
        first = line.split()[0]
        if first.startswith("-") and not first.startswith("--hash"):
            option = first.split("=", 1)[0]
            why = "an extra or replaced package index" if option in FORBIDDEN_OPTIONS[2:] else (
                "an editable install" if option in FORBIDDEN_OPTIONS[:2] else f"the option {option}")
            failures.append(f"line {n}: {why} ({line[:60]})")
            continue
        # A marker sits between the pin and its hashes (`name==1.0 ; sys_platform == 'win32' --hash=...`).
        hashes = HASH.findall(line)
        spec = HASH.sub("", line).partition(";")[0].strip()
        if "://" in spec or spec.startswith("git+") or " @ " in f" {spec} ":
            failures.append(f"line {n}: a direct reference, not a pinned package from the index ({spec[:60]})")
            continue
        m = PIN.match(spec.replace(" ", ""))
        if not m or "*" in spec:
            failures.append(f"line {n}: {spec.split()[0] if spec else line[:40]} is not pinned as name==version")
            continue
        packages.append((n, m.group(1).lower(), m.group(3), hashes))

    with_hash = [p for p in packages if p[3]]
    if with_hash or require_hashes:
        for n, name, version, hashes in packages:
            if not hashes:
                failures.append(f"line {n}: {name}=={version} has no --hash"
                                + ("" if require_hashes else " while other lines do (pip's hash mode is all or nothing)"))
    if with_hash and not offline:
        for n, name, version, hashes in with_hash:
            try:
                published = fetch(name, version)
            except Exception as exc:  # noqa: BLE001 (any lookup failure is a failed check, named)
                failures.append(f"line {n}: {name}=={version}: could not read PyPI's file list ({exc})")
                continue
            stale = [h for h in hashes if h not in published]
            if stale:
                failures.append(f"line {n}: {name}=={version} has {len(stale)} hash(es) PyPI does not list for this "
                                f"version (first {stale[0][:12]}...)")
    summary = (f"lock check: {len(packages)} packages pinned with ==; hashes on {len(with_hash)} of {len(packages)}"
               + ("" if with_hash else " (the lock carries none)")
               + ("" if not with_hash or offline or failures else "; every hash is one PyPI lists for its version")
               + f"; {len(failures)} failures")
    return not failures, failures + [summary]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument("lock")
    parser.add_argument("--require-hashes", action="store_true")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)
    ok, lines = check(Path(args.lock).read_text(), require_hashes=args.require_hashes, offline=args.offline)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
