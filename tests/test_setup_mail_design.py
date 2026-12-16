"""The mail design (app/emailer.py `_frame` and friends).

Mail clients are hard on mail: serif fallbacks creep in, a near-black button gets inverted to light grey in dark mode, and
a giant boxed raw link reads as spam. These tests pin the answers to those
and the deliverability basics, without a network.

The look follows the app's design standard: an Arial fallback stack, the
6 px control radius, the name as one piece of live text, the light theme
only (no dark repaint or its meta tags), and the standard's light values
(canvas #ecede8, ink #131513, accent #11763c).
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from email.utils import parseaddr

import pytest

from app import emailer

from . import _mail_fake

LINK = "https://app.example.org/#setup=SECRET-TOKEN-123"


def _send_setup(monkeypatch, **kwargs):
    fake = _mail_fake.FakeCloudflare().install(monkeypatch)
    kind = kwargs.pop("kind", "invite")
    assert emailer.send_setup_email("dana@clinic.example.org", LINK, kind=kind, **kwargs) is True
    return fake.posted[0]


# --- images, fonts, theme, button and link ------------------------------------

def test_without_a_logo_url_the_mail_carries_no_image(monkeypatch):
    monkeypatch.setattr(emailer, "MAIL_LOGO_URL", "")
    body = _send_setup(monkeypatch)
    assert "<img" not in body["html"]
    assert "cid:" not in body["html"]
    assert "attachments" not in body
    assert ">ReferralFinderX</td>" in body["html"]  # the name as live text stays


def test_a_logo_url_is_one_sized_image_with_the_name_as_alt(monkeypatch):
    monkeypatch.setattr(emailer, "MAIL_LOGO_URL", "https://mail.example.org/mark.png?v=2&size=136")
    body = _send_setup(monkeypatch)
    sources = re.findall(r'<img[^>]+src="([^"]+)"', body["html"])
    assert sources == ["https://mail.example.org/mark.png?v=2&amp;size=136"]
    assert "attachments" not in body
    # Width, height and alt are set so a blocked image still holds its box.
    tag = re.search(r"<img[^>]+>", body["html"]).group(0)
    assert 'width="34"' in tag and 'height="34"' in tag and 'alt="ReferralFinderX"' in tag
    assert "border-radius" not in tag


@pytest.mark.parametrize("value", ["", "   "])
def test_an_unset_logo_url_is_empty(value):
    assert emailer._resolve_logo_url(value) == ""
    assert emailer._resolve_logo_url(None) == ""


@pytest.mark.parametrize("value", [
    "http://mail.example.org/mark.png",
    "javascript:alert(1)",
    'https://mail.example.org/m.png" onerror="x',
    "https://mail.example.org/a b.png",
    "https://mail.example.org/<svg>",
    "//mail.example.org/mark.png",
    "https://" + "a" * 2001,
])
def test_a_logo_url_that_is_not_one_https_address_is_refused(value):
    with pytest.raises(ValueError, match="MAIL_LOGO_URL"):
        emailer._resolve_logo_url(value)


def _mail_in_a_fresh_process(env: dict) -> dict:
    """The invite as a new process with `env` builds it: the name is read once, at import."""
    code = (
        "import json; from app import emailer; "
        "p = emailer._setup_parts('invite', 'dana@clinic.example.org', 'https://app.example.org/#setup=x', "
        "username='dana.r'); "
        "r = emailer._setup_parts('recovery', 'dana@clinic.example.org', 'https://app.example.org/#setup=x'); "
        "print(json.dumps({'invite': p, 'recovery': r, 'sender': emailer.MAIL_FROM}))"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    keep = {k: v for k, v in os.environ.items() if k not in ("APP_NAME", "MAIL_FROM", "MAIL_LOGO_URL")}
    done = subprocess.run([sys.executable, "-c", code], cwd=root, env={**keep, **env},
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_app_name_sets_the_name_in_every_subject_line_and_the_sender():
    out = _mail_in_a_fresh_process({"APP_NAME": "Example Referrals & Co"})
    invite, recovery = out["invite"], out["recovery"]
    assert invite["subject"] == "You're invited to Example Referrals & Co"
    assert recovery["subject"] == "Reset your Example Referrals & Co password"
    assert "ReferralFinderX" not in json.dumps(out)
    assert ">Example Referrals &amp; Co</td>" in invite["html"]
    assert "Your team set up an Example Referrals & Co account for you." in invite["text"]
    assert "<title>You&#x27;re invited to Example Referrals &amp; Co</title>" in invite["html"]
    assert parseaddr(out["sender"]) == ("Example Referrals & Co", "invites@example.org")


def test_the_default_name_and_sender():
    out = _mail_in_a_fresh_process({})
    assert out["invite"]["subject"] == "You're invited to ReferralFinderX"
    assert out["sender"] == "ReferralFinderX <invites@example.org>"
    assert "Your team set up a ReferralFinderX account for you." in out["invite"]["text"]


@pytest.mark.parametrize("value", ["Bad<b>", 'Say "hi"', "-dash first", "x" * 41, "under_score"])
def test_an_app_name_that_is_not_plain_text_is_refused(value):
    from app.app_name import AppNameError, resolve_app_name
    with pytest.raises(AppNameError, match="APP_NAME"):
        resolve_app_name(value)


def test_sans_serif_fonts_only(monkeypatch):
    """An Arial fallback stack, no web font carrying the meaning."""
    html = _send_setup(monkeypatch)["html"]
    assert "Arial, Helvetica, sans-serif" in html
    assert "Plus Jakarta Sans" not in html
    for serif in ("Georgia", "Times", "serif;"):
        assert serif not in html.replace("sans-serif", "")


def test_the_name_is_one_piece_of_live_text(monkeypatch):
    """The name is ReferralFinderX, not "ReferralFinder" plus a colored "X"."""
    for kind in ("invite", "recovery"):
        html = _send_setup(monkeypatch, kind=kind)["html"]
        assert ">ReferralFinderX</td>" in html
        assert "ReferralFinder<" not in html


def test_light_only_with_no_dark_repaint(monkeypatch):
    """Mail clients get the light theme: no scheme meta tags, no dark media
    query, no Outlook.com repaint hooks."""
    html = _send_setup(monkeypatch)["html"]
    for gone in ('name="color-scheme"', 'name="supported-color-schemes"', "color-scheme:",
                 "prefers-color-scheme", "data-ogsc", "data-ogsb", "#0c0f0c", "#171b17"):
        assert gone not in html, gone
    # The narrow-screen rules are still there.
    assert "@media only screen and (max-width:620px)" in html


def test_the_button_is_a_solid_green_cell_with_a_6px_radius(monkeypatch):
    html = _send_setup(monkeypatch)["html"]
    # Both the attribute and the style, so clients that drop one keep the other.
    assert 'bgcolor="#11763c" style="border-radius:6px;background-color:#11763c;"' in html
    assert "color:#f5fff7" in html  # accent-ink on the accent
    # The card and the quiet block use the control radius too.
    assert "border-radius:16px" not in html and "border-radius:10px" not in html
    assert html.count("border-radius:6px") >= 3
    # Desktop Outlook gets a VML twin (6 of its 50 px height is 12%).
    assert "<v:roundrect" in html and 'fillcolor="#11763c"' in html and 'arcsize="12%"' in html
    # The old "One-time link" pill is gone.
    assert "One-time link" not in html


def test_the_raw_link_is_a_small_fallback_whose_text_is_its_target(monkeypatch):
    html = _send_setup(monkeypatch)["html"]
    assert "Button not working? Copy this link into your browser:" in html
    escaped = "https://app.example.org/#setup=SECRET-TOKEN-123"
    fallback = re.search(r'<a class="rfx-muted" href="([^"]+)"[^>]*>([^<]+)</a>', html)
    assert fallback.group(1) == fallback.group(2) == escaped
    assert "font-size:12px" in fallback.group(0)


def test_a_hidden_preheader_leads_the_body(monkeypatch):
    html = _send_setup(monkeypatch, invited_by="Dana Reyes", org_name="Eastside Health")["html"]
    pre = re.search(r'<div style="display:none;[^"]*">([^&]+)', html)
    assert pre.group(1) == "Dana Reyes at Eastside Health added you. Set a password to get started."


# --- copy -------------------------------------------------------------------

def test_invite_names_the_sender_the_username_and_the_product(monkeypatch):
    body = _send_setup(monkeypatch, username="dana.r", invited_by="Sam Lee", org_name="Eastside Health")
    for part in (body["html"], body["text"]):
        assert "Sam Lee at Eastside Health set up a ReferralFinderX account for you." in part
        assert "dana.r" in part
        assert "referral directory" in part
        assert "Set your password" in part
        assert "The link works once and expires in 1 hour." in part
        assert "hello@example.org" in part
    assert body["subject"] == "You're invited to ReferralFinderX"


def test_invite_says_one_browser_and_install_as_app(monkeypatch):
    """A login stays signed in on one computer and one phone, and a second
    browser counts as a second
    computer, so the invite says to keep to one browser and install the site
    there. The browser's own install, never a store app."""
    body = _send_setup(monkeypatch, username="dana.r")
    for part in (body["html"], body["text"]):
        assert emailer._INSTALL_TIP in part
    assert emailer._INSTALL_TIP == (
        "Use one browser for ReferralFinderX. If it offers Install or Add to Dock in its menu (Add to Home "
        "Screen on a phone), install it there and open it from that icon. Your login stays signed in on one "
        "computer and one phone, and a second browser counts as a second computer.")
    for word in ("App Store", "Google Play", "download"):
        assert word not in emailer._INSTALL_TIP
    # After the link's expiry line, before the fallback link.
    text = body["text"]
    assert text.index(emailer._EXPIRY) < text.index(emailer._INSTALL_TIP) < text.index("Not expecting this?")
    html = body["html"]
    assert html.index(emailer._EXPIRY) < html.index(emailer._INSTALL_TIP) < html.index("Button not working?")


def test_recovery_mails_carry_no_install_tip(monkeypatch):
    for kwargs in ({"kind": "recovery"}, {"kind": "recovery", "self_service": True}):
        body = _send_setup(monkeypatch, **kwargs)
        assert emailer._INSTALL_TIP not in body["html"] and emailer._INSTALL_TIP not in body["text"]


def test_recovery_copy(monkeypatch):
    body = _send_setup(monkeypatch, kind="recovery", username="dana.r", invited_by="Sam Lee")
    assert body["subject"] == "Reset your ReferralFinderX password"
    for part in (body["html"], body["text"]):
        assert "Sam Lee sent you a link to choose a new password." in part
        assert "Choose a new password" in part
        assert "Your password stays the same until the link is used." in part


def test_without_names_the_copy_still_reads(monkeypatch):
    body = _send_setup(monkeypatch)
    assert "Your team set up a ReferralFinderX account for you." in body["text"]
    assert "Your username" not in body["html"]


def test_a_name_the_identifier_check_dislikes_is_left_out(monkeypatch):
    body = _send_setup(monkeypatch, invited_by="patient Alvarez", org_name="MRN 12345678")
    assert "Alvarez" not in body["html"] and "Alvarez" not in body["text"]
    assert "12345678" not in body["html"] and "12345678" not in body["text"]
    assert "Your team set up a ReferralFinderX account for you." in body["text"]


def test_names_and_username_are_escaped_and_one_line(monkeypatch):
    body = _send_setup(monkeypatch, username="<b>x</b>", invited_by='Sam\n"<i>"', org_name="A & B")
    assert "<b>x</b>" not in body["html"] and "&lt;b&gt;x&lt;/b&gt;" in body["html"]
    assert "<i>" not in body["html"]
    assert "A &amp; B" in body["html"]
    assert 'Sam "<i>" at A & B set up' in body["text"]


# --- deliverability basics ----------------------------------------------------

def test_no_spam_shapes(monkeypatch):
    for kind in ("invite", "recovery"):
        body = _send_setup(monkeypatch, kind=kind, username="dana.r")
        assert body["subject"] != body["subject"].upper()
        assert "!" not in body["subject"]
        links = re.findall(r'href="([^"]+)"', body["html"])
        hosts = {re.match(r"(?:https://|mailto:[^@]+@)([^/#?]+)", link).group(1) for link in links}
        assert hosts <= {"app.example.org", "example.org"}
        # A real text part, not an afterthought.
        assert len(body["text"]) > 300


def test_the_link_is_never_logged_on_failure(monkeypatch, caplog):
    _mail_fake.FakeCloudflare(status=500, body=_mail_fake.error(
        10002, "email.sending.error.internal_server")).install(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        assert emailer.send_setup_email(
            "dana@clinic.example.org", LINK, username="dana.r", invited_by="Sam Lee") is False
    assert "SECRET-TOKEN" not in caplog.text
    assert "Sam Lee" not in caplog.text
