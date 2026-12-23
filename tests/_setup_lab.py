"""Runs the real `./setup` on a terminal of its own, with a stand-in `docker` (tests/_fake_docker.py), and answers its
questions the way a person does: wait for the question, then type."""
from __future__ import annotations

import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINK = re.compile(r"https://\S+/sign-in/link#code=[A-Za-z0-9_-]+")
#: Seconds to wait for a question: a slow machine starts Python a few times between two of them.
PATIENCE = 60


class Lab:
    def __init__(self, folder: Path):
        self.setup = ROOT / "setup"  # a test of an update runs the one in a clone of its own
        self.site = folder / "site"
        self.docker = folder / "docker"
        self.docker.mkdir()
        commands = folder / "commands"
        commands.mkdir()
        fake = commands / "docker"
        fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "_fake_docker.py"}" "$@"\n')
        fake.chmod(0o755)
        self.env = {"PATH": f"{commands}:/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb",
                    "FAKE_DOCKER_DIR": str(self.docker), "RFX_SITE": str(self.site), "RFX_PROJECT": "rfx-test"}

    def run(self, *args: str, answers=(), stop_at: str = "") -> tuple[int, str]:
        """Run `./setup ARGS`; return its exit code and everything on the screen. `answers` are (part of the question,
        what the person types), in order; "" is Enter alone. With `stop_at`, Ctrl-C once that text comes after the last answer,
        and again every two seconds: dash misses a Ctrl-C that lands just as it begins to read an answer.
        ($RFX_TEST_SH names another shell than /bin/sh. The dash of macOS sits through Ctrl-C at a question; Linux's does not.)"""
        terminal, its_end = pty.openpty()
        proc = subprocess.Popen([os.environ.get("RFX_TEST_SH", "/bin/sh"), str(self.setup), *args],
                                stdin=its_end, stdout=its_end, stderr=its_end, env=self.env, start_new_session=True)
        os.close(its_end)
        raw, screen, read_to, todo = b"", "", 0, list(answers)
        deadline, press = time.monotonic() + PATIENCE, 0.0
        try:
            while True:
                if stop_at and not todo and stop_at in screen[read_to:] and time.monotonic() > press and proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGINT)
                    press = time.monotonic() + 2
                if todo and todo[0][0] in screen[read_to:] and screen.endswith("> "):
                    read_to = len(screen)
                    os.write(terminal, (todo.pop(0)[1] + "\n").encode())
                    deadline = time.monotonic() + PATIENCE
                assert time.monotonic() < deadline, f"still waiting for {todo[:1] or 'the end'}:\n{screen}"
                if select.select([terminal], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(terminal, 65536)
                    except OSError:  # Linux: the other end closed
                        chunk = b""
                    if not chunk:
                        break
                    raw += chunk
                    screen = raw.decode("utf-8", "replace").replace("\r", "")
                elif proc.poll() is not None:
                    break
            code = proc.wait(timeout=PATIENCE)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            os.close(terminal)
        assert not todo, f"never asked: {todo}\n{screen}"
        return code, screen

    def setting(self, name: str) -> str:
        found = re.findall(rf'^{name}="(.*)"$', (self.site / "settings.env").read_text(encoding="utf-8"), re.M)
        return found[-1] if found else ""

    def calls(self) -> list[str]:
        """What `docker` was asked since the last look."""
        path = self.docker / "calls"
        seen = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return seen

    def built(self) -> dict[str, str]:
        """The values the web app was last built with."""
        return json.loads((self.docker / "web.json").read_text(encoding="utf-8"))

    def web_from(self) -> str:
        """Where the web app was last built from."""
        return (self.docker / "web-from").read_text(encoding="utf-8")

    def tell(self, name: str, value: str) -> None:
        (self.docker / name).write_text(value, encoding="utf-8")

    @property
    def database(self) -> str:
        return f"sqlite:///{self.docker / 'rfx.db'}"
