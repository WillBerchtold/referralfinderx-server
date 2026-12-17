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
