"""Which browser origins the API's CORS list admits.

The list is FRONTEND_URL plus every origin in `CORS_ORIGINS` (comma-separated). An origin on
neither is refused. `http://localhost:5173` (the dev server) is added only off a production server
(`APP_ENV`, app/app_env.py), so production never admits a page served from someone's own machine.
With nothing set, the list is the dev server alone.

The list is read once, at import (like `FRONTEND_URL`). The first group of tests builds it with
`app.main._allowed_origins()` under a patched environment; the second reloads `app.main` the way
the limiter fixtures do (tests/_app_main.py puts the original back) and asks the real middleware
with a real preflight."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.main as main

from ._app_main import reloaded_app_main

APP = "https://app.example.org"
WEBSITE = "https://example.org"
WWW = "https://www.example.org"
CONFIGURED = f"{APP}, {WEBSITE}/,{WWW}"
UNLISTED = "https://unlisted.example.net"
LOCAL_DEV = "http://localhost:5173"


@pytest.fixture()
def on_production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)  # a production start refuses it (app/main.py)
    monkeypatch.setenv("CORS_ORIGINS", CONFIGURED)
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.delenv("RFX_DEV_MAILER", raising=False)


@pytest.fixture()
def reload_on_production(on_production, monkeypatch):
    """Reloading `app.main` runs its start-up checks. The schema check (`app.migrations.check_at_head`)
    has its own tests; here it is stepped over so the reload can show the CORS middleware."""
    monkeypatch.setattr("app.migrations.check_at_head", lambda engine: None)


@pytest.fixture()
def off_production(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("CORS_ORIGINS", CONFIGURED)
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    monkeypatch.delenv("RFX_DEV_MAILER", raising=False)


# --- the list ------------------------------------------------------------------

def test_on_production_the_list_is_exactly_the_configured_origins(on_production):
    origins = main._allowed_origins()
    assert sorted(origins) == sorted([APP, WEBSITE, WWW])
    assert UNLISTED not in origins
    assert LOCAL_DEV not in origins


def test_on_production_frontend_url_joins_the_list_without_its_trailing_slash(on_production, monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://staging.example.org/")
    origins = main._allowed_origins()
    assert sorted(origins) == sorted([APP, WEBSITE, WWW, "https://staging.example.org"])
    assert UNLISTED not in origins
    assert LOCAL_DEV not in origins


def test_a_frontend_url_already_on_the_list_is_not_listed_twice(on_production, monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", APP + "/")
    origins = main._allowed_origins()
    assert sorted(origins) == sorted([APP, WEBSITE, WWW])
    assert len(origins) == len(set(origins))


def test_off_production_the_list_also_has_the_local_dev_server(off_production):
    origins = main._allowed_origins()
    assert sorted(origins) == sorted([APP, WEBSITE, WWW, LOCAL_DEV])
    assert UNLISTED not in origins


def test_off_production_with_a_frontend_url_the_list_has_all_five(off_production, monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://staging.example.org")
    assert sorted(main._allowed_origins()) == sorted(
        [APP, WEBSITE, WWW, LOCAL_DEV, "https://staging.example.org"]
    )


def test_an_empty_app_env_value_counts_as_not_production(off_production, monkeypatch):
    """The same reading the rest of the API uses for APP_ENV (an empty string is unset)."""
    monkeypatch.setenv("APP_ENV", "")
    assert LOCAL_DEV in main._allowed_origins()


def test_with_nothing_set_the_list_is_the_local_dev_server_alone(monkeypatch):
    for name in ("APP_ENV", "CORS_ORIGINS", "FRONTEND_URL"):
        monkeypatch.delenv(name, raising=False)
    assert main._allowed_origins() == [LOCAL_DEV]


def test_on_production_with_nothing_set_the_list_is_empty(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    for name in ("CORS_ORIGINS", "FRONTEND_URL"):
        monkeypatch.delenv(name, raising=False)
    assert main._allowed_origins() == []


@pytest.mark.parametrize("bad", ["*", "https://*.example.org", "https://example.org/app", "example.org",
                                 "ftp://example.org", "https://example.org, null"])
def test_a_cors_origins_entry_that_is_not_a_bare_origin_stops_the_start(monkeypatch, bad):
    monkeypatch.setenv("CORS_ORIGINS", bad)
    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        main._allowed_origins()


def test_an_unlisted_origin_is_never_on_the_list_the_app_booted_with():
    assert UNLISTED not in main.ALLOWED_ORIGINS


# --- the middleware, asked with a real preflight ----------------------------------

def _preflight(client, origin):
    return client.options("/sign-in-address", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })


def test_on_production_a_preflight_from_an_unlisted_site_gets_no_allow_origin(reload_on_production):
    with reloaded_app_main() as module:
        assert sorted(module.ALLOWED_ORIGINS) == sorted([APP, WEBSITE, WWW])
        client = TestClient(module.app)
        refused = _preflight(client, UNLISTED)
        assert refused.headers.get("access-control-allow-origin") is None
        # allow_credentials is on, and Starlette names it on every preflight; without
        # Access-Control-Allow-Origin the browser still refuses this site outright.
        assert refused.headers.get("access-control-allow-credentials") in (None, "true")
        # a plain request from it is not given the header either
        plain = client.get("/no-such-route", headers={"Origin": UNLISTED})
        assert plain.headers.get("access-control-allow-origin") is None
        # the app and the website still are admitted
        for origin in (APP, WEBSITE, WWW):
            ok = _preflight(client, origin)
            assert ok.status_code == 200, (origin, ok.text)
            assert ok.headers.get("access-control-allow-origin") == origin


def test_on_production_a_preflight_from_the_local_dev_server_gets_no_allow_origin(reload_on_production):
    with reloaded_app_main() as module:
        client = TestClient(module.app)
        assert _preflight(client, LOCAL_DEV).headers.get("access-control-allow-origin") is None


def test_off_production_the_local_dev_server_is_admitted_and_an_unlisted_site_is_not(off_production):
    with reloaded_app_main() as module:
        assert LOCAL_DEV in module.ALLOWED_ORIGINS
        client = TestClient(module.app)
        ok = _preflight(client, LOCAL_DEV)
        assert ok.status_code == 200, ok.text
        assert ok.headers.get("access-control-allow-origin") == LOCAL_DEV
        assert _preflight(client, UNLISTED).headers.get("access-control-allow-origin") is None

