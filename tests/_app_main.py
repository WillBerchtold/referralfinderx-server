"""A fresh copy of ``app.main`` for one test, and the ORIGINAL one back afterwards.

Three fixtures (test_alerts.py's and test_hardening.py's ``limiter``, test_forgot_password.py's
``limited_client``) reload ``app.main`` with the rate limiter on. They used to "restore" by
reloading it a second time -- which builds yet another FastAPI app and another set of
module-level functions, so for the rest of the process ``app.main.app`` and
``app.main.db_error_guard`` were no longer the objects ``conftest.py`` and every test module
imported at collection time. A test saw that as an order-dependent failure: a test that
compared the original app's middleware with the reloaded module's ``db_error_guard`` found
different function objects.

``reloaded_app_main`` reloads once and, on exit, puts the module's original namespace back,
so after the fixture ``app.main`` is exactly what it was before it.
"""
from __future__ import annotations

import importlib
from contextlib import contextmanager


@contextmanager
def reloaded_app_main():
    import app.main as main

    original = dict(vars(main))
    try:
        yield importlib.reload(main)
    finally:
        for name in [n for n in vars(main) if n not in original]:
            delattr(main, name)
        vars(main).update(original)
