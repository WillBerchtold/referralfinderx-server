"""Check a clinic's sign-in values against its identity system, before the setup goes on.

Run by `./setup install` inside the pinned Python image, from this server, so it reaches the identity system the
way the API will:

    python deploy/check_sign_in.py

It reads RFX_OIDC_ISSUER, RFX_OIDC_CLIENT_ID, RFX_OIDC_API_SCOPE and RFX_WEB_ADDRESS from the environment, and
prints one plain sentence per check. Exit 0 when every check passed, 1 when one failed (the sentence says which
value to look at), 2 when it could not reach the identity system at all.

What it checks:
1. The issuer is an https address (http only for localhost), and for Microsoft Entra ID a single tenant's v2.0
   issuer, as the API requires (docs/sign-in-with-microsoft-entra.md).
2. The issuer's discovery document answers, names exactly that issuer, and lists an authorization endpoint, a
   token endpoint and a key set over https.
3. The key set answers with at least one public signing key.
4. For Microsoft Entra ID: the tenant has an application with the web app's id. Microsoft says so before anyone
   signs in only when asked to start a device sign-in (a code that nobody uses and that lapses after 15
   minutes); it checks the API id, the scope and the return address only once a person signs in, so the first
   sign-in with the setup link is the check for those, and this script says so.
   For other systems: the authorization endpoint accepts the web app's id, its sign-in return address and the
   API's scope: a sign-in started with them is shown a sign-in page, not an error. Some systems only show their
   error after a person signs in; the first sign-in with the setup link is the last check.

It sends no password and signs no one in.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit


TIMEOUT = 15
ENTRA = re.compile(r"^https://login\.microsoftonline\.com/([^/]+)/v2\.0$")
GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
# The AADSTS codes a wrong value gives, and the value to look at.
AADSTS = {
    "700016": "The web app id was not found in this tenant: check the web app's Application (client) ID.",
    "90002": "The tenant was not found: check the tenant id in the issuer.",
    "50011": "The sign-in return address is not registered: add {redirect} as a Single-page application "
             "redirect address on the web app's registration.",
    "9002325": "The web app's registration is not a Single-page application: add the redirect address under "
               "Single-page application, not Web.",
    "65005": "The API's scope was not found: check the API id in the scope (api://<API id>/access_as_user) and "
             "that the scope access_as_user is exposed.",
    "70011": "The API's scope was not found: check the scope (api://<API id>/access_as_user).",
    "650057": "The web app may not use this API yet: add the API permission access_as_user to the web app's "
              "registration and grant admin consent.",
    "500011": "The API's registration was not found in this tenant: check the API id in the scope.",
    "700054": "The web app's registration asks for an ID token flow: leave Implicit grant cleared.",
}


class Failed(Exception):
    pass


def say(text: str) -> None:
    print(text, flush=True)


def check_issuer(issuer: str) -> None:
    parts = urlsplit(issuer)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname == "localhost"):
        raise Failed("The issuer must be an https address.")
    if issuer.endswith("/"):
        raise Failed("The issuer has no slash at its end: copy it exactly as your identity system shows it.")
    if parts.hostname == "login.microsoftonline.com":
        m = ENTRA.match(issuer)
        if not m:
            raise Failed("For Microsoft Entra ID the issuer is https://login.microsoftonline.com/<tenant id>/v2.0.")
        tenant = m.group(1).lower()
        if tenant in ("common", "organizations", "consumers") or not GUID.match(tenant):
            raise Failed("The issuer needs your tenant id (a GUID from Entra ID > Overview), not a shared "
                         "endpoint or a domain name.")
        if tenant == PERSONAL_TENANT:
            raise Failed("That is the tenant of personal Microsoft accounts: use your organization's tenant id.")


class Answer:
    def __init__(self, status: int, headers, body: bytes):
        self.status_code = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.text = body.decode("utf-8", "replace")
        self.is_redirect = status in (301, 302, 303, 307, 308)

    def json(self):
        return json.loads(self.text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def get(url: str, what: str, form: dict | None = None) -> Answer:
    data = urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "ReferralFinderX-setup-check"})
    try:
        with OPENER.open(req, timeout=TIMEOUT) as resp:
            return Answer(resp.status, resp.headers, resp.read(2_000_000))
    except urllib.error.HTTPError as exc:
        return Answer(exc.code, exc.headers, exc.read(2_000_000))
    except (OSError, ValueError) as exc:
        raise ConnectionError(f"{what} could not be reached ({type(exc).__name__}).") from None


def main() -> int:
    issuer = os.environ.get("RFX_OIDC_ISSUER", "").strip()
    client_id = os.environ.get("RFX_OIDC_CLIENT_ID", "").strip()
    scope = os.environ.get("RFX_OIDC_API_SCOPE", "").strip()
    web = os.environ.get("RFX_WEB_ADDRESS", "").strip().rstrip("/")
    redirect = f"{web}/sign-in/callback"
    try:
        check_issuer(issuer)
        say("ok: the issuer has the right form")
        resp = get(f"{issuer}/.well-known/openid-configuration", "The identity system")
        if resp.status_code != 200 and ENTRA.match(issuer):
            raise Failed(f"Microsoft does not know this tenant id (it answered {resp.status_code}): copy it again from "
                         "Entra ID > Overview > Tenant ID.")
        if resp.status_code != 200:
            raise Failed(f"The identity system has no discovery document at this issuer (it answered "
                         f"{resp.status_code}): check the issuer.")
        try:
            doc = resp.json()
        except ValueError:
            raise Failed("The issuer's discovery document is not JSON: check the issuer.") from None
        if doc.get("issuer") != issuer:
            raise Failed(f"The identity system calls itself {doc.get('issuer')!r}, not the issuer given: use "
                         "that exact value.")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not str(doc.get(key, "")).startswith(("https://", "http://localhost")):
                raise Failed(f"The discovery document has no {key} over https.")
        say("ok: the identity system answered, under this exact issuer")
        keys = get(doc["jwks_uri"], "The identity system's key set")
        try:
            usable = [k for k in keys.json().get("keys", []) if k.get("kty") in ("RSA", "EC")]
        except ValueError:
            usable = []
        if keys.status_code != 200 or not usable:
            raise Failed("The identity system publishes no signing keys.")
        say(f"ok: it publishes {len(usable)} signing key{'s' if len(usable) != 1 else ''}")

        entra = ENTRA.match(issuer)
        if entra:
            answer = get(f"https://login.microsoftonline.com/{entra.group(1)}/oauth2/v2.0/devicecode",
                         "Microsoft's sign-in service", form={"client_id": client_id, "scope": "openid"})
            try:
                found = answer.json()
            except ValueError:
                found = {}
            codes = [str(c) for c in found.get("error_codes", [])]
            if "700016" in codes:
                raise Failed("Microsoft has no application with this web app id in your tenant: copy the "
                             "Application (client) ID from the web app's registration (part 4).")
            known = next((c for c in codes if c in AADSTS), None)
            if known:
                raise Failed(AADSTS[known].format(redirect=redirect))
            say("ok: Microsoft knows the web app id in this tenant")
            say("note: Microsoft checks the API id, the scope and the return address only when someone signs in:")
            say(f"      the first sign-in with the setup link checks them ({redirect} must be a")
            say("      Single-page application redirect address on the web app's registration).")
            return 0

        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {"client_id": client_id, "response_type": "code", "redirect_uri": redirect,
                 "scope": f"openid {scope}", "code_challenge": challenge, "code_challenge_method": "S256",
                 "state": secrets.token_urlsafe(16), "prompt": "login"}
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        probe = get(doc["authorization_endpoint"] + sep + urlencode(query), "The sign-in page")
        body = probe.text if "html" in probe.headers.get("content-type", "") or probe.status_code >= 400 else ""
        code = re.search(r"AADSTS(\d+)", body)
        if code:
            raise Failed(AADSTS.get(code.group(1), f"Microsoft answered AADSTS{code.group(1)}: look it up at "
                         "https://login.microsoftonline.com/error?code=" + code.group(1)).format(
                             redirect=redirect))
        location = probe.headers.get("location", "")
        if probe.is_redirect and location.startswith(redirect):
            error = parse_qs(urlsplit(location).query).get("error", [""])[0]
            if error:
                raise Failed(f"The identity system turned the sign-in away ({error}): check the web app id, "
                             "the scope and the return address.")
        if probe.status_code >= 400:
            raise Failed(f"The identity system refused to start a sign-in (it answered {probe.status_code}): "
                         f"check the web app id, the scope, and that {redirect} is a registered return "
                         "address for a single-page application.")
        say("ok: a sign-in with the web app id, the scope and the return address is accepted")
        return 0
    except Failed as exc:
        say(f"not ok: {exc}")
        return 1
    except ConnectionError as exc:
        say(f"not ok: {exc} Check the issuer, and that this server can reach it over https.")
        return 2


if __name__ == "__main__":
    sys.exit(main())
