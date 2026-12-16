"""The log backend: the default. It delivers nothing. It writes one log line
per mail with the recipient's domain and the subject, and never the address's
name part, the body, a link or a token."""
from __future__ import annotations

import logging
from email.utils import parseaddr

from .base import MailMessage, MailResult, Mailer

logger = logging.getLogger(__name__)

_SUBJECT_LIMIT = 120


def _domain(address: str) -> str:
    """The part after the last `@`, trimmed to something fit to print."""
    domain = parseaddr(address)[1].rpartition("@")[2].strip().lower()
    return "".join(ch for ch in domain if ch.isalnum() or ch in ".-")[:100] or "unknown"


def _plain(text: str) -> str:
    """One line, no control characters, cut to length."""
    return "".join(ch if ch.isprintable() else " " for ch in " ".join(str(text).split()))[:_SUBJECT_LIMIT]


class LogMailer(Mailer):
    key = "log"

    def send(self, message: MailMessage) -> MailResult:
        logger.info("Mail not delivered (MAIL_BACKEND=log): to a %s address, subject: %s",
                    _domain(message.to), _plain(message.subject))
        # Nothing left the server, so callers fall back to showing the link
        # on screen, exactly as they do when no mail service is set up.
        return MailResult(False, "log_only")
