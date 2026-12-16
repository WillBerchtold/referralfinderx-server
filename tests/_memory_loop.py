"""The long run behind tests/test_memory_ceiling.py; not collected on its own (no test_ prefix).

LOOPS tests in a row, each with its own `client` (so its own db_session, engine and dependency override), one
request each, the shape of most of the suite. At the start of test WARM and of the last test (every earlier
test torn down by then) it writes this process's memory, open file descriptors, the number of earlier tests'
sessions still alive and the number of SQLAlchemy dialects alive (one per engine ever built, unless freed) to
$RFX_MEMORY_LOOP_OUT.
"""
import ctypes
import gc
import json
import os
import resource
import sys
import weakref

import pytest
from sqlalchemy.engine.default import DefaultDialect

from .conftest import auth_headers

LOOPS = int(os.environ.get("RFX_MEMORY_LOOP_N", "200"))
WARM = 20

# One weak reference per test's session: a session a finished test leaves reachable stays alive here.
_sessions: list = []


def _memory_mb() -> float:
    """Memory this process holds now: resident on Linux; the physical footprint on macOS, which also counts
    compressed pages (macOS compresses an idle process, so resident alone hides growth there)."""
    if sys.platform.startswith("linux"):
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    if sys.platform == "darwin":
        buf = (ctypes.c_uint64 * 40)()
        libc = ctypes.CDLL("/usr/lib/libproc.dylib")
        # proc_pid_rusage(pid, RUSAGE_INFO_V2, buf): 16-byte uuid, then u64 fields; phys_footprint is the 8th.
        if libc.proc_pid_rusage(os.getpid(), 2, ctypes.byref(buf)) == 0:
            return buf[2 + 7] / 2**20
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20


def _open_fds() -> int:
    for d in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(d):
            return len(os.listdir(d))
    return -1


@pytest.mark.parametrize("i", range(LOOPS))
def test_one_request(i, client, db_session):
    if i in (WARM, LOOPS - 1):
        gc.collect()
        alive = sum(ref() is not None for ref in _sessions)
        dialects = sum(isinstance(o, DefaultDialect) for o in gc.get_objects())
        with open(os.environ["RFX_MEMORY_LOOP_OUT"], "a") as f:
            f.write(json.dumps({"i": i, "mb": _memory_mb(), "fds": _open_fds(), "alive": alive,
                                "dialects": dialects}) + "\n")
    _sessions.append(weakref.ref(db_session))
    r = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert r.status_code == 200
