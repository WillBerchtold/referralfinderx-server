"""The mail interface: a plain message record, a plain result, and the class
every backend extends. Nothing here knows how mail is delivered."""
from __future__ import annotations

from dataclasses import dataclass, field


class MailConfigError(Exception):
    """The mail settings cannot be used. The text is one plain sentence that
    says what to fix, and never holds a setting's value."""


@dataclass(frozen=True)
class MailAttachment:
    """One part carried inside the message. With a `content_id` and
    `inline=True` the HTML can show it as `<img src="cid:...">`."""
    content: bytes
    filename: str
    content_type: str = "image/png"
    content_id: str = ""
    inline: bool = True


@dataclass(frozen=True)
class MailMessage:
    """One message to one recipient. `sender` is a bare address or
    "Name <address>"; `headers` are extra mail headers."""
    to: str
    subject: str
    text: str
    html: str
    sender: str = ""
    reply_to: str = ""
    headers: dict = field(default_factory=dict)
    attachments: tuple = ()


@dataclass(frozen=True)
class MailResult:
    """What one send came to. `ok` is the only thing a caller acts on. `why`
    is a short word for the log and never holds the message, a link or a
    secret: "sent", "not_configured", "log_only" (written to the log, not
    delivered), "network", "refused" (the service or server said no) or
    "bounced" (accepted, but the recipient was dropped on the spot).
    `error` is a short machine name, such as an exception class or an error
    code, and `status` the service's status or SMTP code."""
    ok: bool
    why: str
    status: int | None = None
    error: str = ""


class Mailer:
    """One way of sending mail. `key` is the `MAIL_BACKEND` value that
    chooses it. `send` blocks and never raises for a delivery failure."""
    key = ""

    @property
    def configured(self) -> bool:
        return True

    def send(self, message: MailMessage) -> MailResult:  # pragma: no cover - interface
        raise NotImplementedError
