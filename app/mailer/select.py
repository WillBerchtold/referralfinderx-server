"""Choosing the mail backend from the settings: `MAIL_BACKEND`.

* `MAIL_BACKEND=log` -- the default. Delivers nothing; logs the recipient's
  domain and the subject.
* `MAIL_BACKEND=smtp` -- any mail relay; needs `SMTP_HOST` (see smtp.py).
* `MAIL_BACKEND=cloudflare` -- needs `CLOUDFLARE_ACCOUNT_ID` and
  `CLOUDFLARE_EMAIL_TOKEN`.
* unset -- `cloudflare` when either Cloudflare setting is present (how
  installs set up before this setting existed keep working), else `log`.

Anything else refuses to start with one plain sentence.
"""
from __future__ import annotations

from .base import MailConfigError, Mailer
from .cloudflare import CloudflareMailer
from .log import LogMailer
from .smtp import SmtpMailer

BACKENDS: dict[str, type[Mailer]] = {
    LogMailer.key: LogMailer,
    SmtpMailer.key: SmtpMailer,
    CloudflareMailer.key: CloudflareMailer,
}


def _set(environ, name: str) -> bool:
    return bool((environ.get(name) or "").strip())


def backend_name(environ) -> str:
    name = (environ.get("MAIL_BACKEND") or "").strip().lower()
    if name:
        if name not in BACKENDS:
            raise MailConfigError(
                f"MAIL_BACKEND={name!r} is not a mail backend this API knows. Use one of: {', '.join(sorted(BACKENDS))}.")
        return name
    if _set(environ, "CLOUDFLARE_ACCOUNT_ID") or _set(environ, "CLOUDFLARE_EMAIL_TOKEN"):
        return CloudflareMailer.key
    return LogMailer.key


def select_mailer(environ) -> Mailer:
    """The backend `environ` configures, checked; MailConfigError when it
    cannot be used."""
    name = backend_name(environ)
    if name == SmtpMailer.key:
        return SmtpMailer.from_environ(environ)
    if name == CloudflareMailer.key:
        return CloudflareMailer.from_environ(environ)
    return LogMailer()
