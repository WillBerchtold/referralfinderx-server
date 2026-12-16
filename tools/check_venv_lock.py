"""
The venv check: the python it runs (PYTHON=..., else python3) has exactly the versions
requirements.lock pins. A local green run on a venv that drifted from the lock proves nothing about the tree a
deployment installs, so it refuses (exit 2) and names each package that differs.

Fails, naming the package, on:
  - a pinned package that is not installed in that python;
  - a pinned package installed at another version.
Lines whose `; marker` does not hold on this machine (colorama on Windows) are skipped. Packages the venv has beyond
the lock (pytest, pip-audit, the dev tools) are fine.

    python tools/check_venv_lock.py requirements.lock
Exit: 0 every pin matches, 1 something differs, 2 the lock cannot be read.
"""
import argparse
import re
import sys
from importlib import metadata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_lock_hashes import PIN, logical_lines  # noqa: E402 (same folder)

try:
    from packaging.markers import Marker
except ImportError:  # a venv without packaging still has pip's copy
    from pip._vendor.packaging.markers import Marker


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(text: str):
    """[(name, version)] for every lock line whose marker holds here."""
    out = []
    for _, line in logical_lines(text):
        spec = line.split(" --hash")[0].strip()
        req, _, marker = spec.partition(";")
        if marker.strip() and not Marker(marker.strip()).evaluate():
            continue
        m = PIN.match(req.strip())
        if m:
            out.append((m.group(1), m.group(3)))
    return out


def installed() -> dict:
    """{canonical name: version} of this python's distributions."""
    out = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            out.setdefault(canonical(name), dist.version)
    return out


def check(text: str, have: dict):
    """(ok, report lines)."""
    lines = []
    for name, want in pins(text):
        got = have.get(canonical(name))
        if got is None:
            lines.append(f"{name}: lock {want}, not installed")
        elif got != want:
            lines.append(f"{name}: lock {want}, installed {got}")
    return not lines, lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("lock")
    args = ap.parse_args(argv)
    try:
        text = Path(args.lock).read_text(encoding="utf-8")
    except OSError as e:
        print(f"check_venv_lock: cannot read {args.lock}: {e}", file=sys.stderr)
        return 2
    ok, lines = check(text, installed())
    if ok:
        print(f"check_venv_lock: {sys.executable} matches {args.lock}")
        return 0
    print(f"check_venv_lock: {sys.executable} does not match {args.lock} ({len(lines)} differ):", file=sys.stderr)
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    print(f"  fix: {sys.executable} -m pip install -r {args.lock}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
