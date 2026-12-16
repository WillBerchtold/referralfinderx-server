"""A test worker's memory stays flat over a long run.

FastAPI 0.162 keeps the dependency callables it has seen in three lru caches (4,096 entries each,
fastapi.dependencies.models), so without help every test's `override_get_db` closure stays alive, and through it
that test's session, engine and SQLite page cache; a hosted CI worker then grows to gigabytes.
conftest.py's pytest_runtest_teardown clears those caches after every test. This check
fails if that clearing is lost, or if any other per-test object starts to pile up the same way:
tests/_memory_loop.py runs a long row of client tests in a fresh process, and between its warm-up test and its
last, open file descriptors and memory must stay under the ceilings below.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Measured over this check's tests 20-199: without the FastAPI cache clearing +258 MB and all 199 earlier
# sessions alive; with it +44 MB and none, but 150 dialects alive (the mappers' statement caches); with both
# clearings +9 MB, no session and 2 dialects. Without disposing each engine at teardown, open files grow too
# (+198 over 100 tests).
FD_CEILING = 10
MB_CEILING = 100
ALIVE_CEILING = 2
# Dialects alive at the last test: the app's own engine, this test's and a spare. Each ORM mapper's statement cache
# kept the last ~100 tests' dialects (about 1 MB each) until conftest empties it after every test.
DIALECT_CEILING = 3


def test_memory_stays_flat_over_a_long_run(tmp_path):
    out = tmp_path / "memory.jsonl"
    env = {**os.environ, "RFX_MEMORY_LOOP_OUT": str(out)}
    env.pop("PYTEST_XDIST_WORKER", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
         "-o", "tmp_path_retention_policy=failed", str(HERE / "_memory_loop.py")],
        cwd=HERE.parent, env=env, capture_output=True, text=True, timeout=600,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    first, last = (json.loads(line) for line in out.read_text().splitlines())
    fds = last["fds"] - first["fds"]
    mb = last["mb"] - first["mb"]
    assert last["alive"] <= ALIVE_CEILING, f"{last['alive']} earlier tests' sessions still alive after {last['i']} tests"
    assert last["dialects"] <= DIALECT_CEILING, f"{last['dialects']} SQLAlchemy dialects alive after {last['i']} tests"
    assert fds <= FD_CEILING, f"open files grew by {fds} over {last['i'] - first['i']} tests"
    assert mb <= MB_CEILING, f"memory grew by {mb:.0f} MB over {last['i'] - first['i']} tests"
