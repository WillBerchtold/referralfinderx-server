"""Outbound email -- invites and password-recovery links, sent by this
application rather than by the sign-in service.

Why this exists at all: some sign-in services only email accounts whose
*identity* is a real mailbox, and this application deliberately keeps every
account's sign-in identity username-based (see routers/users.py -- the
synthetic domain). Usernames stay the identity everyone signs in and appears
under, and a real email address is used for *delivery only*, and only when an
Master chooses email delivery at account creation. So the application sends
its own mail, carrying the same one-time hashed-token setup link the
copy/paste flow mints.

This module builds the mails and hands each one to the chosen `Mailer`
(app/mailer, docs/mail.md): `log` (the default; writes a log line, delivers
nothing), `smtp` or `cloudflare`, picked by `MAIL_BACKEND`. The templates
live here, in the repository, so every mail reads identically and changes to
them are code-reviewed: one frame for every mail (`_frame`), an Arial sans
stack, an optional logo (`MAIL_LOGO_URL`), and a `Reply-To` that reaches a
person. The product name in every subject and line comes from `APP_NAME`
(app/app_name.py).

Failure is soft by design. `send_setup_email` returns False rather than
raising: the caller has already created the account and minted the link, and a
mail failure must degrade to the copy/paste flow, not unwind an account that
now exists. The route reports `email_sent` so the Master knows which happened.
The log backend delivers nothing, so it reports False as well and the link is
shown on screen. `MAIL_FROM` and `MAIL_REPLY_TO` set the sender and the reply
address; the sender's domain must be one the chosen service lets you send from.
Both defaults are example.org placeholders: set your own.
"""
import html
import logging
import os
import re
from email.utils import formataddr

from . import mailer, phi_guard
from .app_name import APP_NAME

logger = logging.getLogger(__name__)


MAIL_FROM = (
    os.environ.get("MAIL_FROM", "").strip() or formataddr((APP_NAME, "invites@example.org"))
)

# What one send came to (see app/mailer/base.py). Kept under this name for
# the callers and tests that already read it.
_Sent = mailer.MailResult


def email_configured() -> bool:
    """Whether the chosen mail backend can send. False only for a Cloudflare
    backend built without usable settings; the log backend and a checked
    SMTP backend are always ready."""
    try:
        return mailer.current().configured
    except mailer.MailConfigError:
        return False


def _send(message: dict) -> _Sent:
    """Send one message, blocking, through the chosen backend. `message`
    carries `to` (one address), `subject`, `html`, `text` and optionally
    `reply_to` and `headers`. Never raises for a delivery failure."""
    try:
        backend = mailer.current()
    except mailer.MailConfigError:
        return _Sent(False, "not_configured")
    return backend.send(mailer.MailMessage(
        to=message["to"], subject=message["subject"], text=message["text"], html=message["html"],
        sender=MAIL_FROM, reply_to=message.get("reply_to") or "",
        headers=dict(message.get("headers") or {}),
    ))


def _level(sent: _Sent) -> int:
    """A mail the log backend kept is expected, not a fault."""
    return logging.WARNING if sent.why == "log_only" else logging.ERROR


def _describe(sent: _Sent) -> str:
    """One short, free-text-free reason for a log line."""
    if sent.why == "refused":
        return f"refused: {sent.status} {sent.error}"
    if sent.why == "network":
        return f"failed: {sent.error}"
    return sent.why.replace("_", " ")


# --- The look -----------------------------------------------------------------
# One frame for every mail this module sends, in the product's brand (light
# theme): a plain canvas, one white card, the green accent, one button. Built
# the way mail clients need
# it: tables and inline styles only, 600px wide and fluid below that, a
# <style> block only for what inline styles cannot say (narrow screens), and
# a VML button for desktop Outlook.
#
# The values are the design tokens' light theme: mail clients cannot read
# CSS variables, so they are written in here. Light only: the mail declares
# no dark scheme and carries no dark repaint, so every client shows the light
# theme. The palette still survives the Gmail apps' own inversion: the button
# is a saturated mid-dark green (set as the `bgcolor` attribute AND
# `background-color`), which the inversion leaves alone, where a near-black
# button would come out as a light-gray slab. The font is an Arial
# stack: nothing here needs a web font to carry its meaning.
#
# The header shows the product name as live text. A logo is optional: set
# `MAIL_LOGO_URL` to an https address of a small square image (34 px shown;
# 136 px or so for sharp screens). Mail clients fetch it from that address,
# so host it where a cross-origin image load is allowed: WebKit blocks an
# image served with `Cross-Origin-Resource-Policy: same-site`, and the logo
# then shows as a broken "?" on iPhone. Unset, the mail carries no image.

_FONT = "'Familjen Grotesk', Arial, Helvetica, sans-serif"
_FONT_MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Courier New', monospace"

# The design tokens, light theme. Email clients cannot read CSS custom properties,
# so the values are inlined here. Canvas behind the card, sheet for the card,
# line-2 for its edge, line for hairlines, surface-2 for a quiet block.
_BG = "#ecede8"          # canvas
_CARD = "#ffffff"        # sheet
_INK = "#131513"         # ink
_MUTED = "#545954"       # muted
_FAINT = "#545954"       # muted (the faint step retired: muted passes 4.5:1)
_LINE = "#e2e4de"        # line
_EDGE = "#c5c9c1"        # line-2
_ACCENT = "#11763c"      # accent
_QUIET = "#f5f6f2"       # surface-2
_BUTTON = "#11763c"      # accent
_BUTTON_TEXT = "#f5fff7"  # accent-ink"

# One https address, no whitespace, quote marks or angle brackets, so it
# cannot leave the attribute it is written into.
_LOGO_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s\"'<>\\]*)?")
_LOGO_URL_MAX = 2000


def _resolve_logo_url(value: str | None) -> str:
    """`MAIL_LOGO_URL` checked: "" when unset or blank, else one https
    address. Anything else raises ValueError, so a bad value stops the start
    instead of every mail."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if len(raw) > _LOGO_URL_MAX or not _LOGO_URL_RE.fullmatch(raw):
        raise ValueError("MAIL_LOGO_URL must be one https:// address of an image, or unset")
    return raw


MAIL_LOGO_URL = _resolve_logo_url(os.environ.get("MAIL_LOGO_URL"))


# Selectors only; nothing here may read like a patient marker to the door
# check that also reads the internal mails' HTML (app/phi.py).
_STYLE = """
body { margin:0 !important; padding:0 !important; width:100% !important; }
a { text-decoration:none; }
@media only screen and (max-width:620px) {
  .rfx-shell { width:100% !important; }
  .rfx-pad { padding-left:24px !important; padding-right:24px !important; }
  .rfx-h1 { font-size:24px !important; line-height:32px !important; }
}
"""

# Pads the preheader so a client's inbox preview stops after it instead of
# running on into the body text.
_PREHEADER_PAD = "&#847;&zwnj;&nbsp;" * 40


def _p(text_html: str, *, size: int = 16, line: int = 26, cls: str = "rfx-ink",
       color: str = _INK, bottom: int = 16, weight: str = "normal") -> str:
    """One paragraph. `text_html` is already safe markup."""
    return (
        f'<p class="{cls}" style="margin:0 0 {bottom}px 0;font-family:{_FONT};font-size:{size}px;'
        f'line-height:{line}px;font-weight:{weight};color:{color};">{text_html}</p>'
    )


def _button(label: str, href: str) -> str:
    """The one call to action: a solid green, white-text button with a VML
    twin for desktop Outlook, which ignores padding and radius on links.
    `href` must already be escaped."""
    width = max(200, 18 + len(label) * 10)
    return f"""\
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:8px 0 24px 0;"><tr><td>
<!--[if mso]>
<v:roundrect xmlns:v="urn:schemas-microsoft-com:vml" xmlns:w="urn:schemas-microsoft-com:office:word" href="{href}" style="height:50px;v-text-anchor:middle;width:{width}px;" arcsize="12%" stroke="f" fillcolor="{_BUTTON}">
<w:anchorlock/>
<center style="color:{_BUTTON_TEXT};font-family:'Segoe UI', Arial, sans-serif;font-size:16px;font-weight:bold;">{label}</center>
</v:roundrect>
<![endif]-->
<!--[if !mso]><!-- -->
<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
<td class="rfx-btn" bgcolor="{_BUTTON}" style="border-radius:6px;background-color:{_BUTTON};">
<a class="rfx-btn-a" href="{href}" target="_blank" style="display:inline-block;padding:15px 30px;font-family:{_FONT};font-size:16px;line-height:20px;font-weight:700;color:{_BUTTON_TEXT};text-decoration:none;border-radius:6px;">{label}</a>
</td></tr></table>
<!--<![endif]-->
</td></tr></table>"""


def _frame(*, title: str, preheader: str, eyebrow: str, heading: str, body: str,
           footer: str) -> str:
    """The whole document around one message. Every argument is already
    safe markup (callers escape what they got from outside)."""
    name = html.escape(APP_NAME, quote=True)
    logo = (
        f'<img src="{html.escape(MAIL_LOGO_URL, quote=True)}" width="34" height="34" alt="{name}" '
        f'style="display:block;width:34px;height:34px;border:0;'
        f'font-family:{_FONT};font-size:12px;font-weight:700;line-height:34px;'
        f'text-align:center;color:{_ACCENT};">'
        if MAIL_LOGO_URL else ""
    )
    logo_cell = f'<td style="padding-right:12px;vertical-align:middle;">{logo}</td>' if logo else ""
    return f"""\
<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="format-detection" content="telephone=no, date=no, address=no, email=no, url=no">
<title>{title}</title>
<!--[if mso]><xml><o:OfficeDocumentSettings><o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml><![endif]-->
<style>{_STYLE}</style>
</head>
<body class="rfx-bg" style="margin:0;padding:0;background-color:{_BG};">
<div style="display:none;max-height:0;max-width:0;overflow:hidden;mso-hide:all;opacity:0;font-size:1px;line-height:1px;color:{_BG};">{preheader}{_PREHEADER_PAD}</div>
<table role="presentation" class="rfx-bg" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{_BG}" style="background-color:{_BG};">
<tr><td align="center" style="padding:40px 12px 48px 12px;">
<!--[if mso]><table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<table role="presentation" class="rfx-shell" width="600" cellpadding="0" cellspacing="0" border="0" style="width:600px;max-width:600px;">

<tr><td class="rfx-pad" style="padding:0 40px 24px 40px;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
    {logo_cell}
    <td class="rfx-ink" style="vertical-align:middle;font-family:{_FONT};font-size:18px;line-height:24px;font-weight:700;letter-spacing:-0.2px;color:{_INK};">{name}</td>
  </tr></table>
</td></tr>

<tr><td>
<table role="presentation" class="rfx-card" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{_CARD}" style="background-color:{_CARD};border:1px solid {_EDGE};border-radius:6px;">
<tr><td class="rfx-pad" style="padding:40px 40px 16px 40px;">
  <p class="rfx-accent" style="margin:0 0 12px 0;font-family:{_FONT};font-size:13px;line-height:18px;font-weight:700;letter-spacing:0.4px;color:{_ACCENT};">{eyebrow}</p>
  <h1 class="rfx-ink rfx-h1" style="margin:0 0 20px 0;font-family:{_FONT};font-size:28px;line-height:36px;font-weight:700;letter-spacing:-0.5px;color:{_INK};">{heading}</h1>
  {body}
</td></tr>
</table>
</td></tr>

<tr><td class="rfx-pad" style="padding:28px 40px 0 40px;">
  {footer}
</td></tr>

</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr>
</table>
</body>
</html>
"""


def _footer_line(text_html: str, bottom: int = 6) -> str:
    return (
        f'<p class="rfx-muted" style="margin:0 0 {bottom}px 0;font-family:{_FONT};font-size:12px;'
        f'line-height:18px;color:{_FAINT};">{text_html}</p>'
    )


# --- Invite and password-recovery mails -------------------------------------
# Subjects stay plain and specific: no capitals, no urgency, nothing a filter
# reads as a pitch.
_SUBJECTS = {
    "invite": f"You're invited to {APP_NAME}",
    "recovery": f"Reset your {APP_NAME} password",
}

# Where a human answer goes. `invites@` is a sending name, not a mailbox, so
# every setup mail says "reply here" and means the routed public address.
MAIL_REPLY_TO = os.environ.get("MAIL_REPLY_TO", "").strip() or "hello@example.org"
SUPPORT_ADDRESS = MAIL_REPLY_TO

# The token is single-use; its lifetime is the sign-in service's email OTP
# expiry, set to 1 hour. Change both together.
_EXPIRY = "The link works once and expires in 1 hour."

# A login stays signed in on one computer and one
# phone (app/user_sessions.py), and a second browser counts as a second
# computer, so the invite says to keep to one browser and install the site
# there. The browser's own install; there is no store app.
_INSTALL_TIP = (f"Use one browser for {APP_NAME}. If it offers Install or Add to Dock in its menu (Add to Home "
                "Screen on a phone), install it there and open it from that icon. Your login stays signed in on one "
                "computer and one phone, and a second browser counts as a second computer.")

_NAME_LIMIT = 80


def _a(name: str) -> str:
    """The name with "a" or "an" before it ("a ReferralFinderX account", "an
    Example Referrals account"), by its first letter."""
    return f"{'an' if name[:1].lower() in 'aeiou' else 'a'} {name}"


def _clean_name(value) -> str:
    """An inviter's or organization's name, fit to print, or "" to leave it
    out. These are stored free text, so they are folded to one line, cut to
    length, and run through the same patient-identifier check the public
    forms use -- a name the check dislikes is simply not printed (the mail
    falls back to wording without it) rather than blocking a staff member's
    invite."""
    text = " ".join(str(value or "").split())[:_NAME_LIMIT]
    if not text:
        return ""
    try:
        phi_guard.check_text("name", text)
    except Exception:  # PhiRefused, InvalidText, TextTooLong -- all mean "don't print it"
        return ""
    return text


def _who(invited_by: str, org_name: str) -> str:
    """Plain text naming who acted: "Dana Reyes at Eastside Health",
    "Dana Reyes", "Eastside Health", or "" when neither is printable."""
    if invited_by and org_name:
        return f"{invited_by} at {org_name}"
    return invited_by or org_name


def _setup_copy(kind: str, who: str, self_service: bool = False) -> dict:
    """The words of one setup mail, as plain text. Voice: short, confident,
    plain. `self_service` is the recovery mail the person asked
    for themselves on the sign-in screen (POST /auth/forgot-password), so it
    names no admin as the sender."""
    if kind == "recovery" and self_service:
        return {
            "preheader": f"Choose a new password for your {APP_NAME} account.",
            "eyebrow": "Password reset",
            "heading": "Reset your password",
            "lede": (f"Someone asked to reset the password on your {APP_NAME} account. "
                     "If that was you, choose a new one below."),
            "about": "",
            "button": "Choose a new password",
            "ignore": ("Didn't ask? Ignore this email. Your password stays the same, and the "
                       "link can't be used without this inbox."),
            "why": "a password reset was requested on the sign-in screen",
        }
    if kind == "invite":
        lede = (f"{who} set up {_a(APP_NAME)} account for you." if who
                else f"Your team set up {_a(APP_NAME)} account for you.")
        return {
            "preheader": (f"{who} added you. Set a password to get started." if who
                          else "Your team added you. Set a password to get started."),
            "eyebrow": "Account invite",
            "heading": f"Welcome to {APP_NAME}",
            "lede": lede,
            "about": (f"{APP_NAME} is your team's referral directory: the right "
                      "specialist, the plans they take, and contact details that stay current."),
            "button": "Set your password",
            "tip": _INSTALL_TIP,
            "ignore": ("Not expecting this? You can ignore this email. Nothing happens "
                       "until the link is used."),
            "why": (f"{who} created {_a(APP_NAME)} account" if who
                    else f"{_a(APP_NAME)} account was created"),
        }
    lede = (f"{who} sent you a link to choose a new password." if who
            else f"Your {APP_NAME} admin sent you a link to choose a new password.")
    return {
        "preheader": f"Choose a new password for your {APP_NAME} account.",
        "eyebrow": "Password reset",
        "heading": "Reset your password",
        "lede": lede,
        "about": "",
        "button": "Choose a new password",
        "ignore": ("Not expecting this? You can ignore this email. Your password "
                   "stays the same until the link is used."),
        "why": (f"{who} requested a password reset" if who
                else "a password reset was requested"),
    }


def _setup_parts(kind: str, to_email: str, setup_link: str, *, username: str = "",
                 invited_by: str = "", org_name: str = "", self_service: bool = False) -> dict:
    """Subject, HTML and text for one setup mail. `to_email`, `setup_link`,
    `username` and the names are escaped before they land in markup."""
    who = _who(_clean_name(invited_by), _clean_name(org_name))
    username = " ".join(str(username or "").split())[:_NAME_LIMIT]
    copy = _setup_copy(kind, who, self_service)
    esc = lambda value: html.escape(value, quote=True)  # noqa: E731
    link = esc(setup_link)
    support = esc(SUPPORT_ADDRESS)

    body = _p(esc(copy["lede"]))
    if copy["about"]:
        body += _p(esc(copy["about"]), size=15, line=24, cls="rfx-muted", color=_MUTED, bottom=24)
    if username:
        body += f"""\
<table role="presentation" class="rfx-soft" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{_QUIET}" style="background-color:{_QUIET};border:1px solid {_LINE};border-radius:6px;margin:0 0 24px 0;">
<tr><td style="padding:14px 18px;">
  <p class="rfx-muted" style="margin:0 0 2px 0;font-family:{_FONT};font-size:12px;line-height:18px;color:{_MUTED};">Your username</p>
  <p class="rfx-ink" style="margin:0;font-family:{_FONT_MONO};font-size:16px;line-height:24px;font-weight:700;color:{_INK};">{esc(username)}</p>
  <p class="rfx-muted" style="margin:4px 0 0 0;font-family:{_FONT};font-size:12px;line-height:18px;color:{_MUTED};">You sign in with this, not your email address.</p>
</td></tr></table>"""
    body += _button(esc(copy["button"]), link)
    body += _p(esc(_EXPIRY), size=14, line=22, cls="rfx-muted", color=_MUTED, bottom=24)
    if copy.get("tip"):
        body += _p(esc(copy["tip"]), size=14, line=22, cls="rfx-muted", color=_MUTED, bottom=24)
    body += f"""\
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td class="rfx-rule" style="border-top:1px solid {_LINE};padding:20px 0 8px 0;">
  <p class="rfx-muted" style="margin:0 0 4px 0;font-family:{_FONT};font-size:12px;line-height:18px;color:{_FAINT};">Button not working? Copy this link into your browser:</p>
  <p style="margin:0 0 16px 0;font-family:{_FONT};font-size:12px;line-height:18px;word-break:break-all;"><a class="rfx-muted" href="{link}" target="_blank" style="font-size:12px;color:{_FAINT};text-decoration:underline;">{link}</a></p>
  <p class="rfx-muted" style="margin:0;font-family:{_FONT};font-size:13px;line-height:20px;color:{_MUTED};">{esc(copy["ignore"])}</p>
</td></tr></table>"""

    footer = (
        _footer_line(f"Sent to {esc(to_email)} because {esc(copy['why'])} for this address.")
        + _footer_line(
            f'Questions? Reply to this email or write to <a class="rfx-muted" href="mailto:{support}" '
            f'style="color:{_FAINT};text-decoration:underline;">{support}</a>.'
        )
        + _footer_line(html.escape(APP_NAME, quote=True), bottom=0)
    )
    html_doc = _frame(
        title=esc(_SUBJECTS[kind]), preheader=esc(copy["preheader"]), eyebrow=esc(copy["eyebrow"]),
        heading=esc(copy["heading"]), body=body, footer=footer,
    )

    lines = [copy["heading"], "", copy["lede"]]
    if copy["about"]:
        lines += ["", copy["about"]]
    if username:
        lines += ["", f"Your username: {username}", "(You sign in with this, not your email address.)"]
    lines += [
        "", f"{copy['button']}:", setup_link, "", _EXPIRY, "",
        *([copy["tip"], ""] if copy.get("tip") else []),
        copy["ignore"], "",
        "--", f"Sent to {to_email} because {copy['why']} for this address.",
        f"Questions? Reply to this email or write to {SUPPORT_ADDRESS}.",
        APP_NAME, "",
    ]
    return {"subject": _SUBJECTS[kind], "html": html_doc, "text": "\n".join(lines)}


def send_setup_email(to_email: str, setup_link: str, kind: str = "invite", *,
                     username: str = "", invited_by: str = "", org_name: str = "",
                     self_service: bool = False) -> bool:
    """Deliver a setup or recovery link. Returns whether it was sent.

    `username` is the sign-in name the mail prints (accounts sign in by
    username, not email); `invited_by` and `org_name` say who sent it. All
    three are optional and the copy reads naturally without them.

    Never raises: by the time this runs the account exists and the link is
    valid, so the worst outcome of a mail failure is the copy/paste flow --
    which is exactly what the False return tells the route to fall back to.
    The link itself is never logged; it is a live credential-issuing token.
    """
    if not email_configured():
        logger.warning("Setup email not sent: the mail backend is not configured")
        return False
    if kind not in _SUBJECTS:
        raise ValueError(f"Unknown email kind {kind!r}")
    parts = _setup_parts(kind, to_email, setup_link, username=username,
                         invited_by=invited_by, org_name=org_name, self_service=self_service)
    sent = _send({
        "to": to_email,
        "subject": parts["subject"],
        "reply_to": MAIL_REPLY_TO,
        # RFC 3834: machine-sent, so out-of-office robots don't answer it.
        "headers": {"Auto-Submitted": "auto-generated"},
        "html": parts["html"],
        "text": parts["text"],
    })
    if not sent.ok:
        # Never the recipient's address, like every other mail log line here.
        logger.log(_level(sent), "Setup email (%s) not sent: %s", kind, _describe(sent))
    return sent.ok


ADMIN_NOTICE_SUBJECT = "An account at your clinic was changed"


def send_admin_notice(to_email: str, summary: str, *, org_name: str = "") -> bool:
    """Tell one person that an account in their clinic was changed from the
    server's admin command (`python -m app.admin recover`). `summary` is the
    same fixed sentence the in-app alert shows; it never holds a password, a
    token or a link. Returns whether it was sent; never raises."""
    if not email_configured():
        logger.warning("Admin notice not sent: the mail backend is not configured")
        return False
    esc = lambda value: html.escape(value, quote=True)  # noqa: E731
    where = _clean_name(org_name)
    lede = f"An account at {where} was changed." if where else "An account at your clinic was changed."
    after = ("You can see the change in Logs. If nobody at your clinic asked for it, "
             "tell your clinic's administrator today.")
    body = _p(esc(lede)) + _p(esc(summary)) + _p(esc(after), size=14, line=22, cls="rfx-muted", color=_MUTED)
    footer = _footer_line(f"Sent to {esc(to_email)} because an account at your clinic was changed.", bottom=0)
    html_doc = _frame(title=esc(ADMIN_NOTICE_SUBJECT), preheader=esc(summary), eyebrow="Account change",
                      heading="An account was changed", body=body, footer=footer)
    text_body = "\n".join(["An account was changed", "", lede, "", summary, "", after, "",
                           "--", f"Sent to {to_email} because an account at your clinic was changed.", ""])
    sent = _send({
        "to": to_email,
        "subject": ADMIN_NOTICE_SUBJECT,
        "reply_to": MAIL_REPLY_TO,
        "headers": {"Auto-Submitted": "auto-generated"},
        "html": html_doc,
        "text": text_body,
    })
    if not sent.ok:
        logger.log(_level(sent), "Admin notice not sent: %s", _describe(sent))
    return sent.ok
