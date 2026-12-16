# -*- coding: utf-8 -*-
"""Generates the 13 Supabase Auth email templates in the same design as
app/emailer.py (light theme): live-text name,
one table-cell button, the 6 px control radius, an Arial fallback stack,
light only (no dark-mode repaint, no scheme meta tags).

    python3 gen.py        # writes <slug>.html and manifest.json beside this file
    python3 validate.py   # tag balance, size, allowed variables per template

The templates are generated, never hand-edited: change this file, regenerate,
validate, commit the output.

The product name is `APP_NAME` (unset: ReferralFinderX), under the same rule
as the API's setting (app/app_name.py). The logo is optional:
`TEMPLATE_LOGO_URL`, an https address; unset, the masthead shows the name
only.

The application sends its own invite and recovery emails through its mail
backend (app/emailer.py, docs/mail.md), so Supabase sends these only if its
own emails are switched on. To use one, paste it by hand: open the template
in the Supabase dashboard (Authentication > Emails), set the subject from
manifest.json, replace the body source with the file, save. The security
notices (7-13) are sent only when their "Enable notification" toggle is on.

The invite and reset templates use the application's setup-link contract,
{{ .SiteURL }}/#setup_token={{ .TokenHash }}&type=invite|recovery, which
the web app reads; the others use Supabase's ConfirmationURL.
No organization is named anywhere; questions go to the deployment's public
address (CONTACT_ADDRESS), and the security notices' "didn't make this
change" line to SECURITY_ADDRESS; never a personal mailbox."""
import html
import json
import os
import re
import sys

OUT = os.path.dirname(os.path.abspath(__file__))

# The design's light-theme colors, written out (mail clients cannot read CSS variables).
CANVAS = "#ecede8"       # canvas: behind the card
RAISED = "#ffffff"       # sheet: the card
QUIET = "#f5f6f2"        # surface-2: link and code boxes
INK = "#131513"          # ink
SECONDARY = "#545954"    # muted
RULE = "#11763c"         # accent: the 2 px rule under the header
BORDER = "#e2e4de"       # line: hairlines
EDGE = "#c5c9c1"         # line-2: the card's edge
ACCENT = "#11763c"       # accent
ACTION_BG = "#11763c"    # accent
ACTION_BORDER = "#11763c"
ACTION_TEXT = "#f5fff7"  # accent-ink
RADIUS = "6px"           # the control radius

# Arial fallback stack: no web font carries any meaning here.
FONT_READING = "'Familjen Grotesk', Arial, Helvetica, sans-serif"
FONT_DISPLAY = FONT_READING
FONT_MONO = "'Courier New', Courier, monospace"

# The public address questions go to (set it to the one app/emailer.py sends as
# the Reply-To, MAIL_REPLY_TO). Never a personal mailbox. The default is a placeholder.
CONTACT_ADDRESS = os.environ.get("TEMPLATE_CONTACT_ADDRESS", "").strip() or "hello@example.org"
LINK_STYLE = f"color:{ACCENT};text-decoration:underline;"
CONTACT = (
    f'Questions? Write to <a href="mailto:{CONTACT_ADDRESS}" style="{LINK_STYLE}">{CONTACT_ADDRESS}</a>.'
)
# The security notices send an unexpected change to the security address,
# the one published for reporting exactly this. The default is a placeholder.
SECURITY_ADDRESS = os.environ.get("TEMPLATE_SECURITY_ADDRESS", "").strip() or "security@example.org"
# The product name. The templates are written with the default name and it is
# replaced on the way out (`add`), so the wording below reads naturally.
DEFAULT_NAME = "ReferralFinderX"
NAME = os.environ.get("APP_NAME", "").strip() or DEFAULT_NAME
if not re.fullmatch(r"[^\W_](?:[^\W_]|[ .,'’&+-]){0,39}", NAME):
    sys.exit("APP_NAME must be plain text of 1 to 40 characters (letters, digits, spaces and . , ' & + -)")
# The 32 px mark in the masthead, an https address on your own site. Unset: no image.
LOGO_URL = os.environ.get("TEMPLATE_LOGO_URL", "").strip()
if LOGO_URL and not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s\"'<>\\]*)?", LOGO_URL):
    sys.exit("TEMPLATE_LOGO_URL must be one https:// address of an image, or unset")
CONTACT_URGENT = (
    "If you didn't make this change, write to "
    f'<a href="mailto:{SECURITY_ADDRESS}" style="{LINK_STYLE}">{SECURITY_ADDRESS}</a> right away.'
)


def masthead():
    logo = (
        f'    <td style="padding-right:10px;"><img src="{LOGO_URL}" alt="ReferralFinderX" width="32" height="32" '
        f'style="display:block;"></td>\n'
        if LOGO_URL else ""
    )
    return f"""\
<!-- masthead: the optional mark and the name as live text, a 2px green rule under it -->
<tr><td style="padding:20px 40px 14px 40px;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
{logo}    <td style="font-family:{FONT_DISPLAY};font-size:19px;font-weight:bold;color:{INK};white-space:nowrap;">ReferralFinderX</td>
  </tr></table>
</td></tr>
<tr><td style="border-bottom:2px solid {RULE};font-size:0;line-height:0;">&nbsp;</td></tr>
"""


def heading_block(heading, ledes):
    paras = "\n  ".join(
        f'<p style="margin:0 0 {"12px" if i == 0 else "24px"} 0;font-family:{FONT_READING};font-size:15px;line-height:1.6;color:{INK};">{p}</p>'
        for i, p in enumerate(["Hi,"] + ledes)
    )
    return f"""\
<!-- heading and lede -->
<tr><td style="padding:32px 40px 0 40px;">
  <h1 style="margin:0 0 16px 0;font-family:{FONT_DISPLAY};font-weight:bold;font-size:22px;color:{INK};">{heading}</h1>
  {paras}
</td></tr>
"""


def fact_rows(rows):
    """rows: list of (label, value) -- the label, then its value right after
    it (no leader: a dotted line a mail client may not draw is invisible, so
    the value sits next to its label). A long value wraps instead of pushing
    the card sideways."""
    if not rows:
        return ""
    body = "".join(
        f"""\
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="max-width:100%;margin-bottom:8px;"><tr>
    <td valign="top" style="font-family:{FONT_READING};font-size:13px;color:{SECONDARY};white-space:nowrap;padding-right:8px;">{label}</td>
    <td valign="top" style="font-family:{FONT_READING};font-size:14px;color:{INK};word-break:break-all;">{value}</td>
  </tr></table>
"""
        for label, value in rows
    )
    return f"""\
<!-- facts: the label, then its value right after it -->
<tr><td style="padding:0 40px 24px 40px;">
{body}</td></tr>
"""


def stamp(label):
    return f"""\
  <div style="margin-top:12px;">
    <span style="display:inline-block;border:1px solid {INK};border-radius:4px;padding:2px 8px;font-family:{FONT_READING};font-size:12px;line-height:16px;color:{INK};">
      <span style="display:inline-block;width:4px;height:4px;border-radius:50%;background-color:{INK};margin-right:6px;vertical-align:middle;line-height:4px;font-size:4px;">&nbsp;</span>{label}
    </span>
  </div>
"""


def button_action(button_label, href, otp_token, stamp_label="One-time link"):
    """Button + link-out box + code-out box (the OTP alternative)."""
    return f"""\
<!-- the button (one table cell), plus a stamp naming what the link is -->
<tr><td style="padding:0 40px 24px 40px;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
    <td bgcolor="{ACTION_BG}" style="border-radius:{RADIUS};background-color:{ACTION_BG};border:1px solid {ACTION_BORDER};">
      <a href="{href}" style="display:inline-block;padding:12px 28px;font-family:{FONT_READING};font-size:15px;font-weight:bold;color:{ACTION_TEXT};text-decoration:none;border-radius:{RADIUS};">{button_label}</a>
    </td>
  </tr></table>
{stamp(stamp_label)}\
</td></tr>

<!-- the same link, written out -- clients strip buttons -->
<tr><td style="padding:0 40px 24px 40px;">
  <p style="margin:0 0 6px 0;font-family:{FONT_READING};font-size:13px;color:{SECONDARY};">Or copy this link into your browser:</p>
  <p style="margin:0 0 20px 0;padding:10px 12px;background-color:{QUIET};border:1px solid {BORDER};font-family:{FONT_MONO};font-size:12px;color:{INK};word-break:break-all;">{href}</p>
  <p style="margin:0 0 6px 0;font-family:{FONT_READING};font-size:13px;color:{SECONDARY};">Or enter this code by hand:</p>
  <p style="margin:0;padding:10px 12px;background-color:{QUIET};border:1px solid {BORDER};font-family:{FONT_MONO};font-size:20px;letter-spacing:.12em;color:{INK};">{otp_token}</p>
</td></tr>
"""


def link_action(button_label, href, stamp_label="One-time link"):
    """Button + link-out box, no code: the setup-link contract has no OTP."""
    return f"""\
<!-- the button (one table cell), plus a stamp naming what the link is -->
<tr><td style="padding:0 40px 24px 40px;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
    <td bgcolor="{ACTION_BG}" style="border-radius:{RADIUS};background-color:{ACTION_BG};border:1px solid {ACTION_BORDER};">
      <a href="{href}" style="display:inline-block;padding:12px 28px;font-family:{FONT_READING};font-size:15px;font-weight:bold;color:{ACTION_TEXT};text-decoration:none;border-radius:{RADIUS};">{button_label}</a>
    </td>
  </tr></table>
{stamp(stamp_label)}\
</td></tr>

<!-- the same link, written out -- clients strip buttons -->
<tr><td style="padding:0 40px 24px 40px;">
  <p style="margin:0 0 6px 0;font-family:{FONT_READING};font-size:13px;color:{SECONDARY};">Or copy this link into your browser:</p>
  <p style="margin:0;padding:10px 12px;background-color:{QUIET};border:1px solid {BORDER};font-family:{FONT_MONO};font-size:12px;color:{INK};word-break:break-all;">{href}</p>
</td></tr>
"""


def code_only_action(token, stamp_label="Verification code"):
    """Reauthentication -- no confirmation link exists, only the code."""
    return f"""\
<!-- the code, the primary action here -->
<tr><td style="padding:0 40px 24px 40px;">
  <p style="margin:0;padding:16px 12px;background-color:{QUIET};border:1px solid {BORDER};font-family:{FONT_MONO};font-size:28px;letter-spacing:.2em;color:{INK};text-align:center;">{token}</p>
{stamp(stamp_label)}\
</td></tr>
"""


def security_stamp_block(stamp_label="Security notice"):
    return f"""\
<tr><td style="padding:0 40px 24px 40px;">
{stamp(stamp_label)}\
</td></tr>
"""


def footer_block(paragraphs):
    body = "\n  ".join(
        f'<p style="margin:0 0 8px 0;font-family:{FONT_READING};font-size:13px;line-height:1.6;color:{SECONDARY};">{p}</p>'
        for p in paragraphs
    )
    return f"""\
<!-- footer -->
<tr><td style="border-top:1px solid {BORDER};font-size:0;line-height:0;">&nbsp;</td></tr>
<tr><td style="padding:20px 40px 32px 40px;">
  {body}
</td></tr>
"""


def document(title, body_rows):
    inner = "\n".join(body_rows)
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
</head>
<body style="margin:0;padding:0;background-color:{CANVAS};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:{CANVAS};padding:32px 16px;">
<tr><td align="center">
<!--[if mso]><table role="presentation" width="600" align="center" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<!-- the card shrinks to a narrow screen and stops at 600 px; Outlook for Windows ignores max-width, so it gets a fixed 600 px frame -->
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;background-color:{RAISED};border:1px solid {EDGE};border-radius:{RADIUS};">
{masthead()}
{inner}
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr>
</table>
</body>
</html>
"""


TEMPLATES = []


def add(slug, dashboard_name, subject, variables, doc):
    TEMPLATES.append(
        {
            "slug": slug,
            "dashboard_name": dashboard_name,
            "subject": subject.replace(DEFAULT_NAME, NAME),
            "variables": variables,
        }
    )
    path = os.path.join(OUT, f"{slug}.html")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(doc.replace(DEFAULT_NAME, html.escape(NAME, quote=True)))


# ---------------------------------------------------------------------------
# 1. Confirm sign up
# ---------------------------------------------------------------------------
href = "{{ .ConfirmationURL }}"
rows = [
    heading_block(
        "Confirm your email address",
        [
            "Confirm this email address to finish creating your ReferralFinderX account."
        ],
    ),
    fact_rows([("Sent to", "{{ .Email }}")]),
    button_action("Confirm your email", href, "{{ .Token }}"),
    footer_block(
        [
            "If the button, link, or code doesn't work, it may already have been used or expired. Ask for a new confirmation email and try again.",
            "Didn't create this account? You can ignore this email.",
            CONTACT,
        ]
    ),
]
add(
    "confirm-sign-up",
    "Confirm sign up",
    "ReferralFinderX: confirm your email address",
    ["Email", "ConfirmationURL", "Token"],
    document("Confirm your email address", rows),
)

# ---------------------------------------------------------------------------
# 2. Invite user -- wording mirrors app/emailer.py's "invite" kind so
# the Supabase-sent and application-sent invites never contradict each other.
# The link is the application's setup-link contract, not ConfirmationURL.
# ---------------------------------------------------------------------------
INVITE_HREF = "{{ .SiteURL }}/#setup_token={{ .TokenHash }}&type=invite"
RECOVERY_HREF = "{{ .SiteURL }}/#setup_token={{ .TokenHash }}&type=recovery"
rows = [
    heading_block(
        "You're invited to ReferralFinderX",
        [
            "You've been invited to ReferralFinderX, the directory staff use "
            "to find specialist offices, check insurance status, and keep "
            "contact details current. Use the link below to set your "
            "password and finish creating your account."
        ],
    ),
    fact_rows([("Sent to", "{{ .Email }}")]),
    link_action("Set your password", INVITE_HREF),
    footer_block(
        [
            "If the button or link doesn't work, it may already have been used or expired. Ask whoever invited you to send a new one.",
            "Didn't expect this invite? You can ignore this email.",
            CONTACT,
        ]
    ),
]
add(
    "invite-user",
    "Invite user",
    "ReferralFinderX: you're invited",
    ["Email", "SiteURL", "TokenHash"],
    document("You're invited to ReferralFinderX", rows),
)

# ---------------------------------------------------------------------------
# 3. Magic link or OTP
# ---------------------------------------------------------------------------
rows = [
    heading_block(
        "Sign in to ReferralFinderX",
        ["Use the link below to sign in to ReferralFinderX."],
    ),
    fact_rows([("Sent to", "{{ .Email }}")]),
    button_action("Sign in", href, "{{ .Token }}"),
    footer_block(
        [
            "If the button, link, or code doesn't work, it may already have been used or expired. Request a new sign-in link and try again.",
            "Didn't request this link? You can ignore this email.",
            CONTACT,
        ]
    ),
]
add(
    "magic-link-otp",
    "Magic link or OTP",
    "ReferralFinderX: your sign-in link",
    ["Email", "ConfirmationURL", "Token"],
    document("Sign in to ReferralFinderX", rows),
)

# ---------------------------------------------------------------------------
# 4. Change email address
# ---------------------------------------------------------------------------
rows = [
    heading_block(
        "Confirm your new email address",
        ["Confirm the new email address for your ReferralFinderX account."],
    ),
    fact_rows(
        [
            ("Current email", "{{ .Email }}"),
            ("New email", "{{ .NewEmail }}"),
        ]
    ),
    button_action("Confirm new email", href, "{{ .Token }}"),
    footer_block(
        [
            "If the button, link, or code doesn't work, it may already have been used or expired. Start the email change again from your account settings.",
            "Didn't request this change? You can ignore this email -- your email address won't change unless you use the link.",
            CONTACT,
        ]
    ),
]
add(
    "change-email-address",
    "Change email address",
    "ReferralFinderX: confirm your new email address",
    ["Email", "NewEmail", "ConfirmationURL", "Token"],
    document("Confirm your new email address", rows),
)

# ---------------------------------------------------------------------------
# 5. Reset password
# ---------------------------------------------------------------------------
rows = [
    heading_block(
        "Reset your password",
        [
            "A password reset was requested for your ReferralFinderX "
            "account. Use the link below to choose a new password."
        ],
    ),
    fact_rows([("Sent to", "{{ .Email }}")]),
    link_action("Choose a new password", RECOVERY_HREF),
    footer_block(
        [
            "If the button or link doesn't work, it may already have been used or expired. Request a new reset if you still need one.",
            "Didn't request this reset? You can ignore this email -- your password won't change unless you use the link.",
            CONTACT,
        ]
    ),
]
add(
    "reset-password",
    "Reset password",
    "ReferralFinderX: reset your password",
    ["Email", "SiteURL", "TokenHash"],
    document("Reset your password", rows),
)

# ---------------------------------------------------------------------------
# 6. Reauthentication -- no ConfirmationURL exists for this template; the
# code is the only action.
# ---------------------------------------------------------------------------
rows = [
    heading_block(
        "Confirm it's you",
        ["Enter this code to confirm the action on your ReferralFinderX account."],
    ),
    fact_rows([("Account", "{{ .Email }}")]),
    code_only_action("{{ .Token }}"),
    footer_block(
        [
            "If this code doesn't work, it may have expired. Start the action again to get a new code.",
            "Didn't try to do this? You can ignore this email.",
            CONTACT,
        ]
    ),
]
add(
    "reauthentication",
    "Reauthentication",
    "ReferralFinderX: your verification code",
    ["Email", "Token"],
    document("Confirm it's you", rows),
)

# ---------------------------------------------------------------------------
# Security notifications 7-13: informational only, no link and no Token
# (Supabase does not supply Token to these templates).
# ---------------------------------------------------------------------------


def security_doc(title, heading, lede, facts, stamp_label="Security notice"):
    rows = [
        heading_block(heading, [lede]),
        fact_rows(facts),
        security_stamp_block(stamp_label),
        footer_block(
            [
                "If you made this change, you don't need to do anything.",
                CONTACT_URGENT,
            ]
        ),
    ]
    return document(title, rows)


# 7. Password changed
add(
    "password-changed",
    "Password changed",
    "ReferralFinderX: your password was changed",
    ["Email"],
    security_doc(
        "Your password was changed",
        "Your password was changed",
        "The password on your ReferralFinderX account was changed.",
        [("Account", "{{ .Email }}")],
    ),
)

# 8. Email address changed
add(
    "email-address-changed",
    "Email address changed",
    "ReferralFinderX: your email address was changed",
    ["Email", "OldEmail"],
    security_doc(
        "Your email address was changed",
        "Your email address was changed",
        "The email address on your ReferralFinderX account was changed.",
        [
            ("Previous email", "{{ .OldEmail }}"),
            ("New email", "{{ .Email }}"),
        ],
    ),
)

# 9. Phone number changed -- Supabase supplies Phone/OldPhone/Data only for
# this template, not Email, so no "account" row names an address here.
add(
    "phone-number-changed",
    "Phone number changed",
    "ReferralFinderX: your phone number was changed",
    ["Phone", "OldPhone"],
    security_doc(
        "Your phone number was changed",
        "Your phone number was changed",
        "The phone number on your ReferralFinderX account was changed.",
        [
            ("Previous phone", "{{ .OldPhone }}"),
            ("New phone", "{{ .Phone }}"),
        ],
    ),
)

# 10. Sign-in method linked
add(
    "sign-in-method-linked",
    "Sign-in method linked",
    "ReferralFinderX: a sign-in method was linked",
    ["Email", "Provider"],
    security_doc(
        "A sign-in method was linked",
        "A sign-in method was linked",
        "A new way to sign in was linked to your ReferralFinderX account.",
        [
            ("Account", "{{ .Email }}"),
            ("Method", "{{ .Provider }}"),
        ],
    ),
)

# 11. Sign-in method removed
add(
    "sign-in-method-removed",
    "Sign-in method removed",
    "ReferralFinderX: a sign-in method was removed",
    ["Email", "Provider"],
    security_doc(
        "A sign-in method was removed",
        "A sign-in method was removed",
        "A way to sign in was removed from your ReferralFinderX account.",
        [
            ("Account", "{{ .Email }}"),
            ("Method", "{{ .Provider }}"),
        ],
    ),
)

# 12. MFA method added (Supabase dashboard: "Verification method added")
add(
    "mfa-method-added",
    "MFA method added",
    "ReferralFinderX: a verification method was added",
    ["Email", "FactorType"],
    security_doc(
        "A verification method was added",
        "A verification method was added",
        "A new verification method was added to your ReferralFinderX account.",
        [
            ("Account", "{{ .Email }}"),
            ("Method", "{{ .FactorType }}"),
        ],
    ),
)

# 13. MFA method removed (Supabase dashboard: "Verification method removed")
add(
    "mfa-method-removed",
    "MFA method removed",
    "ReferralFinderX: a verification method was removed",
    ["Email", "FactorType"],
    security_doc(
        "A verification method was removed",
        "A verification method was removed",
        "A verification method was removed from your ReferralFinderX account.",
        [
            ("Account", "{{ .Email }}"),
            ("Method", "{{ .FactorType }}"),
        ],
    ),
)

manifest_path = os.path.join(OUT, "manifest.json")
with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
    json.dump(TEMPLATES, f, indent=2)
    f.write("\n")

print(f"Wrote {len(TEMPLATES)} templates and manifest.json to {OUT}")
