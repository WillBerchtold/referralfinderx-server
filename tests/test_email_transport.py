"""The Cloudflare mail backend (app/mailer/cloudflare.py, reached through app/emailer.py) against a
fake Cloudflare Email Sending API -- no network.

What these pin down:
- the request that leaves the process: the account-scoped REST path, the
  bearer token, a named `from`, `to` as a list, `reply_to`, HTML + text;
- how every Cloudflare answer maps onto the contract the routes already had:
  unconfigured -> False; any refusal (4xx, 5xx, 429 throttled / quota, a 2xx
  with `success: false`, a recipient bounced or suppressed on the spot, an
  unreadable body, a network error) -> the sender returns False -> 502 on
  `email_sent: false` for setup links; `queued` is sent.

Error shapes follow the REST reference
(https://developers.cloudflare.com/email-service/api/send-emails/rest-api/).
"""
import httpx
import pytest

from app import emailer

from . import _mail_fake
from .conftest import auth_headers  # noqa: F401  (fixtures come via conftest)


# Every way Cloudflare can say no. (status, body, exc)
REFUSALS = {
    "400 invalid schema": (400, _mail_fake.error(10001, "email.sending.error.invalid_request_schema"), None),
    "401 bad token": (401, _mail_fake.error(10101, "email.sending.error.authentication.unauthorized"), None),
    "403 not entitled (no Workers Paid)": (
        403, _mail_fake.error(10105, "email.sending.error.authentication.not_entitled"), None),
    "403 sending disabled": (403, _mail_fake.error(10203, "email.sending.error.email.sending_disabled"), None),
    "429 throttled / quota": (429, _mail_fake.error(10004, "email.sending.error.throttled"), None),
    "500 internal": (500, _mail_fake.error(10002, "email.sending.error.internal_server"), None),
    "503 no JSON": (503, None, None),
    "200 success false": (200, _mail_fake.error(10002, "email.sending.error.internal_server"), None),
    "200 not JSON": (200, "not json", None),
    "network error": (200, None, httpx.ConnectError("refused")),
}


class _NotJson(_mail_fake.FakeResponse):
    def json(self):
        raise ValueError("not JSON")


def _fake(monkeypatch, status, body, exc):
    fake = _mail_fake.FakeCloudflare(status=status, body=body, exc=exc)
    if body == "not json":

        def _answer(url, headers, json):
            fake.calls.append({"url": url, "headers": headers, "json": json})
            return _NotJson(status, None)

        fake._answer = _answer
    return fake.install(monkeypatch)


# --- the request itself ----------------------------------------------------

def test_the_request_is_the_documented_rest_call(monkeypatch):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch)
    assert emailer.send_setup_email("new.user@example.org", "https://example.org/setup/t") is True

    call = fake.calls[0]
    assert call["url"] == (
        f"https://api.cloudflare.com/client/v4/accounts/{_mail_fake.ACCOUNT_ID}/email/sending/send"
    )
    assert call["headers"] == {"Authorization": f"Bearer {_mail_fake.TOKEN}"}
    body = call["json"]
    assert body["from"] == {"address": "invites@example.org", "name": "ReferralFinderX"}
    assert body["to"] == ["new.user@example.org"]
    assert body["subject"] == "You're invited to ReferralFinderX"
    assert "https://example.org/setup/t" in body["html"]
    assert "https://example.org/setup/t" in body["text"]
    # invites@ is a sending name, not a mailbox: replies go to a person.
    assert body["reply_to"] == "hello@example.org"
    assert body["headers"] == {"Auto-Submitted": "auto-generated"}
    # No logo is shipped, so the mail carries no attachment (see test_setup_mail_design.py).
    assert "attachments" not in body


def test_a_bare_mail_from_is_sent_as_a_string(monkeypatch):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch)
    monkeypatch.setattr(emailer, "MAIL_FROM", "invites@send.example.org")
    assert emailer.send_setup_email("a@example.org", "https://example.org/s", kind="recovery") is True
    assert fake.posted[0]["from"] == "invites@send.example.org"
    assert fake.posted[0]["subject"] == "Reset your ReferralFinderX password"


# --- configuration -----------------------------------------------------------

@pytest.mark.parametrize("account_id,token", [
    ("", "tok"),
    (_mail_fake.ACCOUNT_ID, ""),
    ("not-an-account-id", "tok"),
    (_mail_fake.ACCOUNT_ID + "/../zones", "tok"),
])
def test_unconfigured_sends_nothing(monkeypatch, account_id, token):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch, account_id=account_id, token=token)
    assert emailer.email_configured() is False
    assert emailer.send_setup_email("a@example.org", "https://example.org/s") is False
    assert fake.calls == []


# --- refusals map to False / 502 ----------------------------------------------

@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_every_refusal_is_a_false_from_every_sender(monkeypatch, case):
    fake = _fake(monkeypatch, *REFUSALS[case])
    assert emailer.send_setup_email("a@example.org", "https://example.org/s") is False
    assert len(fake.calls) == 1


# --- 2xx result buckets --------------------------------------------------------

@pytest.mark.parametrize("bucket,ok", [
    ("delivered", True),
    ("queued", True),
    ("permanent_bounces", False),
])
def test_result_buckets(monkeypatch, bucket, ok):
    _mail_fake.FakeCloudflare(body=_mail_fake.accepted("A@Example.org", bucket=bucket)).install(monkeypatch)
    assert emailer.send_setup_email("a@example.org", "https://example.org/s") is ok


def test_a_suppressed_recipient_is_not_sent(monkeypatch):
    body = _mail_fake.accepted("someone.else@example.org")
    body["result"]["suppressed_recipients"] = ["a@example.org"]
    _mail_fake.FakeCloudflare(body=body).install(monkeypatch)
    assert emailer.send_setup_email("a@example.org", "https://example.org/s") is False


# --- the setup-link route keeps its soft failure --------------------------------

def test_refused_setup_mail_is_a_soft_false_not_an_exception(monkeypatch, caplog):
    _mail_fake.FakeCloudflare(
        status=429, body=_mail_fake.error(10004, "email.sending.error.throttled"),
    ).install(monkeypatch)
    with caplog.at_level("DEBUG"):
        assert emailer.send_setup_email("a@example.org", "https://example.org/setup/SECRET") is False
    assert "SECRET" not in caplog.text


def test_the_webhook_route_is_gone(client):
    assert client.post("/webhooks/resend", json={}).status_code in (404, 405)
