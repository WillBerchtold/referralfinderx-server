"""Mount a router on the process-wide FastAPI app for one test, and undo ALL of it afterwards.

Several fixtures mount a router on the shared ``app.main.app`` and used to undo that by
restoring the route list alone. But ``include_router`` also wraps the app's ``lifespan_context`` in one more
merged lifespan (FastAPI's ``_merge_lifespan_context``) and appends the router's startup and
shutdown handlers. Restoring only the routes left one extra lifespan layer per test, for the
life of the process; in a serial run (CI's ``python -m pytest -q``) about 500 of them made
every later ``TestClient(app)`` fail its lifespan startup with ``RecursionError``.

    before = router_snapshot(app)
    app.include_router(some_module.router)
    ...
    router_restore(app, before)
"""
from __future__ import annotations


def router_snapshot(app) -> tuple:
    router = app.router
    return (
        list(router.routes),
        router.lifespan_context,
        list(router.on_startup),
        list(router.on_shutdown),
    )


def router_restore(app, snapshot: tuple) -> None:
    routes, lifespan_context, on_startup, on_shutdown = snapshot
    router = app.router
    router.routes[:] = routes
    router.lifespan_context = lifespan_context
    router.on_startup[:] = on_startup
    router.on_shutdown[:] = on_shutdown
    # FastAPI caches the OpenAPI schema by a routes version that include_router bumps; the
    # restore changed the routes too, so say so.
    mark_changed = getattr(router, "_mark_routes_changed", None)
    if mark_changed is not None:
        mark_changed()
    # The cached schema is dropped outright as well: on the FastAPI version in use the routes-version
    # bump above did not by itself stop app.openapi() describing a mount that had been undone.
    app.openapi_schema = None
