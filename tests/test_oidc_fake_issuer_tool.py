"""tools/fake_oidc_issuer.py, the local issuer for trying the sign-in on one
machine, through its whole flow on localhost: discovery, the authorize page,
the code exchange with PKCE, and the provider accepting the access token it
issues over plain http to localhost in development (a plain OpenID Connect
issuer, not Entra). No address off this machine is used."""
from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException

from app.auth_provider.oidc import OidcProvider, OidcSettings
from tools import fake_oidc_issuer as tool

REDIRECT = "http://localhost:5173/sign-in/callback"


@pytest.fixture()
def running():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    issuer = tool.Issuer(type("A", (), {
        "port": port, "client_id": "rfx-web", "audience": "rfx-api", "scope": "access_as_user",
        "redirect": [REDIRECT], "logout_redirect": None, "app_origin": ["http://localhost:5173"],
        "people": None, "token_minutes": 60})())
    server = ThreadingHTTPServer(("127.0.0.1", port), tool.handler_for(issuer))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield issuer
    server.shutdown()
    server.server_close()


def _settings(issuer, **more):
    return OidcSettings({"AUTH_PROVIDER": "oidc", "OIDC_ISSUER": issuer.url, "OIDC_CLIENT_ID": "rfx-web",
                         "OIDC_AUDIENCE": "rfx-api", "OIDC_SCOPE": "access_as_user", "OIDC_SECOND_STEP": "token",
                         "FRONTEND_URL": "http://localhost:5173", "APP_ENV": "development", **more})


def _sign_in(issuer, *, second_step=True, verifier=None):
    verifier = verifier or secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = {"client_id": "rfx-web", "redirect_uri": REDIRECT, "response_type": "code",
             "scope": "openid profile email access_as_user", "code_challenge": challenge,
             "code_challenge_method": "S256", "state": "s1", "nonce": "n1"}
    page = httpx.get(f"{issuer.url}/authorize", params=query)
    assert page.status_code == 200 and "Fake identity system" in page.text
    picked = httpx.post(f"{issuer.url}/authorize",
                        data={**query, "person": f"pat.master@eastside.example.org|{1 if second_step else 0}"})
    assert picked.status_code == 302
    back = urlsplit(picked.headers["location"])
    assert back.geturl().startswith(REDIRECT)
    code = parse_qs(back.query)["code"][0]
    return httpx.post(f"{issuer.url}/token", data={"grant_type": "authorization_code", "code": code,
                                                   "code_verifier": verifier, "client_id": "rfx-web",
                                                   "redirect_uri": REDIRECT})


def test_the_whole_flow_yields_an_access_token_the_provider_accepts(running):
    tokens = _sign_in(running)
    assert tokens.status_code == 200
    provider = OidcProvider(_settings(running))
    claims = provider.verify_token(tokens.json()["access_token"])
    identity = provider.identity_from_claims(claims)
    assert identity.email == "pat.master@eastside.example.org" and identity.subject.startswith("oidc:")
    # Its ID token is not an access token.
    with pytest.raises(HTTPException):
        provider.verify_token(tokens.json()["id_token"])


def test_without_the_second_step_the_token_is_refused(running):
    provider = OidcProvider(_settings(running))
    with pytest.raises(HTTPException) as refused:
        provider.verify_token(_sign_in(running, second_step=False).json()["access_token"])
    assert refused.value.status_code == 403


def test_the_tool_refuses_a_wrong_verifier_and_an_unregistered_redirect(running):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    bad = httpx.get(f"{running.url}/authorize", params={
        "client_id": "rfx-web", "redirect_uri": "https://elsewhere.example.test/cb", "response_type": "code",
        "scope": "openid access_as_user", "code_challenge": challenge, "code_challenge_method": "S256"})
    assert bad.status_code == 400
    query = {"client_id": "rfx-web", "redirect_uri": REDIRECT, "response_type": "code",
             "scope": "openid access_as_user", "code_challenge": challenge, "code_challenge_method": "S256"}
    picked = httpx.post(f"{running.url}/authorize", data={**query, "person": "pat.master@eastside.example.org|1"})
    code = parse_qs(urlsplit(picked.headers["location"]).query)["code"][0]
    wrong = httpx.post(f"{running.url}/token", data={"grant_type": "authorization_code", "code": code,
                                                     "code_verifier": "not-the-verifier", "client_id": "rfx-web",
                                                     "redirect_uri": REDIRECT})
    assert wrong.status_code == 400


# --- a browser session, as Microsoft Entra keeps one ----------------------------------------------------------------

def _query(verifier: str, **more) -> dict:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return {"client_id": "rfx-web", "redirect_uri": REDIRECT, "response_type": "code",
            "scope": "openid offline_access access_as_user", "code_challenge": challenge,
            "code_challenge_method": "S256", **more}


def _exchange(browser, issuer, answer, verifier) -> dict:
    assert answer.status_code == 302
    code = parse_qs(urlsplit(answer.headers["location"]).query)["code"][0]
    tokens = browser.post(f"{issuer.url}/token", data={"grant_type": "authorization_code", "code": code,
                                                      "code_verifier": verifier, "client_id": "rfx-web",
                                                      "redirect_uri": REDIRECT}).json()
    return tokens


def _claims(issuer, token: str) -> dict:
    return OidcProvider(_settings(issuer)).verify_token(token)


def _sign_in_on_page(browser, issuer, address="pat.master@eastside.example.org", **more) -> dict:
    verifier = secrets.token_urlsafe(48)
    page = browser.get(f"{issuer.url}/authorize", params=_query(verifier, **more))
    assert page.status_code == 200 and "Fake identity system" in page.text
    return _exchange(browser, issuer, browser.post(f"{issuer.url}/authorize",
                                                   data={**_query(verifier, **more), "person": f"{address}|1"}),
                     verifier)


def test_single_sign_on_keeps_the_sid_and_auth_time_until_the_sign_out_page(running, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(tool.time, "time", lambda: clock[0])
    monkeypatch.setattr("app.auth_provider.oidc.time.time", lambda: clock[0])
    monkeypatch.setattr("jwt.api_jwt.datetime", _FrozenDatetime(clock))
    with httpx.Client() as browser:
        first = _claims(running, _sign_in_on_page(browser, running)["access_token"])
        # The next morning: straight through, no page, the same sid and auth_time.
        clock[0] += 18 * 3600
        verifier = secrets.token_urlsafe(48)
        again = _exchange(browser, running, browser.get(f"{running.url}/authorize", params=_query(verifier)),
                          verifier)
        sso = _claims(running, again["access_token"])
        assert (sso["sid"], sso["auth_time"]) == (first["sid"], first["auth_time"])
        # A refresh keeps both.
        clock[0] += 60
        renewed = browser.post(f"{running.url}/token", data={"grant_type": "refresh_token", "client_id": "rfx-web",
                                                            "refresh_token": again["refresh_token"]}).json()
        kept = _claims(running, renewed["access_token"])
        assert (kept["sid"], kept["auth_time"]) == (first["sid"], first["auth_time"]) and kept["iat"] > first["iat"]
        # prompt=login shows the page again: the same sid, a new auth_time.
        clock[0] += 60
        fresh = _claims(running, _sign_in_on_page(browser, running, prompt="login")["access_token"])
        assert fresh["sid"] == first["sid"] and fresh["auth_time"] == int(clock[0]) > first["auth_time"]
        # The sign-out page ends the browser session: the page again, and a new sid.
        browser.get(f"{running.url}/logout")
        after = _claims(running, _sign_in_on_page(browser, running)["access_token"])
        assert after["sid"] != first["sid"]


def test_omit_auth_time_leaves_it_out_and_the_provider_refuses_with_its_code(running):
    running.omit_auth_time = True
    with httpx.Client() as browser:
        token = _sign_in_on_page(browser, running)["access_token"]
    with pytest.raises(HTTPException) as refused:
        _claims(running, token)
    assert (refused.value.status_code, refused.value.detail) == (403, "auth_time_missing")


class _FrozenDatetime:
    """PyJWT reads the time through datetime.now(timezone.utc); this one reads the test's clock."""

    def __init__(self, clock):
        self._clock = clock

    def now(self, tz=None):
        import datetime as real
        return real.datetime.fromtimestamp(self._clock[0], tz)

    def __getattr__(self, name):
        import datetime as real
        return getattr(real.datetime, name)


def test_the_trial_page_reads_as_a_trial_with_one_button_per_person(running):
    query = {"client_id": "rfx-web", "redirect_uri": REDIRECT, "response_type": "code", "scope": "openid access_as_user",
             "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s1"}
    running.trial = True
    page = httpx.get(f"{running.url}/authorize", params=query).text
    assert "<title>Trial sign-in</title>" in page and "no password is needed" in page
    assert "Fake identity system" not in page and "Without second step" not in page
    assert page.count(">Sign in</button>") == len(running.people)
    running.trial = False
    page = httpx.get(f"{running.url}/authorize", params=query).text
    assert "Fake identity system" in page and "Without second step" in page
