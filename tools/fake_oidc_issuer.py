"""A fake OpenID Connect issuer for trying the clinic's own sign-in on one
machine, with no identity system and no network: its own signing key, a
discovery document, a key set, an authorize page, a token endpoint (the
authorization code flow with PKCE, for a public client) and a sign-out page.

Local development only. It listens on localhost, signs anyone in who is
picked on its page, and keeps everything in memory. Never run it anywhere
else.

    python tools/fake_oidc_issuer.py --port 9400 \
        --client-id rfx-web --audience rfx-api --scope access_as_user \
        --redirect http://localhost:5173/sign-in/callback --app-origin http://localhost:5173

Then run the API with AUTH_PROVIDER=oidc, OIDC_ISSUER=http://localhost:9400,
OIDC_CLIENT_ID=rfx-web, OIDC_AUDIENCE=rfx-api, OIDC_SCOPE=access_as_user,
OIDC_SECOND_STEP=token and APP_ENV=development. The page lists invented
people (`--people` adds more, as `address=Display Name`); each signs in with
or without a second step, so both answers can be seen.

It keeps a browser session the way Microsoft Entra does, in a cookie of its
own: once someone has signed in, the next sign-in from that browser goes
straight through (single sign-on) with the same `sid` and the same
`auth_time`, until its sign-out page is opened. Only a real sign-in on its
page, or a request with `prompt=login`, sets a new `auth_time`; the `sid`
stays the same while the same person stays signed in. A refresh keeps both.
`--omit-auth-time` leaves `auth_time` out, as an Entra registration without
that optional claim does.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import secrets
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

DEFAULT_PEOPLE = {
    "pat.master@eastside.example.org": "Pat Master",
    "riley.new@eastside.example.org": "Riley New",
    "someone.else@eastside.example.org": "Someone Else",
}
CODE_SECONDS = 120
COOKIE = "fake_idp_session"


def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


class Issuer:
    def __init__(self, args):
        self.url = getattr(args, "issuer_url", None) or f"http://localhost:{args.port}"
        self.client_id = args.client_id
        self.audience = args.audience
        self.scope = args.scope
        self.redirects = set(args.redirect)
        self.logout_redirects = set(args.logout_redirect or []) | {urlsplit(r)._replace(path="/").geturl()
                                                                    for r in self.redirects}
        self.app_origins = set(args.app_origin)
        self.lifetime = args.token_minutes * 60
        self.salt = getattr(args, "subject_salt", "fake") or "fake"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = uuid.uuid4().hex[:16]
        self.people = dict(DEFAULT_PEOPLE)
        self.trial = bool(getattr(args, "trial", False))
        for entry in args.people or []:
            address, _, name = entry.partition("=")
            self.people[address.strip().lower()] = name.strip() or address
        self.codes: dict[str, dict] = {}
        self.refresh: dict[str, dict] = {}
        # Browser sessions, by the cookie's value: who, with or without the second step, sid, auth_time.
        self.sessions: dict[str, dict] = {}
        self.omit_auth_time = bool(getattr(args, "omit_auth_time", False))

    def subject(self, address: str) -> str:
        return hashlib.sha256(f"{self.salt}:{address}".encode()).hexdigest()[:32]

    def discovery(self) -> dict:
        return {
            "issuer": self.url, "authorization_endpoint": f"{self.url}/authorize",
            "token_endpoint": f"{self.url}/token", "jwks_uri": f"{self.url}/keys",
            "end_session_endpoint": f"{self.url}/logout", "response_types_supported": ["code"],
            "subject_types_supported": ["public"], "id_token_signing_alg_values_supported": ["RS256"],
            "code_challenge_methods_supported": ["S256"], "scopes_supported": ["openid", "profile", "email"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
        }

    def jwks(self) -> dict:
        pub = self.key.public_key().public_numbers()
        return {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid, "n": _b64(pub.n),
                          "e": _b64(pub.e)}]}

    def tokens(self, grant: dict) -> dict:
        now = int(time.time())
        address = grant["address"]
        sub = self.subject(address)
        amr = ["pwd", "mfa"] if grant["second_step"] else ["pwd"]
        access = {"iss": self.url, "aud": self.audience, "sub": sub, "azp": self.client_id, "scp": self.scope,
                  "iat": now, "nbf": now, "exp": now + self.lifetime, "sid": grant["sid"], "amr": amr,
                  "email": address, "email_verified": True, "name": self.people.get(address, address),
                  "jti": uuid.uuid4().hex}
        id_token = {"iss": self.url, "aud": self.client_id, "sub": sub, "iat": now, "nbf": now,
                    "exp": now + self.lifetime, "sid": grant["sid"], "amr": amr, "email": address,
                    "email_verified": True, "name": self.people.get(address, address)}
        if not self.omit_auth_time:
            access["auth_time"] = id_token["auth_time"] = grant["auth_time"]
        if grant.get("nonce"):
            id_token["nonce"] = grant["nonce"]
        sign = lambda claims: jwt.encode(claims, self.key, algorithm="RS256",  # noqa: E731
                                         headers={"kid": self.kid, "typ": "JWT"})
        refresh = secrets.token_urlsafe(32)
        self.refresh[refresh] = {k: v for k, v in grant.items() if k != "nonce"}
        return {"access_token": sign(access), "id_token": sign(id_token), "refresh_token": refresh,
                "token_type": "Bearer", "expires_in": self.lifetime,
                "scope": f"openid profile email {self.scope}"}


def _page(issuer: Issuer, query: dict, session: dict | None) -> str:
    hidden = "".join(f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
                     for k, v in query.items())
    note = (f"<p>Signed in in this browser as {html.escape(session['address'])}. The app asked you to sign in "
            "again.</p>" if session else "")
    trial = getattr(issuer, "trial", False)
    title = "Trial sign-in" if trial else "Fake identity system"
    lead = ("These are invented people for the trial; no password is needed. Choose one to sign in."
            if trial else "Local testing only. Pick an invented person to sign in as.")
    rows = []
    for address, name in issuer.people.items():
        # In the trial each person signs in with the second step already done, so the app opens.
        without = ("" if trial else
                   f'<button class="quiet" name="person" value="{html.escape(address)}|0">Without second step'
                   '</button>')
        rows.append(
            f'<li><span>{html.escape(name)}<small>{html.escape(address)}</small></span>'
            f'<button name="person" value="{html.escape(address)}|1">Sign in</button>{without}</li>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font:15px system-ui;margin:0;background:#f3f3f1;color:#1c1c1c}}main{{max-width:520px;margin:64px auto;
background:#fff;border:1px solid #ddd;border-radius:8px;padding:28px 32px}}h1{{font-size:20px;margin:0 0 4px}}
p{{color:#555;margin:0 0 20px}}ul{{list-style:none;padding:0;margin:0}}li{{display:flex;gap:8px;align-items:center;
padding:10px 0;border-top:1px solid #eee}}li span{{flex:1;display:flex;flex-direction:column}}small{{color:#666}}
button{{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid #0b5cad;background:#0b5cad;color:#fff;
cursor:pointer}}button.quiet{{background:#fff;color:#0b5cad}}</style></head><body><main>
<h1>{title}</h1><p>{lead}</p>{note}
<form method="post" action="/authorize">{hidden}<ul>{''.join(rows)}</ul></form></main></body></html>"""


def handler_for(issuer: Issuer):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # one short line, never a token
            print(f"fake issuer: {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}", flush=True)

        def _cors(self):
            origin = self.headers.get("Origin")
            if origin in issuer.app_origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _json(self, status: int, body: dict):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location: str, cookie: str | None = None):
            self.send_response(302)
            self.send_header("Location", location)
            if cookie is not None:
                self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Lax"
                                 + ("; Max-Age=0" if cookie == "" else ""))
            self.end_headers()

        def _session(self) -> tuple[str | None, dict | None]:
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE and value in issuer.sessions:
                    return value, issuer.sessions[value]
            return None, None

        def _send_code(self, query: dict, session: dict, cookie: str | None = None):
            code = secrets.token_urlsafe(24)
            issuer.codes[code] = {"address": session["address"], "second_step": session["second_step"],
                                  "challenge": query["code_challenge"], "redirect_uri": query["redirect_uri"],
                                  "nonce": query.get("nonce"), "sid": session["sid"],
                                  "auth_time": session["auth_time"], "at": time.time()}
            back = {"code": code}
            if query.get("state"):
                back["state"] = query["state"]
            return self._redirect(f"{query['redirect_uri']}?{urlencode(back)}", cookie)

        def _form(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            return {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_GET(self):
            parts = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            if parts.path == "/.well-known/openid-configuration":
                return self._json(200, issuer.discovery())
            if parts.path == "/keys":
                return self._json(200, issuer.jwks())
            if parts.path == "/authorize":
                problem = self._check_authorize(query)
                if problem:
                    return self._json(400, {"error": "invalid_request", "error_description": problem})
                _cookie, session = self._session()
                prompt = query.get("prompt", "")
                if session is not None and prompt not in ("login", "select_account"):
                    return self._send_code(query, session)  # single sign-on: the same sid and auth_time
                if prompt == "none":
                    back = {"error": "login_required", **({"state": query["state"]} if query.get("state") else {})}
                    return self._redirect(f"{query['redirect_uri']}?{urlencode(back)}")
                data = _page(issuer, query, session).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return self.wfile.write(data)
            if parts.path == "/logout":
                cookie, _session = self._session()
                issuer.sessions.pop(cookie, None)
                target = query.get("post_logout_redirect_uri")
                if target in issuer.logout_redirects:
                    return self._redirect(target + (f"?state={query['state']}" if query.get("state") else ""), "")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0")
                self.end_headers()
                return self.wfile.write(b"Signed out of the fake identity system.")
            return self._json(404, {"error": "not_found"})

        def _check_authorize(self, q: dict) -> str | None:
            if q.get("client_id") != issuer.client_id:
                return "unknown client"
            if q.get("redirect_uri") not in issuer.redirects:
                return "redirect_uri is not registered"
            if q.get("response_type") != "code":
                return "only the code flow"
            if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
                return "PKCE with S256 is required"
            if issuer.scope not in (q.get("scope") or "").split():
                return "the API scope was not asked for"
            return None

        def do_POST(self):
            path = urlsplit(self.path).path
            form = self._form()
            if path == "/authorize":
                person = form.pop("person", "")
                address, _, second = person.rpartition("|")
                if self._check_authorize(form) or address not in issuer.people:
                    return self._json(400, {"error": "invalid_request"})
                # A real sign-in: a new auth_time. The same person in the same browser keeps the sid.
                cookie, session = self._session()
                if session is None or session["address"] != address:
                    issuer.sessions.pop(cookie, None)
                    cookie = secrets.token_urlsafe(24)
                    session = {"address": address, "sid": uuid.uuid4().hex}
                    issuer.sessions[cookie] = session
                session.update(second_step=second == "1", auth_time=int(time.time()))
                return self._send_code(form, session, cookie)
            if path == "/token":
                return self._token(form)
            return self._json(404, {"error": "not_found"})

        def _token(self, form: dict):
            if form.get("client_id") != issuer.client_id:
                return self._json(400, {"error": "invalid_client"})
            if form.get("grant_type") == "refresh_token":
                grant = issuer.refresh.pop(form.get("refresh_token", ""), None)
                if grant is None:
                    return self._json(400, {"error": "invalid_grant"})
                return self._json(200, issuer.tokens(grant))
            if form.get("grant_type") != "authorization_code":
                return self._json(400, {"error": "unsupported_grant_type"})
            grant = issuer.codes.pop(form.get("code", ""), None)
            if grant is None or time.time() - grant["at"] > CODE_SECONDS:
                return self._json(400, {"error": "invalid_grant"})
            if form.get("redirect_uri") != grant["redirect_uri"]:
                return self._json(400, {"error": "invalid_grant", "error_description": "redirect_uri"})
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not verifier or challenge != grant["challenge"]:
                return self._json(400, {"error": "invalid_grant", "error_description": "PKCE"})
            return self._json(200, issuer.tokens(grant))

    return Handler


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=9400)
    p.add_argument("--client-id", default="rfx-web")
    p.add_argument("--audience", default="rfx-api")
    p.add_argument("--scope", default="access_as_user")
    p.add_argument("--redirect", action="append", default=[], help="an allowed redirect address (repeat)")
    p.add_argument("--logout-redirect", action="append", help="an allowed address after sign-out (repeat)")
    p.add_argument("--app-origin", action="append", default=[], help="the web app's origin, for CORS (repeat)")
    p.add_argument("--people", action="append", help="another invented person, as address=Display Name")
    p.add_argument("--token-minutes", type=int, default=60)
    p.add_argument("--omit-auth-time", action="store_true",
                   help="leave auth_time out of the tokens, as an Entra registration without the optional claim")
    p.add_argument("--listen", default="127.0.0.1",
                   help="the address to listen on (0.0.0.0 inside a container of its own, for the setup's trial)")
    p.add_argument("--issuer-url", default=None,
                   help="the issuer as the browser and the API reach it (default http://localhost:PORT), e.g. "
                        "an https address of a proxy in front of it, for testing the setup")
    p.add_argument("--trial", action="store_true",
                   help="the wording of ./setup try: a trial sign-in page, one Sign in button per person")
    p.add_argument("--subject-salt", default="fake",
                   help="change it to give every person a new permanent id, as if their accounts were made again")
    args = p.parse_args(argv)
    if not args.redirect:
        p.error("--redirect is required")
    issuer = Issuer(args)
    server = ThreadingHTTPServer((args.listen, args.port), handler_for(issuer))
    print(f"fake issuer: {issuer.url} (local testing only)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
