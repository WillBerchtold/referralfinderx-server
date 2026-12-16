"""Cloudflare's Turnstile test secrets answer locally off a production server.

What Cloudflare documents for its test secrets and the dummy token
(https://developers.cloudflare.com/turnstile/troubleshooting/testing/):
- `1x0000000000000000000000000000000AA` always passes, but test secrets
  "only accept the dummy token, reject real tokens";
- `2x0000000000000000000000000000000AA` always fails (`invalid-input-response`);
- `3x0000000000000000000000000000000AA` answers "token already spent"
  (`timeout-or-duplicate`);
- the test site keys' widget hands out the dummy token `XXXX.DUMMY.TOKEN.XXXX`.

With one of these secrets and `APP_ENV` not marking a production server,
`turnstile.verify` answers that locally and never opens an HTTP client, so a
local run with no network still works. With `APP_ENV=production`, or any other secret,
it goes to siteverify (mocked here: nothing in this file leaves the machine).
"""
import asyncio
import logging

import pytest

from app import turnstile

PASS, FAIL, SPENT = (
    "1x0000000000000000000000000000000AA",
    "2x0000000000000000000000000000000AA",
    "3x0000000000000000000000000000000AA",
)
DUMMY = "XXXX.DUMMY.TOKEN.XXXX"
REAL_LOOKING = "0.SyntheticRealLookingToken-AbCdEf0123456789.synthetic"


class _NoNetwork:
    """Stands in for `httpx.AsyncClient` where the network must not be used."""

    built = 0

    def __init__(self, *a, **k):
        type(self).built += 1
        raise AssertionError("the Turnstile check opened an HTTP client")


class _SiteVerify:
    """A recording `httpx.AsyncClient` that answers `payload` to any post."""

    def __init__(self, payload):
        self.payload = payload
        self.posts = []

    def __call__(self, *a, **k):
        recorder = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, data=None):
                recorder.posts.append((url, dict(data or {})))

                class _Resp:
                    def json(self_inner):
                        return recorder.payload
                return _Resp()
        return _Client()


@pytest.fixture
def off_production(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    _NoNetwork.built = 0
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", _NoNetwork)


def _verify(token, expected_hostname=None):
    return asyncio.run(turnstile.verify(token, "203.0.113.9", expected_hostname))


def _refusals(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "app.turnstile" and r.getMessage().startswith("Turnstile check refused")]


# --- off the host: answered locally, no network ------------------------------------------------

@pytest.mark.parametrize("secret, token, ok, code", [
    (PASS, DUMMY, True, None),
    (PASS, REAL_LOOKING, False, "invalid-input-response"),   # test secrets reject real tokens
    (FAIL, DUMMY, False, "invalid-input-response"),
    (FAIL, REAL_LOOKING, False, "invalid-input-response"),
    (SPENT, DUMMY, False, "timeout-or-duplicate"),
    (SPENT, REAL_LOOKING, False, "timeout-or-duplicate"),
])
def test_test_secret_off_the_host_answers_as_documented_without_a_call(
        monkeypatch, caplog, off_production, secret, token, ok, code):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", secret)
    caplog.set_level(logging.INFO, logger="app.turnstile")
    assert _verify(token) is ok
    assert _NoNetwork.built == 0
    lines = _refusals(caplog)
    assert lines == ([] if ok else [f"Turnstile check refused: {code}"])
    text = caplog.text
    assert secret not in text and token not in text   # codes only, never the token or the secret


def test_the_always_pass_secret_passes_the_dummy_token_whatever_the_hostname(monkeypatch, off_production):
    """No siteverify answer, so no hostname to compare: the desktop route's
    expected hostname is not a reason to refuse locally."""
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", PASS)
    assert _verify(DUMMY, "app.example.org") is True
    assert _verify(DUMMY, "localhost") is True
    assert _verify(REAL_LOOKING, "localhost") is False
    assert _NoNetwork.built == 0


def test_surrounding_spaces_are_trimmed_before_the_dummy_comparison(monkeypatch, off_production):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", f"  {PASS}  ")
    assert _verify(f"  {DUMMY}\n") is True
    assert _verify(DUMMY.lower()) is False
    assert _NoNetwork.built == 0


@pytest.mark.parametrize("secret", [PASS, FAIL, SPENT])
def test_empty_and_over_long_tokens_are_refused_first(monkeypatch, caplog, off_production, secret):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", secret)
    caplog.set_level(logging.INFO, logger="app.turnstile")
    assert _verify("") is False
    assert _verify("   ") is False
    assert _verify(None) is False
    assert _verify(DUMMY + "x" * (turnstile.MAX_TOKEN_CHARS - len(DUMMY) + 1)) is False
    assert _NoNetwork.built == 0
    assert _refusals(caplog) == []   # refused before the local answer, as before on the network path


# --- on the host, or another secret: siteverify (mocked) -----------------------------------------

@pytest.mark.parametrize("secret", [PASS, FAIL, SPENT])
@pytest.mark.parametrize("token", [DUMMY, REAL_LOOKING])
def test_on_the_host_a_test_secret_goes_to_siteverify(monkeypatch, secret, token):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", secret)
    monkeypatch.setenv("APP_ENV", "production")
    fake = _SiteVerify({"success": True, "hostname": "app.example.org"})
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", fake)
    # siteverify's answer decides, not the local table: even `2x`/`3x` pass here.
    assert _verify(token) is True
    assert fake.posts == [(turnstile.SITEVERIFY_URL,
                           {"secret": secret, "response": token, "remoteip": "203.0.113.9"})]


@pytest.mark.parametrize("secret", [PASS, FAIL, SPENT])
def test_on_the_host_siteverify_refusals_and_hostnames_still_count(monkeypatch, caplog, secret):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", secret)
    monkeypatch.setenv("APP_ENV", "production")
    caplog.set_level(logging.INFO, logger="app.turnstile")
    refused = _SiteVerify({"success": False, "error-codes": ["invalid-input-response"]})
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", refused)
    assert _verify(DUMMY) is False
    assert len(refused.posts) == 1
    other_host = _SiteVerify({"success": True, "hostname": "example.com"})
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", other_host)
    assert _verify(DUMMY, "app.example.org") is False
    assert len(other_host.posts) == 1
    assert _refusals(caplog) == ["Turnstile check refused: invalid-input-response",
                                 "Turnstile check refused: hostname mismatch"]


@pytest.mark.parametrize("app_env", [None, "production"])
def test_another_secret_goes_to_siteverify_with_the_dummy_token_too(monkeypatch, app_env):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "synthetic-real-secret")
    if app_env:
        monkeypatch.setenv("APP_ENV", app_env)
    else:
        monkeypatch.delenv("APP_ENV", raising=False)
    fake = _SiteVerify({"success": False, "error-codes": ["invalid-input-response"]})
    monkeypatch.setattr(turnstile.httpx, "AsyncClient", fake)
    assert _verify(DUMMY) is False   # production secrets reject the dummy token (siteverify says so)
    assert fake.posts == [(turnstile.SITEVERIFY_URL,
                           {"secret": "synthetic-real-secret", "response": DUMMY, "remoteip": "203.0.113.9"})]
