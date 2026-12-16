"""The thirteen Supabase Auth templates (auth-email-templates/).

They follow the product's email design, like app/emailer.py: live-text name in one
piece, one table-cell button, the 6 px radius, an Arial fallback stack, light
only, the product's accent, and the product's public address (never a personal
mailbox). A fact's value sits right after its label (no invisible dotted
leader), the card shrinks to a narrow screen, and the security notices' stamp
cell has 24 px under it. They are generated, so a hand edit must show up as
drift from gen.py.
"""
import os
import re
import shutil
import subprocess
import sys

import pytest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "auth-email-templates")
SLUGS = sorted(f[:-5] for f in os.listdir(HERE) if f.endswith(".html"))


def _html(slug: str) -> str:
    with open(os.path.join(HERE, f"{slug}.html"), encoding="utf-8") as fh:
        return fh.read()


def test_there_are_thirteen_templates():
    assert len(SLUGS) == 13


@pytest.mark.parametrize("slug", SLUGS)
def test_each_template_follows_the_email_row(slug):
    html = _html(slug)
    # Name: live text, one piece.
    assert ">ReferralFinderX</td>" in html
    assert "Referral Finder" not in html and "ReferralFinder<" not in html
    # Fonts: an Arial fallback stack, no serif.
    assert "Arial, Helvetica, sans-serif" in html
    assert "Georgia" not in html and "Times New Roman" not in html and "serif;" not in html.replace("sans-serif", "")
    # Light only.
    for gone in ("color-scheme", "prefers-color-scheme", "data-ogsc", "data-ogsb"):
        assert gone not in html, gone
    # The standard's accent, and no earlier green.
    assert "#11763c" in html
    assert "#2e5f4e" not in html.lower()
    # No background image, gradient or CSS variable.
    for gone in ("background-image", "gradient", "var(--"):
        assert gone not in html, gone
    # Radius: the control radius only.
    radii = set(re.findall(r"border-radius:([^;\"]+)", html))
    assert radii <= {"6px", "4px", "50%"}, radii


@pytest.mark.parametrize("slug", SLUGS)
def test_no_personal_mailbox(slug):
    html = _html(slug)
    assert "gmail.com" not in html
    for address in re.findall(r"mailto:([^\"]+)", html):
        # The security notices' "didn't make this change" line goes to security@.
        assert address in ("hello@example.org", "security@example.org")


@pytest.mark.parametrize("slug", SLUGS)
def test_no_forced_capitals(slug):
    """No forced capitals: stamps and fact labels are written in sentence case."""
    html = _html(slug)
    assert "text-transform" not in html
    assert "uppercase" not in html.lower()
    assert "ONE-TIME LINK" not in html and "SENT TO" not in html


@pytest.mark.parametrize("slug", SLUGS)
def test_a_fact_value_follows_its_label_with_no_dotted_leader(slug):
    """No leader cell between the label and the value: it was invisible in mail clients."""
    html = _html(slug)
    assert "dotted" not in html
    facts = re.findall(r'<table[^>]*margin-bottom:8px;"><tr>(.*?)</tr></table>', html, flags=re.S)
    assert facts, "every template has at least one fact row"
    for row in facts:
        assert row.count("<td") == 2, row  # the label cell and the value cell, nothing between
    gen = open(os.path.join(HERE, "gen.py"), encoding="utf-8").read()
    assert "1px dotted" not in gen


@pytest.mark.parametrize("slug", SLUGS)
def test_the_value_cell_wraps_so_a_long_address_cannot_push_the_card_sideways(slug):
    html = _html(slug)
    for value_cell in re.findall(r'<td valign="top" style="[^"]*font-size:14px;[^"]*">', html):
        assert "word-break:break-all" in value_cell and "nowrap" not in value_cell, value_cell


@pytest.mark.parametrize("slug", SLUGS)
def test_the_card_shrinks_to_a_narrow_screen_and_stops_at_600(slug):
    """The 600 px table is width 100%, max-width 600: 390 px has no sideways scroll.
    Outlook for Windows ignores max-width, so only it gets a fixed 600 px frame."""
    html = _html(slug)
    card = re.search(r'<table role="presentation" width="100%"[^>]*style="width:100%;max-width:600px;[^"]*">', html)
    assert card is not None
    assert not re.search(r'<table[^>]*\swidth="600"', re.sub(r"<!--.*?-->", "", html, flags=re.S))
    assert not re.search(r"(?<!max-)width:600px", html)
    assert "<!--[if mso]><table" in html and "<![endif]-->" in html


@pytest.mark.parametrize("slug", [s for s in SLUGS if s not in {
    "confirm-sign-up", "invite-user", "magic-link-otp", "change-email-address", "reset-password", "reauthentication"}])
def test_the_security_notices_stamp_cell_has_24px_under_it(slug):
    html = _html(slug)
    cell = re.search(r'<tr><td style="padding:0 40px (\d+)px 40px;">\s*<div style="margin-top:12px;">', html)
    assert cell is not None and cell.group(1) == "24"


def test_the_generator_does_not_force_capitals():
    with open(os.path.join(HERE, "gen.py"), encoding="utf-8") as fh:
        source = fh.read()
    assert "text-transform" not in source


def test_the_generator_says_python3():
    with open(os.path.join(HERE, "gen.py"), encoding="utf-8") as fh:
        source = fh.read()
    assert "py -3" not in source
    assert "python3 gen.py" in source


def test_the_files_are_exactly_what_gen_py_writes(tmp_path):
    """No hand edits: regenerate beside a copy and compare byte for byte."""
    for name in ("gen.py", "manifest.json"):
        shutil.copy(os.path.join(HERE, name), tmp_path / name)
    done = subprocess.run([sys.executable, str(tmp_path / "gen.py")], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    for slug in SLUGS:
        assert (tmp_path / f"{slug}.html").read_text(encoding="utf-8") == _html(slug), slug
    assert (tmp_path / "manifest.json").read_text(encoding="utf-8") == open(
        os.path.join(HERE, "manifest.json"), encoding="utf-8").read()


def test_validate_py_passes():
    done = subprocess.run([sys.executable, os.path.join(HERE, "validate.py")],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ALL OK" in done.stdout
