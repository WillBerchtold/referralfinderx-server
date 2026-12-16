"""The Cloudflare backend: Cloudflare Email Service, Email Sending REST API,
`POST /client/v4/accounts/{account_id}/email/sending/send`
(https://developers.cloudflare.com/email-service/api/send-emails/rest-api/).

Settings: CLOUDFLARE_ACCOUNT_ID (32 hex characters) and CLOUDFLARE_EMAIL_TOKEN
(an API token with the "Email Sending: Edit" permission). The sender's domain
must be onboarded under Email Service > Email Sending.
"""
from __future__ import annotations

import base64
import json
import re
from email.utils import parseaddr

import httpx

from .base import MailConfigError, MailMessage, MailResult, Mailer

_CF_API = "https://api.cloudflare.com/client/v4"
_TIMEOUT_S = 10

# The account id is interpolated into the request path, so anything but 32
# hex characters is refused rather than sent: a stray slash or query string in
# a setting must never reach a different API path with the token attached.
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Cloudflare's machine-readable error name, e.g. "email.sending.error.throttled".
# Anything not shaped like one is dropped from the log line.
_ERROR_NAME_RE = re.compile(r"^[a-z0-9_.]{1,80}$")


def _address(value: str):
    """A sender as the API wants it: a bare address stays a string, and
    "Name <address>" becomes {"address", "name"}."""
    name, addr = parseaddr(value)
    if name and addr:
        return {"address": addr, "name": name}
    return addr or value


def _error_name(resp) -> str:
    """Cloudflare's own error code and name, e.g. "10004
    email.sending.error.throttled", if the body parses and has them.

    Deliberately not `resp.text`: a provider's answer can echo back parts of
    what was sent, and a log line never carries free text. A `message` not
    shaped like a dotted error name is dropped."""
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError, AttributeError):
        return "unknown"
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list) or not errors or not isinstance(errors[0], dict):
        return "unknown"
    first = errors[0]
    code = first.get("code")
    code = str(code) if isinstance(code, int) and not isinstance(code, bool) else ""
    name = first.get("message")
    name = name if isinstance(name, str) and _ERROR_NAME_RE.fullmatch(name) else ""
    return " ".join(part for part in (code, name) if part) or "unknown"


def _interpret(resp, recipient: str) -> MailResult:
    """Turn one HTTP answer into a result.

    Success is HTTP 2xx with `"success": true` AND the recipient not listed
    under `permanent_bounces` or `suppressed_recipients`: a message that
    bounced on the spot answers 200. `queued` counts as sent."""
    if resp.status_code >= 400:
        return MailResult(False, "refused", resp.status_code, _error_name(resp))
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError, AttributeError):
        data = None
    if not isinstance(data, dict) or data.get("success") is not True:
        return MailResult(False, "refused", resp.status_code, _error_name(resp))
    result = data.get("result") if isinstance(data.get("result"), dict) else {}
    lost = set()
    for key in ("permanent_bounces", "suppressed_recipients"):
        value = result.get(key)
        if isinstance(value, list):
            lost.update(str(item).strip().lower() for item in value)
    if recipient.strip().lower() in lost:
        return MailResult(False, "bounced", resp.status_code)
    return MailResult(True, "sent", resp.status_code)


class CloudflareMailer(Mailer):
    key = "cloudflare"

    def __init__(self, account_id: str, token: str):
        self.account_id, self.token = account_id, token

    def __repr__(self) -> str:  # never shows the token
        return "CloudflareMailer()"

    @classmethod
    def from_environ(cls, environ) -> "CloudflareMailer":
        account_id = (environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
        token = (environ.get("CLOUDFLARE_EMAIL_TOKEN") or "").strip()
        if not token or not account_id:
            raise MailConfigError("MAIL_BACKEND=cloudflare needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_EMAIL_TOKEN.")
        if not _ACCOUNT_ID_RE.fullmatch(account_id):
            raise MailConfigError("CLOUDFLARE_ACCOUNT_ID must be the 32-character account id.")
        return cls(account_id, token)

    @property
    def configured(self) -> bool:
        return bool(self.token) and bool(_ACCOUNT_ID_RE.fullmatch(self.account_id))

    def _url(self) -> str:
        return f"{_CF_API}/accounts/{self.account_id}/email/sending/send"

    def _request(self, message: MailMessage) -> tuple[dict, dict]:
        body = {
            "from": _address(message.sender),
            "to": [message.to],
            "subject": message.subject,
            "html": message.html,
            "text": message.text,
        }
        if message.reply_to:
            body["reply_to"] = message.reply_to
        if message.headers:
            body["headers"] = dict(message.headers)
        if message.attachments:
            # The REST field names (`disposition`, `content_id`) are from
            # Cloudflare's own SDK types for this endpoint.
            body["attachments"] = [{
                "content": base64.b64encode(part.content).decode("ascii"),
                "filename": part.filename,
                "type": part.content_type,
                "disposition": "inline" if part.inline else "attachment",
                **({"content_id": part.content_id} if part.content_id else {}),
            } for part in message.attachments]
        return {"Authorization": f"Bearer {self.token}"}, body

    def send(self, message: MailMessage) -> MailResult:
        if not self.configured:
            return MailResult(False, "not_configured")
        headers, body = self._request(message)
        try:
            resp = httpx.post(self._url(), headers=headers, json=body, timeout=_TIMEOUT_S)
        except httpx.HTTPError as exc:
            return MailResult(False, "network", error=type(exc).__name__)
        return _interpret(resp, message.to)
