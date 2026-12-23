"""A stand-in for `docker` that lets the real `./setup` run in a test, with no Docker and no network.

It answers the calls the setup makes. The admin command (`python -m app.admin`) and the small Python jobs of deploy/
are the real ones, run here by this Python on a SQLite file, with the settings deploy/compose.yml would give them.
A build only notes the web app's build values. Every call is noted in $FAKE_DOCKER_DIR/calls. What a test wants
answered otherwise is in files beside it: containers (the state and health of each of ours, such as "exited "), dns
(lines of "name address ..."), own-addresses, compose-version, sign-in-rc, volume-list and ps-list (what is on the
server already), fail-build, fail-up (what Compose says as the start of all the parts fails), log-api and the like (a
container's own log), fail-admin (the words of the admin command that fails, such as "db upgrade"), ctrl-c-at (the
noted call during which the person presses Ctrl-C), map-build (the map's newest build: without it none can be reached),
map-stops (its download breaks off).
"""
from __future__ import annotations

import json
import os
import re
import runpy
import signal
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

HERE = Path(os.environ["FAKE_DOCKER_DIR"])
ROOT = Path(__file__).resolve().parent.parent


def told(name: str, default: str) -> str:
    path = HERE / name
    return path.read_text(encoding="utf-8").strip() if path.exists() else default


def note(*words: str) -> None:
    with (HERE / "calls").open("a", encoding="utf-8") as f:
        f.write(" ".join(words) + "\n")
    if " ".join(words) == told("ctrl-c-at", ""):
        os.killpg(0, signal.SIGINT)  # the terminal sends it to the setup and to this command alike
        signal.pause()


def settings(env_file: str) -> dict[str, str]:
    """Every NAME: value line of deploy/compose.yml, filled in from the setup's settings and the environment."""
    values = {k: v for k, v in os.environ.items() if k.startswith("RFX_")}
    values.update(re.findall(r'^(\w+)="(.*)"$', Path(env_file).read_text(encoding="utf-8"), re.M))
    inner = re.compile(r"\$\{(\w+)(?::-([^${}]*))?\}")

    def fill(text: str) -> str:
        while inner.search(text):
            text = inner.sub(lambda m: values.get(m[1]) or m[2] or "", text)
        return text

    compose_file = (ROOT / "deploy" / "compose.yml").read_text(encoding="utf-8")
    lines = re.findall(r"^ +([A-Z][A-Z0-9_]+): (.+)$", compose_file, re.M)
    return {name: fill(value.strip('"')) for name, value in lines}


def admin(args: list[str], env_file: str) -> int:
    """`[python -c <run it on a terminal>] python -m app.admin ...`, for real."""
    words = args[args.index("app.admin") + 1:]
    note("admin", *words)
    if words == told("fail-admin", "").split():
        return 1
    if words[:2] == ["db", "load-reference"]:
        return 0  # slow, and no part of what these tests look at
    env = {k: v for k, v in settings(env_file).items() if not k.startswith("VITE_")}
    env.update(PATH=os.environ["PATH"], DATABASE_URL=f"sqlite:///{HERE / 'rfx.db'}", PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable if a == "python" else a for a in args], cwd=ROOT, env=env).returncode


def compose(args: list[str]) -> int:
    if args[0] == "version":
        print(told("compose-version", "2.24.0"))
        return 0
    env_file = ""
    while args and args[0].startswith("-"):
        if args[0] == "--env-file":
            env_file = args[1]
        args = args[2:]
    command, rest = args[0], args[1:]
    if command == "run" and "sh" in rest:
        note("admin", "on another database", *rest[rest.index("sh") + 3:])
        return 0
    if command == "run":
        return admin(rest[rest.index("api") + 1:], env_file)
    note(command, *(a for a in rest if "\n" not in a))
    if command == "build":
        web = {k: v for k, v in settings(env_file).items() if k.startswith("VITE_")}
        (HERE / "web.json").write_text(json.dumps(web), encoding="utf-8")
        (HERE / "web-from").write_text(os.environ["RFX_APP_SOURCE"], encoding="utf-8")
        return 1 if (HERE / "fail-build").exists() else 0
    if command == "exec":
        print(database_answer(" ".join(rest)))
    if command == "up" and "db" not in rest and (HERE / "fail-up").exists():
        print(told("fail-up", ""))
        return 1
    if command == "logs":
        print("\n".join(told(f"log-{rest[-1]}", "").splitlines()[-int(rest[rest.index("--tail") + 1]):]))
    if command == "ps":
        print(told(f"containers-{rest[-1]}", told("containers", "")))
    return 0


def database_answer(call: str) -> str:
    """What the database's container prints: enough for a backup and a restore of the same SQLite file."""
    if "pg_dump" in call:
        return "a backup"
    if "pg_restore --list" in call:
        return "1; TABLE public schema_migrations rfx\n2; TABLE public organizations rfx"
    if "df -Pk" in call:
        return "Filesystem 1024-blocks Used Available\n/dev/disk 99999999 1 99999998"
    if "count(*) FROM organizations" in call:
        return "1"
    if "SELECT slug, name FROM organizations" in call:
        with closing(sqlite3.connect(HERE / "rfx.db")) as db:
            return "\n".join(map(" ".join, db.execute("SELECT slug, name FROM organizations WHERE kind = 'tenant'")))
    return ""


def check_address(word: str, env: dict[str, str], on_host: bool) -> int:
    """deploy/check_address.py for real, with this file's answers in place of DNS and of the server's own network."""
    if word == "own":
        print(told("own-addresses", "192.0.2.10") if on_host else "172.17.0.2")
        return 0
    names = dict(line.split(" ", 1) for line in told("dns", "referrals.example.org 192.0.2.10").splitlines())

    def resolve(name, port, **_):
        if name not in names:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [(None, None, None, "", (address, port)) for address in names[name].split()]

    os.environ.update(env)
    socket.getaddrinfo = resolve
    return runpy.run_path(str(ROOT / "deploy" / "check_address.py"))["main"]([word])


def python_job(args: list[str]) -> int:
    """`docker run ... <the pinned Python image> python ...`: the jobs of deploy/."""
    given = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    env = dict(g.split("=", 1) for g in given)
    words = args[next(i for i, a in enumerate(args) if a.startswith("python:")) + 1:]
    script = next((w for w in words if w.startswith("/deploy/")), "")
    if script.endswith("check_sign_in.py"):
        note("check-sign-in", *sorted(given))
        rc = int(told("sign-in-rc", "0"))
        print("not ok: no such tenant" if rc else "ok: the identity system answered")
        return rc
    if script.endswith("map_plan.py"):
        if words[-1] == "latest":
            print(told("map-build", "no answer"))
        return 0 if (HERE / "map-build").exists() else 1
    if script.endswith("check_address.py"):
        return check_address(words[-1], env, on_host="--network host" in " ".join(args))
    local = [w.replace("/deploy/", f"{ROOT}/deploy/") for w in words[1:]]
    return subprocess.run([sys.executable, *local], env={**os.environ, **env}).returncode


def map_job(args: list[str]) -> int:
    """`docker run ... <the pinned map tool> extract or merge ...`: the size, or a file of the asked name."""
    folder = Path(args[args.index("-v") + 1].removesuffix(":/map"))
    words = args[next(i for i, a in enumerate(args) if "go-pmtiles" in a) + 1:]
    if "--dry-run" in words:
        print("archive size of 21 MB")
        return 0
    note("map", words[0])
    if words[0] == "extract" and (HERE / "map-stops").exists():
        return 1
    (folder / words[2 if words[0] == "extract" else -1]).write_text("a map", encoding="utf-8")
    return 0


def main(args: list[str]) -> int:
    if args[0] == "compose":
        return compose(args[1:])
    if args[0] == "run":
        return (map_job if any("go-pmtiles" in a for a in args) else python_job)(args[1:])
    if args[0] == "info" and "--format" in args:
        print(HERE)
    if args[0] in ("volume", "ps"):
        print(told(f"{args[0]}-list", ""))
    if args[0] == "network" and args[1] == "inspect":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
