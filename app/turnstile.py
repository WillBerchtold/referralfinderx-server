"""Server-side check of a Cloudflare Turnstile token.

Sign-in never needed this: the sign-in form hands its token straight to
Supabase, which holds the Turnstile secret and checks it there. The
self-service reset route (app/routers/forgot_password.py) is the first public
route of ours that takes a token, so it is the first that has to check one
itself, with Cloudflare's siteverify endpoint.

`TURNSTILE_SECRET_KEY` is the secret half of the same site key the app's
widget already uses (the one Supabase holds for sign-in). Unset means "not
configured": the reset route then refuses outright (503) outside dev mode,
so deploying this code before the secret is set sends nothing to anyone.

Fails closed: a timeout, a network error, a non-JSON answer or anything but
`success: true` is a failed check. The token and the secret are never logged.

Test secrets answer locally off a production server: when
`TURNSTILE_SECRET_KEY` is one of Cloudflare's published test secrets and
`APP_ENV` does not mark a production server (`app/app_env.py`), `verify`
makes no network call and answers
what Cloudflare documents for that secret
(https://developers.cloudflare.com/turnstile/troubleshooting/testing/): the always-pass secret `1x...AA` accepts only the dummy token
`XXXX.DUMMY.TOKEN.XXXX` that the test site keys' widget hands out (test
secrets reject real tokens; the page names no code for that, so it is logged
as `invalid-input-response`), the always-fail `2x...AA` refuses every token
(`invalid-input-response`), and the already-spent `3x...AA` refuses every
token (`timeout-or-duplicate`). The empty and over-long token checks still
come first, and a refusal logs the same line as the network path (codes only).
This lets a local stack or a scanner with no outbound network reach the
paths behind a passing check. With `APP_ENV=production`, or any other
secret, the check always goes to siteverify.
"""
import logging
import os

import httpx

from .app_env import is_production

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
_TIMEOUT_S = 5
# Cloudflare documents tokens up to 2048 characters; the schema bounds the
# field to the same number, so this is only a belt for direct callers.
MAX_TOKEN_CHARS = 2048


def _secret() -> str:
    # Read per call, not at import: tests switch it on and off, and a secret
    # added in the dashboard reaches a restarted process either way.
    return os.environ.get("TURNSTILE_SECRET_KEY", "").strip()


def configured() -> bool:
    return bool(_secret())


# Cloudflare's published test secrets (always pass, always fail, already
# spent) and the dummy token the test site keys' widget hands out. The local
# stack's launch command uses them. With one of these off a production
# server, `verify` answers locally (module docstring), so no siteverify
# hostname is compared; on a production server the check always goes to
# siteverify and the hostname is always compared.
_ALWAYS_PASS = "1x0000000000000000000000000000000AA"
_ALWAYS_FAIL = "2x0000000000000000000000000000000AA"
_ALREADY_SPENT = "3x0000000000000000000000000000000AA"
_TEST_SECRETS = frozenset({_ALWAYS_PASS, _ALWAYS_FAIL, _ALREADY_SPENT})
TEST_SECRETS = _TEST_SECRETS  # app/main.py refuses to start with one of these on a production server
DUMMY_TOKEN = "XXXX.DUMMY.TOKEN.XXXX"


def _answers_locally(secret: str) -> bool:
    return secret in _TEST_SECRETS and not is_production()


def _local_error_codes(secret: str, token: str) -> list[str]:
    """What siteverify documents for a test secret; [] is a pass."""
    if secret == _ALREADY_SPENT:
        return ["timeout-or-duplicate"]
    if secret == _ALWAYS_PASS and token == DUMMY_TOKEN:
        return []
    return ["invalid-input-response"]


async def verify(token: str, remote_ip: str | None = None,
                 expected_hostname: str | None = None) -> bool:
    """Whether Cloudflare accepts `token`. Never raises. A test secret off a
    hosted server is answered locally, as Cloudflare documents (module
    docstring).

    `expected_hostname`: when given, the hostname
    siteverify reports the token was solved on must equal it (a token solved
    on another hostname the shared site key allows is refused). None, the
    default, checks success only."""
    secret = _secret()
    token = (token or "").strip()
    if not secret or not token or len(token) > MAX_TOKEN_CHARS:
        return False
    if _answers_locally(secret):
        codes = _local_error_codes(secret, token)
        if codes:
            logger.info("Turnstile check refused: %s", ",".join(codes))
            return False
        return True
    form = {"secret": secret, "response": token}
    if remote_ip and remote_ip != "unknown":
        form["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
            resp = await client.post(SITEVERIFY_URL, data=form)
        body = resp.json()
    except Exception as exc:  # network, timeout, non-JSON -- all a failed check
        logger.warning("Turnstile check could not complete: %s", type(exc).__name__)
        return False
    if not isinstance(body, dict):
        return False
    if body.get("success") is not True:
        codes = body.get("error-codes")
        codes = [str(c)[:40] for c in codes][:5] if isinstance(codes, list) else []
        logger.info("Turnstile check refused: %s", ",".join(codes) or "no codes")
        return False
    if expected_hostname is not None:
        hostname = body.get("hostname")
        if not isinstance(hostname, str) or hostname.strip().lower() != expected_hostname.strip().lower():
            logger.info("Turnstile check refused: hostname mismatch")
            return False
    return True
