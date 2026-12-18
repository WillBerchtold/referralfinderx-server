"""pyjwt carries no reachable denial-of-service advisory.

pyjwt 2.13.0 had three, each reachable by any request with a crafted
`Authorization: Bearer` token, no valid token needed:

- GHSA-8wjv-2p76-3863 (fixed 2.14.0): a deeply nested token header raised
  RecursionError, which is not a PyJWTError, so it escaped
  `_verify_supabase_jwt` as an HTTP 500.
- GHSA-42vr-xj54-vc7v (fixed 2.15.0): the same through the payload parse.
- GHSA-2gx3-rcp4-g85q (fixed 2.14.0): unknown-kid JWKS fetch amplification
  (this API's own SigningKeyCache already bounds the fetches).

The lowest release fixing all three is 2.15.0 (OSV ranges). The first two
tests run the installed pyjwt; the pin tests hold requirements.txt and
requirements.lock (what a deploy installs) to it.
"""
import base64
import hashlib
import hmac
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import auth

from ._auth_providers import token_sign_in

BACKEND = Path(__file__).resolve().parent.parent
FIXED = (2, 15, 0)
SECRET = "fullcov-pyjwt-test-secret-not-real-anywhere"
ISSUER = "https://your-project-ref.supabase.co/auth/v1"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _nested(depth: int) -> bytes:
    return ("[" * depth + "]" * depth).encode()


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in text.split("."))


@pytest.fixture()
def hs256_mode(monkeypatch):
    token_sign_in(monkeypatch, secret=SECRET, issuer=ISSUER)


def _refused(token: str) -> int:
    with pytest.raises(HTTPException) as exc:
        auth.get_current_user(SimpleNamespace(state=SimpleNamespace()), authorization=f"Bearer {token}",
                              x_dev_user_email=None, x_dev_aal=None, db=None)
    return exc.value.status_code


def test_a_deeply_nested_header_is_a_401_not_a_500(hs256_mode):
    token = f"{_b64(_nested(100_000))}.{_b64(json.dumps({'sub': 'x'}).encode())}.{_b64(b'sig')}"
    assert _refused(token) == 401


def test_a_deeply_nested_payload_is_a_401_not_a_500(hs256_mode):
    """Signed with the right key, so the parse is reached after the signature
    check (the worst case: a leaked legacy secret, or a future path that
    parses before verifying)."""
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(_nested(100_000))
    signature = hmac.new(SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest()
    assert _refused(f"{header}.{body}.{_b64(signature)}") == 401


def test_requirements_pins_a_pyjwt_with_the_fixes():
    text = (BACKEND / "requirements.txt").read_text()
    match = re.search(r"^pyjwt\[crypto\]==([0-9.]+)\s*$", text, re.MULTILINE | re.IGNORECASE)
    assert match, "requirements.txt must pin pyjwt[crypto] exactly"
    assert _version(match.group(1)) >= FIXED


def test_the_installed_lock_agrees_with_requirements():
    wanted = re.search(r"^pyjwt\[crypto\]==([0-9.]+)", (BACKEND / "requirements.txt").read_text(),
                       re.MULTILINE | re.IGNORECASE).group(1)
    locked = re.findall(r"^pyjwt==([0-9.]+)(?=\s|$)", (BACKEND / "requirements.lock").read_text(),
                        re.MULTILINE | re.IGNORECASE)
    assert locked == [wanted]
