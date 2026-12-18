"""tests/test_ci_shard.py: the CI split runs every test file exactly once."""
from __future__ import annotations

import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

import ci_shard

ROOT = Path(__file__).resolve().parent.parent
IDS = [f"tests/test_{name}.py::t{i}" for name, n in (("a", 50), ("b", 30), ("c", 30), ("d", 10), ("e", 5))
       for i in range(n)]


def test_every_file_lands_in_exactly_one_group():
    counts = ci_shard.parse(IDS)
    groups = ci_shard.split(counts, 3)
    flat = [f for g in groups for f in g]
    assert sorted(flat) == sorted(counts) and len(flat) == len(set(flat))


def test_groups_are_balanced_largest_first():
    groups = ci_shard.split(ci_shard.parse(IDS), 3)
    sizes = [sum(ci_shard.parse(IDS)[f] for f in g) for g in groups]
    assert sizes == [50, 40, 35]


def test_the_split_is_the_same_every_time():
    counts = ci_shard.parse(reversed(IDS))
    assert ci_shard.split(counts, 3) == ci_shard.split(ci_shard.parse(IDS), 3)


@pytest.mark.parametrize("lines", [[], ["ERROR tests/test_x.py - ImportError"], ["no tests ran"]])
def test_a_collection_error_or_nothing_collected_stops_the_job(lines):
    with pytest.raises(SystemExit):
        ci_shard.parse(lines)


def test_the_cli_prints_one_group():
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "ci_shard.py"), "1", "3"], input="\n".join(IDS),
                         capture_output=True, text=True, check=True).stdout.split()
    assert out == ["tests/test_a.py"]


def test_a_shard_outside_the_count_is_refused():
    with pytest.raises(SystemExit):
        ci_shard.main(["ci_shard.py", "4", "3"])


def test_more_groups_than_files_leaves_empty_groups_not_errors():
    groups = ci_shard.split(Counter({"tests/test_a.py": 1}), 3)
    assert groups == [["tests/test_a.py"], [], []]
