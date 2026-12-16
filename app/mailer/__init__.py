"""Outbound mail: one interface (`Mailer`), three backends (`LogMailer`,
`SmtpMailer`, `CloudflareMailer`), chosen by the `MAIL_BACKEND` setting. See
docs/mail.md.

The API selects its backend once at start and refuses to start when the
settings name none it can use. Code asks `current()`.
"""
from __future__ import annotations

import os

from .base import MailAttachment, MailConfigError, MailMessage, MailResult, Mailer
from .cloudflare import CloudflareMailer
from .log import LogMailer
from .select import BACKENDS, backend_name, select_mailer
from .smtp import SmtpMailer

_current: Mailer | None = None


def configure(environ=None) -> Mailer:
    """Select the backend from `environ` (the process environment by
    default) and make it current. Raises MailConfigError."""
    global _current
    _current = select_mailer(os.environ if environ is None else environ)
    return _current


def current() -> Mailer:
    """The backend this process uses; selected from the environment on first
    use when nothing has configured one yet."""
    return _current if _current is not None else configure()


__all__ = [
    "BACKENDS", "CloudflareMailer", "LogMailer", "MailAttachment", "MailConfigError", "MailMessage",
    "MailResult", "Mailer", "SmtpMailer", "backend_name", "configure", "current", "select_mailer",
]
