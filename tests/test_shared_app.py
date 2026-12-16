"""Mounting a router on the shared app for one test leaves nothing
behind -- not the routes, and not the extra lifespan layer ``include_router`` wraps around the
app. Restoring only the routes let ~500 such tests stack ~500 lifespan layers in one serial
process, after which every ``TestClient(app)`` failed startup with RecursionError. See tests/_shared_app.py."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter
from fastapi.testclient import TestClient

import app.main as main_module

from ._shared_app import router_restore, router_snapshot

TESTS_DIR = Path(__file__).resolve().parent

# A router that is never mounted at import: a stand-in for the routers a fixture mounts for one test.
_PROBE_PREFIX = "/zz-shared-app-probe"
probe_router = APIRouter(prefix=_PROBE_PREFIX)


@probe_router.get("/ping")
def _probe_ping():
    return {"ok": True}


def _probe_paths(app) -> list[str]:
    return [p for p in app.openapi()["paths"] if p.startswith(_PROBE_PREFIX)]


def test_a_mount_and_restore_leaves_the_shared_app_exactly_as_it_was():
    app = main_module.app
    lifespan, routes = app.router.lifespan_context, list(app.routes)
    before = router_snapshot(app)
    app.include_router(probe_router)
    assert app.router.lifespan_context is not lifespan  # what include_router does
    assert _probe_paths(app)
    router_restore(app, before)
    assert app.router.lifespan_context is lifespan
    assert list(app.routes) == routes
    assert _probe_paths(app) == []  # the OpenAPI cache is not left describing the mount


def test_six_hundred_fixture_cycles_still_start_the_app():
    """More mounts than the ~500 that used to exhaust the stack; the app still starts."""
    app = main_module.app
    lifespan = app.router.lifespan_context
    for _ in range(600):
        before = router_snapshot(app)
        app.include_router(probe_router)
        router_restore(app, before)
    assert app.router.lifespan_context is lifespan
    with TestClient(app):
        pass


_SHARED_MOUNT = re.compile(r"^\s*(app|main_module\.app)\.include_router\(", re.MULTILINE)


def test_every_shared_app_mount_in_the_suite_restores_through_the_helper():
    """A fixture that mounts on the shared app (``app`` imported from app.main, or
    ``main_module.app``) must snapshot and restore through tests/_shared_app.py, not by
    resetting the route list alone. Test files that build their own ``FastAPI()`` and mount
    on it are not the shared app and are not counted."""
    offenders = []
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        source = path.read_text(encoding="utf-8-sig")
        if not _SHARED_MOUNT.search(source):
            continue
        if re.search(r"^\s*app\s*=\s*FastAPI\(", source, re.MULTILINE) and "main_module.app.include_router" not in source \
                and "from app.main import app" not in source:
            continue
        if ".router.routes[:] = before" in source or "router_restore(" not in source:
            offenders.append(path.name)
    assert offenders == [], offenders
