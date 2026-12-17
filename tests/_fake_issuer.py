"""A fake OpenID Connect issuer, in the test process: its own keys, its own
discovery document and key set, and access tokens shaped like Microsoft
Entra's v2.0 tokens (or a plain issuer's). Nothing leaves the process: the
provider under test is handed `fetch` in place of the network.

Invented tenant, clients and people only.
"""
from __future__ import annotations

import base64
import json
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app import auth_provider
from app.auth_provider.oidc import Discovery, OidcProvider, OidcSettings

TENANT = "11111111-2222-4333-8444-555555555555"
OTHER_TENANT = "99999999-8888-4777-8666-555555555555"
ISSUER = f"https://login.microsoftonline.com/{TENANT}/v2.0"
CLIENT_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
API_ID = "12345678-1234-4234-8234-123456789abc"
GRAPH = "00000003-0000-0000-c000-000000000000"
SCOPE = "access_as_user"
FRONTEND = "https://app.example.test"
JWKS_URI = f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys"

BASE_ENV = {
    "AUTH_PROVIDER": "oidc", "OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": CLIENT_ID, "OIDC_AUDIENCE": API_ID,
    "OIDC_SCOPE": f"api://{API_ID}/{SCOPE}", "OIDC_SECOND_STEP": "token", "FRONTEND_URL": FRONTEND,
    "DATABASE_URL": "sqlite:///local.db", "APP_ENV": "production",
}


def _b64(n: int, size: int | None = None) -> str:
    raw = n.to_bytes(size or (n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakeIssuer:
    """Keys by id, a discovery document and a token mint. `reachable=False`
    makes every fetch fail, as an issuer that is down."""

    def __init__(self, issuer: str = ISSUER, jwks_uri: str = JWKS_URI):
        self.issuer = issuer
        self.jwks_uri = jwks_uri
        self.keys: dict[str, rsa.RSAPrivateKey] = {}
        self.ec_keys: dict[str, ec.EllipticCurvePrivateKey] = {}
        self.reachable = True
        self.fetches = 0
        self.discovery_issuer = issuer
        self.current = self.add_key()
        # One browser session's `auth_time`, by its `sid`: Entra keeps it for every token of that session (a
        # refresh, a later single sign-on) until the person signs in again. `sign_in_again` moves it.
        self.auth_times: dict[str, int] = {}

    def sign_in_again(self, sid: str, at: int | None = None) -> int:
        """The person proved who they are again (prompt=login): the same sid, a new auth_time."""
        self.auth_times[sid] = at if at is not None else max(int(time.time()), self.auth_times.get(sid, 0) + 1)
        return self.auth_times[sid]

    def add_key(self) -> str:
        kid = uuid.uuid4().hex[:16]
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return kid

    def add_ec_key(self) -> str:
        kid = "ec-" + uuid.uuid4().hex[:12]
        self.ec_keys[kid] = ec.generate_private_key(ec.SECP256R1())
        return kid

    def rotate(self, *, drop_old: bool = False) -> str:
        old = self.current
        self.current = self.add_key()
        if drop_old:
            del self.keys[old]
        return self.current

    def jwks(self) -> dict:
        keys = []
        for kid, key in self.keys.items():
            pub = key.public_key().public_numbers()
            keys.append({"kty": "RSA", "use": "sig", "kid": kid, "n": _b64(pub.n), "e": _b64(pub.e)})
        for kid, key in self.ec_keys.items():
            pub = key.public_key().public_numbers()
            keys.append({"kty": "EC", "use": "sig", "kid": kid, "crv": "P-256",
                         "x": _b64(pub.x, 32), "y": _b64(pub.y, 32)})
        return {"keys": keys}

    def discovery(self) -> dict:
        return {"issuer": self.discovery_issuer, "jwks_uri": self.jwks_uri,
                "authorization_endpoint": f"{self.issuer}/authorize", "token_endpoint": f"{self.issuer}/token"}

    def fetch(self, url: str) -> dict:
        self.fetches += 1
        if not self.reachable:
            raise ConnectionError("issuer unreachable")
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return self.discovery()
        if url == self.jwks_uri:
            return self.jwks()
        raise ValueError(f"unexpected address {url}")

    # --- tokens ------------------------------------------------------------

    def claims(self, oid: str, email: str, /, **overrides) -> dict:
        now = int(time.time())
        claims = {
            "aud": API_ID, "iss": self.issuer, "iat": now - 5, "nbf": now - 5, "exp": now + 3600,
            "aio": "opaque", "amr": ["pwd", "mfa"], "azp": CLIENT_ID, "azpacr": "0", "name": "Invented Person",
            "oid": oid, "preferred_username": email, "rh": "opaque", "scp": SCOPE, "sid": f"sid-{oid}",
            "sub": f"pairwise-{oid[:8]}", "tid": TENANT, "uti": uuid.uuid4().hex, "ver": "2.0",
        }
        for key, value in overrides.items():
            if value is _DROP:
                claims.pop(key, None)
            else:
                claims[key] = value
        if "auth_time" not in overrides:
            claims["auth_time"] = self.auth_times.setdefault(str(claims.get("sid")), now - 5)
        return claims

    def sign(self, claims: dict, *, kid: str | None = None, alg: str = "RS256", headers: dict | None = None) -> str:
        kid = kid or self.current
        key = self.ec_keys[kid] if kid in self.ec_keys else self.keys[kid]
        return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid, "typ": "JWT", **(headers or {})})

    def token(self, oid: str, email: str, /, **overrides) -> str:
        return self.sign(self.claims(oid, email, **overrides))


_DROP = object()
DROP = _DROP


def unsigned(claims: dict, header: dict) -> str:
    """A token with the header and claims as given and no valid signature."""
    def part(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{part(header)}.{part(claims)}."


def provider_for(issuer: FakeIssuer, **settings) -> OidcProvider:
    environ = {**BASE_ENV, "OIDC_ISSUER": issuer.issuer, **settings}
    environ = {k: v for k, v in environ.items() if v is not None}
    parsed = OidcSettings(environ)
    return OidcProvider(parsed, discovery=Discovery(parsed.issuer, development=parsed.development, fetch=issuer.fetch))


def install(monkeypatch, issuer: FakeIssuer, **settings) -> OidcProvider:
    provider = provider_for(issuer, **settings)
    monkeypatch.setattr(auth_provider, "_current", provider)
    return provider
