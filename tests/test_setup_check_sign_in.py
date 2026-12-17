"""deploy/check_sign_in.py: the sign-in values ./setup install checks before it goes on, without a network."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "check_sign_in", Path(__file__).resolve().parents[1] / "deploy" / "check_sign_in.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

TENANT = "0d6f3c1e-7b5a-4c2e-9f41-2b8a6e3d9c70"
ENTRA = f"https://login.microsoftonline.com/{TENANT}/v2.0"
WEB_ID = "6b2f0c3d-4e5a-4f7b-9c8d-0e1f2a3b4c5d"


def discovery(issuer):
    base = issuer.rsplit("/v2.0", 1)[0]
    return {"issuer": issuer, "authorization_endpoint": f"{base}/oauth2/v2.0/authorize",
            "token_endpoint": f"{base}/oauth2/v2.0/token", "jwks_uri": f"{base}/discovery/v2.0/keys"}


def answer(status, body, headers=None):
    return check.Answer(status, headers or {"content-type": "application/json"}, json.dumps(body).encode())


def run(monkeypatch, capsys, issuer, routes):
    monkeypatch.setenv("RFX_OIDC_ISSUER", issuer)
    monkeypatch.setenv("RFX_OIDC_CLIENT_ID", WEB_ID)
    monkeypatch.setenv("RFX_OIDC_API_SCOPE", "api://5a1e9b2c-3d4f-4e6a-8b7c-9d0e1f2a3b4c/access_as_user")
    monkeypatch.setenv("RFX_WEB_ADDRESS", "https://referrals.example.org")
    seen = []

    def fake_get(url, what, form=None):
        seen.append((url.split("?")[0], form))
        for prefix, reply in routes:
            if url.startswith(prefix):
                return reply
        raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr(check, "get", fake_get)
    code = check.main()
    return code, capsys.readouterr().out, seen


def entra_routes(device_reply):
    return [
        (f"{ENTRA}/.well-known/openid-configuration", answer(200, discovery(ENTRA))),
        ("https://login.microsoftonline.com/" + TENANT + "/discovery", answer(200, {"keys": [{"kty": "RSA"}]})),
        ("https://login.microsoftonline.com/" + TENANT + "/oauth2/v2.0/devicecode", device_reply),
    ]


@pytest.mark.parametrize("issuer", [
    "https://login.microsoftonline.com/common/v2.0",
    "https://login.microsoftonline.com/organizations/v2.0",
    f"https://login.microsoftonline.com/{TENANT}",
    "http://login.example.org/realms/clinic",
])
def test_an_issuer_of_the_wrong_form_stops_before_any_request(monkeypatch, capsys, issuer):
    code, out, seen = run(monkeypatch, capsys, issuer, [])
    assert code == 1 and "not ok" in out and seen == []


def test_an_unknown_tenant_is_named(monkeypatch, capsys):
    code, out, _ = run(monkeypatch, capsys, ENTRA, [
        (f"{ENTRA}/.well-known/openid-configuration", answer(400, {"error": "invalid_tenant"}))])
    assert code == 1 and "Microsoft does not know this tenant id" in out


def test_an_unknown_web_app_id_is_named(monkeypatch, capsys):
    code, out, seen = run(monkeypatch, capsys, ENTRA, entra_routes(
        answer(400, {"error": "unauthorized_client", "error_codes": [700016]})))
    assert code == 1 and "no application with this web app id" in out
    assert seen[-1][1] == {"client_id": WEB_ID, "scope": "openid"}


def test_a_known_web_app_id_passes_and_says_what_waits_for_the_first_sign_in(monkeypatch, capsys):
    code, out, _ = run(monkeypatch, capsys, ENTRA, entra_routes(
        answer(200, {"device_code": "x", "user_code": "y", "expires_in": 900})))
    assert code == 0
    assert "ok: Microsoft knows the web app id" in out
    assert "the first sign-in with the setup link checks them" in out


def test_another_system_that_turns_the_sign_in_away_is_not_passed(monkeypatch, capsys):
    issuer = "https://login.example.org/realms/clinic"
    doc = {"issuer": issuer, "authorization_endpoint": f"{issuer}/auth", "token_endpoint": f"{issuer}/token",
           "jwks_uri": f"{issuer}/keys"}
    code, out, _ = run(monkeypatch, capsys, issuer, [
        (f"{issuer}/.well-known/openid-configuration", answer(200, doc)),
        (f"{issuer}/keys", answer(200, {"keys": [{"kty": "EC"}]})),
        (f"{issuer}/auth", answer(400, {"error": "invalid_client"}, {"content-type": "application/json"})),
    ])
    assert code == 1 and "refused to start a sign-in" in out
