"""The background loops that run inside the API process, started and stopped with it (app/main.py `lifespan`)."""
import asyncio
import contextlib
import logging

from fastapi import FastAPI

from . import map_places, scheduled_closures

# The name these start lines have always carried, so a log filter on it keeps matching.
logger = logging.getLogger("app.main")


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """Background loops that run inside this process, each cancelled on shutdown."""
    # The hourly pass that closes each office on its approved day
    # (app/scheduled_closures.py). On unless SCHEDULED_CLOSURES=0, read at start-up; the test suite sets it to 0
    # (tests/conftest.py) and a test that wants the loop asks for it. Cancelled on shutdown.
    closures = None
    if scheduled_closures.enabled():
        closures = asyncio.create_task(scheduled_closures.run_forever())
        logger.info("Scheduled closures started (hourly)")
    # The pass that places offices on the map from their street addresses (app/map_places.py), for the clinics
    # whose Master turned the map on. Off for the whole server when ADDRESS_LOOKUPS=0 (the test suite sets it).
    places = None
    if map_places.allowed():
        places = asyncio.create_task(map_places.run_forever())
        logger.info("Address lookups started")
    try:
        yield
    finally:
        for task in (closures, places):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
