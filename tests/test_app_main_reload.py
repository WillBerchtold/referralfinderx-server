"""A test that reloads ``app.main`` leaves the original module behind it.

Limiter fixtures used to "restore" ``app.main`` by reloading it a second time, so
every later test in the same process met a different ``app.main.app`` and
``app.main.db_error_guard`` than the ones imported at collection. A test that compared the app's middleware
with ``db_error_guard`` failed only after test_hardening.py,
test_alerts.py or test_forgot_password.py ran in the same worker. See tests/_app_main.py."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import app.main as main

from ._app_main import reloaded_app_main

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_the_reloaded_module_is_fresh_and_the_original_comes_back(monkeypatch):
    original_app = main.app
    original_guard = main.db_error_guard
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    with reloaded_app_main() as module:
        assert module is main
        assert main.app is not original_app
        assert main.db_error_guard is not original_guard
    assert main.app is original_app
    assert main.db_error_guard is original_guard
    assert main.app.user_middleware[-1].kwargs.get("dispatch") is main.db_error_guard


def test_a_name_the_reload_adds_does_not_outlive_it():
    with reloaded_app_main() as module:
        module._fullcov_probe_only_in_the_reload = True
    assert not hasattr(main, "_fullcov_probe_only_in_the_reload")


def test_the_two_victims_pass_after_every_reloading_fixture_in_one_process():
    """The exact order that failed: each reloading fixture first, then both victims, in one
    serial pytest process (no xdist, so the order is the one given here)."""
    tests = [
        "tests/test_hardening.py::test_client_key_ignores_the_client_supplied_end_of_the_header",
        "tests/test_alerts.py::test_a_401_counts_and_a_success_does_not",
        "tests/test_forgot_password.py::test_five_a_minute_from_one_address",
        # This file's own first test asserts that the original app's innermost middleware is the
        # original module's db_error_guard, so it stands in as the victim.
        "tests/test_app_main_reload.py::test_the_reloaded_module_is_fresh_and_the_original_comes_back",
    ]
    env = dict(os.environ)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", *tests],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=300,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "4 passed" in out, out
