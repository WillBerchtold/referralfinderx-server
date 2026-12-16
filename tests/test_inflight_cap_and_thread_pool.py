"""The server under load.

On a small instance (0.5 CPU), unbounded load stalls the server: requests
holding one of the 15 database connections wait behind thousands of new
arrivals for a thread-pool thread, every checkout waits its full 30 s, the
queue grows by thousands of tasks and the process runs out of memory. These
tests pin the three answers:

* a cap on requests in flight, answering a fast 503 with Retry-After;
* a thread pool at least as large as that cap (plus headroom), so a request
  that holds a connection can always get a thread back;
* a connection wait that fails in seconds, as a 503, not a 500 after 30 s.
"""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import anyio.to_thread
import httpx
import pytest
import sqlalchemy
import sqlalchemy.exc
from starlette.requests import Request

from ._app_main import reloaded_app_main


def _reloaded(monkeypatch, **env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return reloaded_app_main()


@pytest.fixture()
def capped(monkeypatch):
    """app.main with at most 2 requests in flight, and a route that holds its
    request open until the test lets it go."""
    with _reloaded(monkeypatch, MAX_REQUESTS_IN_FLIGHT="2") as module:
        gate = {"release": None, "entered": 0}

        async def _held():
            gate["entered"] += 1
            await gate["release"].wait()
            return {"held": True}

        async def _raises():
            raise RuntimeError("synthetic route failure")

        module.app.add_api_route("/test-held", _held, methods=["GET"])
        module.app.add_api_route("/test-raises", _raises, methods=["GET"])
        yield module, gate


def test_an_overflow_request_gets_a_fast_503_and_nothing_hangs(capped):
    module, gate = capped

    async def _run():
        gate["release"] = asyncio.Event()
        transport = httpx.ASGITransport(app=module.app, client=("203.0.113.9", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver.test") as c:
            held = [asyncio.create_task(c.get("/test-held")) for _ in range(2)]
            for _ in range(200):
                if gate["entered"] == 2:
                    break
                await asyncio.sleep(0.01)
            assert gate["entered"] == 2, "the two held requests never started"

            loop = asyncio.get_running_loop()
            started = loop.time()
            overflow = await asyncio.wait_for(c.get("/test-held"), timeout=5)
            took = loop.time() - started

            # /health is never refused by the cap: a busy server is not a dead one.
            health = await asyncio.wait_for(c.get("/health"), timeout=2)

            gate["release"].set()
            done = await asyncio.wait_for(asyncio.gather(*held), timeout=5)
            after = await asyncio.wait_for(c.get("/health"), timeout=2)
            again = await asyncio.wait_for(c.get("/test-held"), timeout=2)
            return overflow, took, health, done, after, again

    overflow, took, health, done, after, again = asyncio.run(_run())
    assert overflow.status_code == 503
    assert overflow.headers["retry-after"] == "1"
    assert overflow.json() == {"detail": "The server is busy. Try again in a moment."}
    # The 503 still passes through the outer layers: security headers on it.
    assert overflow.headers["x-content-type-options"] == "nosniff"
    # Fast, not hung: the held requests only finish when the test releases them,
    # so a refusal that waited on them would run into the 5 s timeout above.
    # 3 s leaves room for a loaded CI runner (1.02 s was seen) and is still far
    # from a hang.
    assert took < 3.0
    assert gate_entered(capped) == 3  # the two held, then `again`; never the overflow
    assert health.status_code == 200
    assert [r.status_code for r in done] == [200, 200]
    assert after.status_code == 200
    assert again.status_code == 200  # the slots came back
    assert capped[0]._in_flight == 0


def gate_entered(capped):
    return capped[1]["entered"]


def test_the_cap_and_thread_pool_default_to_the_written_numbers(monkeypatch):
    for name in ("MAX_REQUESTS_IN_FLIGHT", "THREADPOOL_SIZE"):
        monkeypatch.delenv(name, raising=False)
    with reloaded_app_main() as module:
        assert module._MAX_IN_FLIGHT == 80
        assert module._THREADPOOL_SIZE == 88


@pytest.mark.parametrize("cap,threads,expected_threads", [
    ("40", "", 48),        # unset: the cap plus the headroom
    ("40", "100", 100),    # more is allowed
    ("40", "20", 48),      # fewer than the cap would starve again: raised
    ("junk", "junk", 88),  # a typo falls back to the defaults
    ("0", "0", 9),         # floors: at least 1 in flight, threads above it
])
def test_the_thread_pool_is_never_smaller_than_the_cap(monkeypatch, cap, threads, expected_threads):
    with _reloaded(monkeypatch, MAX_REQUESTS_IN_FLIGHT=cap, THREADPOOL_SIZE=threads) as module:
        assert module._THREADPOOL_SIZE == expected_threads
        assert module._THREADPOOL_SIZE >= module._MAX_IN_FLIGHT + 8


def test_the_thread_pool_is_sized_on_the_first_request(monkeypatch):
    """The thread limiter belongs to the running event loop, so the app sizes
    it from inside one: the size uvicorn runs with is ours, not anyio's 40."""
    with _reloaded(monkeypatch, MAX_REQUESTS_IN_FLIGHT="50", THREADPOOL_SIZE="") as module:
        async def _run():
            before = anyio.to_thread.current_default_thread_limiter().total_tokens
            transport = httpx.ASGITransport(app=module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver.test") as c:
                await c.get("/no-such-route")
            return before, anyio.to_thread.current_default_thread_limiter().total_tokens

        before, after = asyncio.run(_run())
    assert before == 40
    assert after == 58


def test_the_slot_comes_back_when_the_route_raises(capped):
    module, _gate = capped

    async def _run():
        transport = httpx.ASGITransport(app=module.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver.test") as c:
            return [(await c.get("/test-raises")).status_code for _ in range(3)]

    assert asyncio.run(_run()) == [500, 500, 500]  # never 503: no slot leaked
    assert module._in_flight == 0


def test_the_slot_comes_back_when_the_client_goes_away(capped):
    """A disconnect reaches the app as a cancelled task (the server stops
    awaiting it) or as a send that fails on a closed socket."""
    module, gate = capped

    async def _cancelled():
        gate["release"] = asyncio.Event()
        transport = httpx.ASGITransport(app=module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver.test") as c:
            task = asyncio.create_task(c.get("/test-held"))
            for _ in range(200):
                if gate["entered"] == 1:
                    break
                await asyncio.sleep(0.01)
            held = module._in_flight
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return held

    assert asyncio.run(_cancelled()) == 1
    assert module._in_flight == 0

    async def _broken_send():
        scope = {"type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
                 "path": "/health-not", "raw_path": b"/health-not", "root_path": "",
                 "query_string": b"", "headers": [], "client": ("203.0.113.9", 50000),
                 "server": ("testserver", 80)}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            raise OSError("the client closed the connection")

        with pytest.raises(Exception):
            await module.app(scope, receive, send)

    asyncio.run(_broken_send())
    assert module._in_flight == 0


# --- the database connection wait ----------------------------------------------------

def _load_db_module(monkeypatch, **env):
    captured = {}

    def _fake_create_engine(url, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(url=url)

    monkeypatch.setattr(sqlalchemy, "create_engine", _fake_create_engine)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user@db.example.com:5432/never_connected")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    path = Path(__file__).resolve().parent.parent / "app" / "db.py"
    spec = importlib.util.spec_from_file_location("app._db_pool_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return captured


def test_the_pool_defaults_keep_15_connections_and_wait_10_s(monkeypatch):
    for name in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    captured = _load_db_module(monkeypatch)
    assert captured["pool_size"] == 5
    assert captured["max_overflow"] == 10
    assert captured["pool_timeout"] == 10


def test_the_pool_is_set_from_the_environment_with_floors(monkeypatch):
    captured = _load_db_module(monkeypatch, DB_POOL_SIZE="8", DB_MAX_OVERFLOW="12",
                               DB_POOL_TIMEOUT="5")
    assert (captured["pool_size"], captured["max_overflow"], captured["pool_timeout"]) == (8, 12, 5)
    captured = _load_db_module(monkeypatch, DB_POOL_SIZE="0", DB_MAX_OVERFLOW="-3",
                               DB_POOL_TIMEOUT="junk")
    assert (captured["pool_size"], captured["max_overflow"], captured["pool_timeout"]) == (1, 0, 10)


def test_a_connection_wait_that_runs_out_is_a_503_not_a_500():
    """SQLAlchemy's pool timeout is not a DBAPIError, so it used to escape
    db_error_guard and answer 500 after the full wait."""
    from app import main

    async def _times_out(_request):
        raise sqlalchemy.exc.TimeoutError("QueuePool limit of size 5 overflow 10 reached")

    request = Request({"type": "http", "method": "GET", "path": "/offices", "headers": [],
                       "query_string": b""})
    response = asyncio.run(main.db_error_guard(request, _times_out))
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
