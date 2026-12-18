"""The SMTP backend: any mail relay, through the standard library.

Settings: SMTP_HOST (required), SMTP_PORT (587, or 465 with SMTP_SSL=1),
SMTP_USERNAME and SMTP_PASSWORD (both or neither), SMTP_STARTTLS (on by
default), SMTP_SSL (off by default; implicit TLS from the first byte).

The connection is encrypted before any password or message leaves. A server
that does not offer STARTTLS is refused, not used in the clear. The one
exception is a relay on this machine (localhost, 127.0.0.1, ::1) with
SMTP_STARTTLS=0.
"""
from __future__ import annotations

import ipaddress
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

from .base import MailAttachment, MailConfigError, Mailer, MailMessage, MailResult

TIMEOUT_S = 10
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def is_local(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _flag(environ, name: str, default: bool) -> bool:
    raw = (environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise MailConfigError(f"{name} must be 1 or 0.")


class SmtpMailer(Mailer):
    key = "smtp"

    def __init__(self, host: str, port: int, username: str = "", password: str = "", *,
                 starttls: bool = True, ssl_wrap: bool = False, timeout: float = TIMEOUT_S):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.starttls, self.ssl_wrap, self.timeout = starttls, ssl_wrap, timeout

    def __repr__(self) -> str:  # never shows the password
        return f"SmtpMailer(host={self.host!r}, port={self.port})"

    @classmethod
    def from_environ(cls, environ) -> SmtpMailer:
        def get(name):
            return (environ.get(name) or "").strip()

        host = get("SMTP_HOST")
        if not host:
            raise MailConfigError("MAIL_BACKEND=smtp needs SMTP_HOST.")
        ssl_wrap = _flag(environ, "SMTP_SSL", False)
        starttls_given = bool(get("SMTP_STARTTLS"))
        starttls = _flag(environ, "SMTP_STARTTLS", True)
        raw_port = get("SMTP_PORT")
        try:
            port = int(raw_port) if raw_port else (465 if ssl_wrap else 587)
        except ValueError:
            raise MailConfigError("SMTP_PORT must be a number.") from None
        if not 0 < port < 65536:
            raise MailConfigError("SMTP_PORT must be between 1 and 65535.")
        username, password = get("SMTP_USERNAME"), environ.get("SMTP_PASSWORD") or ""
        if bool(username) != bool(password):
            raise MailConfigError("SMTP_USERNAME and SMTP_PASSWORD must be set together, or both left empty.")
        if ssl_wrap and starttls_given and starttls:
            raise MailConfigError("SMTP_SSL=1 and SMTP_STARTTLS=1 are two different ways to encrypt; use one.")
        if not ssl_wrap and not starttls and not is_local(host):
            raise MailConfigError(
                "SMTP_STARTTLS=0 is only allowed for a relay on this machine (localhost, 127.0.0.1 or ::1); "
                "use SMTP_STARTTLS=1 or SMTP_SSL=1 for any other host.")
        return cls(host, port, username, password, starttls=starttls and not ssl_wrap, ssl_wrap=ssl_wrap)

    def _build(self, message: MailMessage) -> EmailMessage:
        mail = EmailMessage()
        mail["From"] = message.sender
        mail["To"] = message.to
        mail["Subject"] = message.subject
        mail["Date"] = formatdate(localtime=False)
        mail["Message-ID"] = make_msgid(domain=_sender_domain(message.sender))
        if message.reply_to:
            mail["Reply-To"] = message.reply_to
        for name, value in (message.headers or {}).items():
            mail[name] = value
        mail.set_content(message.text)
        mail.add_alternative(message.html, subtype="html")
        html_part: Any = mail.get_payload()[1]  # type: ignore[index]  # the HTML alternative added above
        for part in message.attachments:
            _attach(mail, html_part, part)
        return mail

    def send(self, message: MailMessage) -> MailResult:
        try:
            mail = self._build(message)
        except (ValueError, TypeError):
            return MailResult(False, "refused", error="invalid_message")
        try:
            if self.ssl_wrap:
                server = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout,
                                          context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with server:
                server.ehlo()
                if self.starttls:
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                if self.username:
                    server.login(self.username, self.password)
                server.send_message(mail)
        except smtplib.SMTPResponseException as exc:
            return MailResult(False, "refused", exc.smtp_code, type(exc).__name__)
        except smtplib.SMTPException as exc:
            return MailResult(False, "refused", error=type(exc).__name__)
        except OSError as exc:  # connection, timeout, TLS handshake
            return MailResult(False, "network", error=type(exc).__name__)
        return MailResult(True, "sent")


def _sender_domain(sender: str) -> str | None:
    domain = sender.rpartition("@")[2].strip(" >")
    return domain or None


def _attach(mail: EmailMessage, html_part: EmailMessage, part: MailAttachment) -> None:
    maintype, _, subtype = part.content_type.partition("/")
    subtype = subtype or "octet-stream"
    if part.inline:
        html_part.add_related(part.content, maintype=maintype, subtype=subtype,
                              cid=f"<{part.content_id}>" if part.content_id else None,
                              disposition="inline", filename=part.filename)
    else:
        mail.add_attachment(part.content, maintype=maintype, subtype=subtype, filename=part.filename)
