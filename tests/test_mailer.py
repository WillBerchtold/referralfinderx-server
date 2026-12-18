"""The mail interface (app/mailer): each backend, how `MAIL_BACKEND` chooses
one, the refusals at start, and the proof the log backend never writes a
link. SMTP runs against a tiny server on 127.0.0.1 (tests/_smtp_fake.py) or a
stand-in for `smtplib`; Cloudflare is covered in test_email_transport.py.
Addresses are invented (example.com, example.org)."""
import email
import logging
import os
import smtplib
import socket
import subprocess
import sys
from email import policy
from pathlib import Path

import pytest

from app import emailer, mailer
from app.mailer import (
    CloudflareMailer,
    LogMailer,
    MailAttachment,
    MailConfigError,
    MailMessage,
    SmtpMailer,
    select_mailer,
)
from app.mailer import smtp as smtp_module

from . import _mail_fake
from ._smtp_fake import FakeSmtpServer

ROOT = Path(__file__).resolve().parent.parent
LINK = "https://app.example.org/#setup=SECRET-TOKEN-987"


def message(**kw):
    base = dict(to="dana@clinic.example.org", subject="You're invited", text=f"Open {LINK}",
                html=f'<p><a href="{LINK}">Open</a></p><img src="cid:logo">',
                sender="Example App <invites@example.org>", reply_to="hello@example.org",
                headers={"Auto-Submitted": "auto-generated"})
    base.update(kw)
    return MailMessage(**base)


@pytest.fixture(autouse=True)
def _a_full_host_name(monkeypatch):
    """smtplib names this machine in its greeting, and looks the name up when it has no dot, as on some CI runners.
    tests/no_live.py refuses that lookup, so the tests give a full name."""
    monkeypatch.setattr(socket, "getfqdn", lambda name="": "tests.example.org")


# --- choosing the backend ----------------------------------------------------

CF = {"CLOUDFLARE_ACCOUNT_ID": _mail_fake.ACCOUNT_ID, "CLOUDFLARE_EMAIL_TOKEN": "tok"}


@pytest.mark.parametrize("environ, kind", [
    ({}, LogMailer),
    ({"MAIL_BACKEND": "log"}, LogMailer),
    ({"MAIL_BACKEND": " LOG "}, LogMailer),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org"}, SmtpMailer),
    ({"MAIL_BACKEND": "cloudflare", **CF}, CloudflareMailer),
    # Unset, with the Cloudflare settings present: how older installs keep working.
    (CF, CloudflareMailer),
    # Set, it wins over the Cloudflare settings.
    ({"MAIL_BACKEND": "log", **CF}, LogMailer),
    # SMTP settings alone never switch the backend on.
    ({"SMTP_HOST": "mail.example.org"}, LogMailer),
])
def test_the_setting_chooses_the_backend(environ, kind):
    assert type(select_mailer(environ)) is kind


@pytest.mark.parametrize("environ, sentence", [
    ({"MAIL_BACKEND": "sendmail"}, "not a mail backend this API knows"),
    ({"MAIL_BACKEND": "smtp"}, "needs SMTP_HOST"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_PORT": "abc"}, "SMTP_PORT must be a number"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_PORT": "70000"}, "SMTP_PORT must be between"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_USERNAME": "u"}, "set together"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_PASSWORD": "p"}, "set together"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_STARTTLS": "maybe"}, "must be 1 or 0"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_STARTTLS": "0"}, "only allowed for a relay on this machine"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_SSL": "1", "SMTP_STARTTLS": "1"}, "use one"),
    ({"MAIL_BACKEND": "cloudflare"}, "needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_EMAIL_TOKEN"),
    ({"MAIL_BACKEND": "cloudflare", "CLOUDFLARE_ACCOUNT_ID": "../zones", "CLOUDFLARE_EMAIL_TOKEN": "t"}, "32-character"),
    # Unset, with only half of the Cloudflare settings: refused, not silently ignored.
    ({"CLOUDFLARE_EMAIL_TOKEN": "tok"}, "needs CLOUDFLARE_ACCOUNT_ID"),
])
def test_a_bad_setting_is_refused_in_one_sentence(environ, sentence):
    with pytest.raises(MailConfigError) as err:
        select_mailer(environ)
    assert sentence in str(err.value)
    assert "\n" not in str(err.value)


def test_a_refusal_never_repeats_a_secret():
    with pytest.raises(MailConfigError) as err:
        select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_PASSWORD": "hunter2-secret"})
    assert "hunter2" not in str(err.value)


def test_local_relay_may_skip_tls_and_other_hosts_may_not():
    for host in ("localhost", "127.0.0.1", "::1"):
        assert select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": host, "SMTP_STARTTLS": "0"}).starttls is False
    default = select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org"})
    assert (default.port, default.starttls, default.ssl_wrap) == (587, True, False)
    implicit = select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_SSL": "1"})
    assert (implicit.port, implicit.starttls, implicit.ssl_wrap) == (465, False, True)


def _boot(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SMTP_", "MAIL_", "CLOUDFLARE_"))}
    env.update({"AUTH_DEV_MODE": "1", "DATABASE_URL": f"sqlite:///{tmp_path}/boot.db", **extra})
    return subprocess.run([sys.executable, "-c", "import app.main"], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=180)


def test_the_api_does_not_start_on_a_bad_mail_setting(tmp_path):
    done = _boot(tmp_path, MAIL_BACKEND="smtp")
    assert done.returncode != 0
    assert "Refusing to start: MAIL_BACKEND=smtp needs SMTP_HOST." in done.stderr


def test_the_api_starts_with_the_default(tmp_path):
    done = _boot(tmp_path, DATABASE_URL=os.environ["DATABASE_URL"])   # the suite's own, already built
    assert done.returncode == 0, done.stderr


# --- the log backend ----------------------------------------------------------

def test_the_log_backend_delivers_nothing_and_says_so():
    result = LogMailer().send(message())
    assert (result.ok, result.why) == (False, "log_only")


def test_the_log_line_has_the_domain_and_subject_only(caplog):
    with caplog.at_level(logging.DEBUG):
        LogMailer().send(message(to="Dana Reyes <dana.reyes@clinic.example.org>"))
    (line,) = [r.getMessage() for r in caplog.records if r.name == "app.mailer.log"]
    assert "clinic.example" in line and "You're invited" in line
    for leak in ("dana", "Reyes", "SECRET-TOKEN", "app.example.org", "Open", "<p>"):
        assert leak not in line


def test_a_setup_link_never_reaches_the_log(monkeypatch, caplog):
    monkeypatch.setattr(mailer, "_current", LogMailer())
    with caplog.at_level(logging.DEBUG):
        sent = emailer.send_setup_email("dana.reyes@clinic.example.org", LINK, username="dana.r",
                                        invited_by="Sam Lee", org_name="Eastside Clinic")
        notice = emailer.send_admin_notice("dana.reyes@clinic.example.org", "A password was reset.",
                                           org_name="Eastside Clinic")
    assert sent is False and notice is False       # the callers fall back to showing the link
    assert "clinic.example" in caplog.text         # the domain is there ...
    for leak in ("SECRET-TOKEN", "#setup", "dana", "Reyes", "Sam Lee", "Eastside", "password was reset",
                 "app.example.org"):
        assert leak not in caplog.text, leak       # ... and nothing else


def test_a_subject_cannot_break_the_log_line(caplog):
    with caplog.at_level(logging.DEBUG):
        LogMailer().send(message(subject="Hello\r\nFAKE LINE: to evil@example.com"))
    (line,) = [r.getMessage() for r in caplog.records if r.name == "app.mailer.log"]
    assert "\n" not in line and "\r" not in line


# --- the SMTP backend ----------------------------------------------------------

def _local(server, **kw):
    return SmtpMailer("127.0.0.1", server.port, starttls=False, **kw)


def test_smtp_sends_a_whole_message_to_a_local_relay():
    logo = MailAttachment(content=b"\x89PNG-bytes", filename="logo.png", content_id="logo")
    with FakeSmtpServer() as server:
        result = _local(server, username="relay-user", password="relay-pass").send(message(attachments=(logo,)))
    assert (result.ok, result.why) == (True, "sent")
    (session,) = server.delivered
    assert session["auth"] == ("relay-user", "relay-pass")
    assert session["mail_from"].lower().startswith("mail from:<invites@example.org>")
    assert [r.lower() for r in session["rcpt"]] == ["rcpt to:<dana@clinic.example.org>"]
    parsed = email.message_from_string(session["data"], policy=policy.default)
    assert parsed["Subject"] == "You're invited"
    assert parsed["To"] == "dana@clinic.example.org"
    assert parsed["From"] == "Example App <invites@example.org>"
    assert parsed["Reply-To"] == "hello@example.org"
    assert parsed["Auto-Submitted"] == "auto-generated"
    assert parsed["Message-ID"].endswith("@example.org>")
    assert LINK in parsed.get_body(("plain",)).get_content()
    assert LINK in parsed.get_body(("html",)).get_content()
    (image,) = [p for p in parsed.walk() if p.get_content_type() == "image/png"]
    assert image["Content-ID"] == "<logo>" and image.get_content_disposition() == "inline"
    assert image.get_payload(decode=True) == b"\x89PNG-bytes"


def test_smtp_without_a_login_sends_no_login():
    with FakeSmtpServer() as server:
        assert _local(server).send(message()).ok is True
    assert server.sessions[0]["auth"] is None and "AUTH" not in server.sessions[0]["commands"]


def test_smtp_refuses_a_server_that_does_not_offer_tls_before_any_password():
    """STARTTLS is on: the fake offers none, so the client stops at once."""
    with FakeSmtpServer() as server:
        result = SmtpMailer("127.0.0.1", server.port, "relay-user", "relay-pass").send(message())
    assert (result.ok, result.why, result.error) == (False, "refused", "SMTPNotSupportedError")
    session = server.sessions[0]
    assert session["auth"] is None and session["data"] is None and "MAIL" not in session["commands"]


def test_smtp_reports_a_refused_login_without_the_password():
    with FakeSmtpServer(refuse_login=True) as server:
        result = _local(server, username="relay-user", password="relay-pass-9").send(message())
    assert (result.ok, result.why, result.status, result.error) == (False, "refused", 535, "SMTPAuthenticationError")
    assert "relay-pass-9" not in repr(result)
    assert "relay-pass-9" not in repr(_local(server, username="relay-user", password="relay-pass-9"))


def test_smtp_reports_a_refused_recipient():
    with FakeSmtpServer(refuse_recipient=True) as server:
        result = _local(server).send(message())
    assert (result.ok, result.why) == (False, "refused")
    assert result.error == "SMTPRecipientsRefused"


def test_smtp_reports_a_relay_that_is_not_there():
    with FakeSmtpServer() as server:
        port = server.port
    result = SmtpMailer("127.0.0.1", port, starttls=False, timeout=2).send(message())
    assert (result.ok, result.why) == (False, "network")
    assert result.error == "ConnectionRefusedError"


def test_smtp_refuses_a_header_that_would_split():
    bad = message(subject="Hi\r\nBcc: evil@example.com")
    result = SmtpMailer("127.0.0.1", 9, starttls=False).send(bad)
    assert (result.ok, result.why, result.error) == (False, "refused", "invalid_message")


class _StubSmtp:
    """Stands in for smtplib.SMTP / SMTP_SSL and records how it was used."""
    calls: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.calls.append(("connect", type(self).__name__, host, port, timeout, context is not None))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.calls.append(("ehlo",))

    def starttls(self, context=None):
        self.calls.append(("starttls", context is not None and context.verify_mode.name))

    def login(self, user, password):
        self.calls.append(("login", user))

    def send_message(self, mail):
        self.calls.append(("send",))


class _StubSmtpSsl(_StubSmtp):
    pass


@pytest.fixture()
def stub(monkeypatch):
    _StubSmtp.calls = []
    monkeypatch.setattr(smtp_module.smtplib, "SMTP", _StubSmtp)
    monkeypatch.setattr(smtp_module.smtplib, "SMTP_SSL", _StubSmtpSsl)
    return _StubSmtp.calls


def test_starttls_runs_before_the_login_and_checks_the_certificate(stub):
    mail = select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org",
                          "SMTP_USERNAME": "u", "SMTP_PASSWORD": "p"})
    assert mail.send(message()).ok is True
    steps = [c[0] for c in stub]
    assert steps == ["connect", "ehlo", "starttls", "ehlo", "login", "send"]
    assert stub[0] == ("connect", "_StubSmtp", "mail.example.org", 587, 10, False)
    assert stub[2] == ("starttls", "CERT_REQUIRED")


def test_implicit_tls_connects_encrypted_and_checks_the_certificate(stub):
    mail = select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org", "SMTP_SSL": "1"})
    assert mail.send(message()).ok is True
    assert stub[0] == ("connect", "_StubSmtpSsl", "mail.example.org", 465, 10, True)
    assert "starttls" not in [c[0] for c in stub]


def test_every_smtp_connection_has_a_timeout(stub):
    select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org"}).send(message())
    assert stub[0][4] == smtp_module.TIMEOUT_S


def test_a_timeout_is_a_network_failure(monkeypatch):
    def slow(*args, **kwargs):
        raise TimeoutError("timed out")
    monkeypatch.setattr(smtp_module.smtplib, "SMTP", slow)
    result = select_mailer({"MAIL_BACKEND": "smtp", "SMTP_HOST": "mail.example.org"}).send(message())
    assert (result.ok, result.why, result.error) == (False, "network", "TimeoutError")


def test_smtp_through_the_mail_builder(monkeypatch):
    """The setup mail, end to end, to a local relay: sender, reply address
    and link arrive as built, with no image part (no logo is shipped)."""
    with FakeSmtpServer() as server:
        monkeypatch.setattr(mailer, "_current", _local(server))
        monkeypatch.setattr(emailer, "MAIL_FROM", "Example App <invites@example.org>")
        assert emailer.send_setup_email("dana@clinic.example.org", LINK, username="dana.r") is True
    parsed = email.message_from_string(server.delivered[0]["data"], policy=policy.default)
    assert parsed["From"] == "Example App <invites@example.org>"
    assert parsed["Subject"] == "You're invited to ReferralFinderX"
    assert LINK in parsed.get_body(("plain",)).get_content()
    assert [p for p in parsed.walk() if p.get_content_maintype() == "image"] == []


# --- the Cloudflare backend, through the interface --------------------------------

def test_cloudflare_backend_returns_results_not_exceptions(monkeypatch):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch)
    result = mailer.current().send(message(attachments=()))
    assert (result.ok, result.why, result.status) == (True, "sent", 200)
    body = fake.posted[0]
    assert body["from"] == {"address": "invites@example.org", "name": "Example App"}
    assert "attachments" not in body


def test_an_unconfigured_cloudflare_backend_sends_nothing(monkeypatch):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch, account_id="", token="")
    result = mailer.current().send(message())
    assert (result.ok, result.why) == (False, "not_configured")
    assert fake.calls == []
    assert mailer.current().configured is False


# --- the default ---------------------------------------------------------------------

def test_with_no_mail_settings_the_default_is_the_log_backend(monkeypatch):
    monkeypatch.setattr(mailer, "_current", None)
    for name in [n for n in os.environ if n.startswith(("SMTP_", "CLOUDFLARE_"))] + ["MAIL_BACKEND"]:
        monkeypatch.delenv(name, raising=False)
    assert isinstance(mailer.current(), LogMailer)
