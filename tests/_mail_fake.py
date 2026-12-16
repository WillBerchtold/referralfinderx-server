"""A fake Cloudflare Email Sending API for the mail tests -- no network.

The Cloudflare backend (`app/mailer/cloudflare.py`) reaches the provider only
through its module-level `httpx` name. `FakeCloudflare.install` makes it the
current mail backend and swaps that one name for a stand-in, so a test sees
exactly the request that would have left the process and chooses the answer,
and nothing else in the process (sign-in service calls, the operator-alert
push) is touched.

Response shapes follow the REST API reference
(https://developers.cloudflare.com/email-service/api/send-emails/rest-api/):
`{"success", "errors", "messages", "result": {"delivered", "permanent_bounces",
"queued"}}`, and errors as `{"code": <int>, "message": "email.sending.error.*"}`.
"""
import types

import httpx

from app import mailer
from app.mailer import cloudflare

ACCOUNT_ID = "0123456789abcdef0123456789abcdef"
TOKEN = "test-token-not-a-secret"


def configure(monkeypatch, account_id=ACCOUNT_ID, token=TOKEN):
    """The Cloudflare backend is current: by default a well-formed account
    id and a token."""
    monkeypatch.setattr(mailer, "_current", cloudflare.CloudflareMailer(account_id, token))


def accepted(recipient, *, bucket="delivered"):
    """A 2xx answer placing `recipient` in one result bucket."""
    result = {"delivered": [], "permanent_bounces": [], "queued": []}
    result[bucket] = [recipient]
    return {"success": True, "errors": [], "messages": [], "result": result}


def error(code, message):
    return {"success": False, "errors": [{"code": code, "message": message}],
            "messages": [], "result": None}


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = "" if body is None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no JSON body")
        return self._body


class FakeCloudflare:
    """Records each request and answers with `status`/`body`, or raises
    `exc` (an httpx error) instead. `body=None` with a 2xx status means
    "accepted, delivered to whoever was asked"."""

    def __init__(self, status=200, body=None, exc=None):
        self.status = status
        self.body = body
        self.exc = exc
        self.calls = []

    @property
    def posted(self):
        return [call["json"] for call in self.calls]

    def _answer(self, url, headers, json):
        self.calls.append({"url": url, "headers": headers, "json": json})
        if self.exc is not None:
            raise self.exc
        body = self.body
        if body is None and self.status < 400:
            body = accepted(json["to"][0])
        return FakeResponse(self.status, body)

    def install(self, monkeypatch, account_id=ACCOUNT_ID, token=TOKEN):
        configure(monkeypatch, account_id, token)
        fake = self

        def post(url, headers=None, json=None, timeout=None):
            return fake._answer(url, headers, json)

        class AsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, headers=None, json=None):
                return fake._answer(url, headers, json)

        monkeypatch.setattr(cloudflare, "httpx", types.SimpleNamespace(
            post=post, AsyncClient=AsyncClient, HTTPError=httpx.HTTPError,
        ))
        return self
