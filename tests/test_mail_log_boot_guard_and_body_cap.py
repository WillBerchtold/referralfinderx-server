"""Logging and boot guards, and the request body cap.

* A failed setup mail's log line names the kind and the reason, never the recipient's address.
* AUTH_DEV_MODE refuses to boot with a non-SQLite DATABASE_URL or MASTER_READ_URL, or without APP_ENV=development.
* Chunked bodies are capped (413 past 1 MB), and the body-cap docstring says so.

Fictional addresses and URLs only; nothing is mailed and no database outside the test's own is opened.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

import app.main as main_module
from app import auth, emailer

ROOT = Path(__file__).resolve().parent.parent
RECIPIENT = "new.person@clinic-a.example.org"


# --- the setup mail's log line ----------------------------------------------------------------------------------

def test_a_failed_setup_mail_logs_no_address(monkeypatch, caplog):
    monkeypatch.setattr(emailer, "email_configured", lambda: True)
    monkeypatch.setattr(emailer, "_send", lambda message: emailer._Sent(ok=False, why="refused", status=422,
                                                                         error="bad"))
    caplog.set_level(logging.DEBUG, logger="app.emailer")
    sent = emailer.send_setup_email(RECIPIENT, "https://app.example.test/#setup_token=t&type=recovery",
                                    kind="invite", username="newperson")
    assert sent is False
    lines = [r.getMessage() for r in caplog.records]
    assert any("not sent" in line for line in lines), lines
    assert not any(RECIPIENT in line or "clinic-a" in line for line in lines), lines


# --- the dev-mode boot guard ------------------------------------------------------------------------------------

@pytest.mark.parametrize("environ, refused", [
    ({"DATABASE_URL": "sqlite:///x.db"}, "APP_ENV unset"),
    ({"DATABASE_URL": "sqlite:///x.db", "APP_ENV": "development"}, None),
    ({"DATABASE_URL": "postgresql://u@db.example.com/rfx", "APP_ENV": "development"}, "DATABASE_URL"),
    ({"DATABASE_URL": "sqlite:///x.db", "MASTER_READ_URL": "postgresql://u@master.example.com/core",
      "APP_ENV": "development"}, "MASTER_READ_URL"),
    ({"DATABASE_URL": "sqlite:///x.db", "MASTER_READ_URL": "sqlite:///m.db", "APP_ENV": "development"}, None),
    ({"DATABASE_URL": "sqlite:///x.db", "APP_ENV": "production"}, "APP_ENV"),
    ({"DATABASE_URL": "sqlite:///x.db", "APP_ENV": "staging"}, "APP_ENV"),
    ({"DATABASE_URL": "sqlite:///x.db", "APP_ENV": " Development "}, None),
])
def test_the_dev_mode_boot_guard(environ, refused):
    reason = auth.dev_mode_boot_refusal(environ)
    if refused is None:
        assert reason is None
    else:
        assert reason is not None and refused in reason


@pytest.mark.parametrize("extra", [{"MASTER_READ_URL": "postgresql://u@master.example.com/core",
                                    "APP_ENV": "development"},
                                   {"APP_ENV": "production"}, {}])
def test_dev_mode_does_not_boot_off_a_development_setup(tmp_path, extra):
    """The real import, in a fresh process (this one already imported app.auth)."""
    env = {k: v for k, v in os.environ.items() if k not in ("MASTER_READ_URL", "APP_ENV")}
    env.update({"AUTH_DEV_MODE": "1", "DATABASE_URL": f"sqlite:///{tmp_path}/boot.db", **extra})
    done = subprocess.run([sys.executable, "-c", "import app.auth"], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode != 0
    assert "Refusing to start" in done.stderr


def test_dev_mode_still_boots_locally(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("MASTER_READ_URL", "APP_ENV")}
    env.update({"AUTH_DEV_MODE": "1", "DATABASE_URL": f"sqlite:///{tmp_path}/boot.db", "APP_ENV": "development"})
    done = subprocess.run([sys.executable, "-c", "import app.auth"], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr


# --- the body cap -----------------------------------------------------------------------------------------------

def test_the_body_cap_docstring_does_not_call_chunked_bodies_a_gap():
    doc = main_module.body_size_limit.__doc__ or ""
    assert "accepted gap" not in doc
    assert "reject_null_bytes" in doc


def test_a_chunked_body_over_the_cap_is_413(client):
    def chunks():
        piece = b"x" * 65536
        for _ in range((main_module._MAX_BODY_BYTES // len(piece)) + 2):
            yield piece

    resp = client.post("/sign-in-address", content=chunks(), headers={"content-type": "application/json"})
    assert resp.status_code == 413
