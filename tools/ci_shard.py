"""ci_shard.py: split the test files into N groups of about equal size for CI.

    python -m pytest --collect-only -q | python tools/ci_shard.py SHARD COUNT

Reads the collected test ids on stdin, counts tests per file and deals the
files out largest first, each to the group with the fewest tests so far
(ties to the lowest group). Prints group SHARD's files (1-based), one per
line. Deterministic, so every CI job computes the same split and each file
runs in exactly one job. Fails on a collection error line or an empty
collection rather than running nothing.
"""
from __future__ import annotations

import sys
from collections import Counter


def parse(lines) -> Counter:
    counts: Counter = Counter()
    for line in lines:
        line = line.strip()
        if line.startswith("ERROR") or " ERROR " in line:
            raise SystemExit(f"collection error: {line}")
        if "::" in line:
            counts[line.split("::", 1)[0]] += 1
    if not counts:
        raise SystemExit("no tests collected")
    return counts


def split(counts: Counter, n: int) -> list[list[str]]:
    groups: list[list[str]] = [[] for _ in range(n)]
    sizes = [0] * n
    for path, k in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        i = min(range(n), key=lambda g: (sizes[g], g))
        groups[i].append(path)
        sizes[i] += k
    return [sorted(g) for g in groups]


def main(argv: list[str]) -> int:
    shard, count = int(argv[1]), int(argv[2])
    if not 1 <= shard <= count:
        raise SystemExit(f"shard {shard} is not between 1 and {count}")
    print("\n".join(split(parse(sys.stdin), count)[shard - 1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
