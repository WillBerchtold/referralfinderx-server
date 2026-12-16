"""The test session's hard guard: no test reaches a host off this machine, a database off it, or a production .env file.

A leaked mock is the risk it covers: one stub missed, and a test could run psql against a live database.
tests/conftest.py installs it before anything else is imported, so before collection and before app.main
reads its settings. It sits under every mock, at the points a connection has to pass:

- in-process network: a Python audit hook (CPython's sys.addaudithook, which a test cannot unpatch) refuses
  socket.getaddrinfo / gethostbyname / connect / sendto naming any host that is not on this machine: only loopback
  names and addresses (localhost, 127.0.0.0/8, ::1), the unspecified address and unix sockets pass, by name or by
  literal IP address. No list of hosts is needed. httpx, requests, urllib, http.client and asyncio all resolve
  through socket.getaddrinfo, so a leaked mock fails loudly instead of calling a real service. Proxy settings are
  cleared for the session so a client resolves the host itself, where the guard sees it.
- child processes: the same hook sees subprocess.Popen, os.system, os.posix_spawn and os.exec*. It refuses a libpq
  tool (psql, pg_dump, ...) aimed at a host that is not local, by -h/--host, a postgres URL, a host= conninfo,
  PGHOST/PGHOSTADDR or a service name; any argument that is a URL on a known hosted provider (`LIVE_HOST`); and any child
  whose environment (given or inherited) carries a connection setting naming one (DATABASE_URL, SUPABASE_URL, ...).
  A child python is outside this process's hook: what it is handed is checked here; a child pytest loads this
  conftest itself.
- psycopg2 (libpq in C, below the socket layer): connect() is checked whenever the module is imported. SQLAlchemy's
  psycopg2 dialect calls psycopg2.connect, so every create_engine(postgresql://...) passes through it.
- .env files: opening a file named .env or .env.* (a deployment keeps its database URL and keys in one) is refused
  anywhere in the checkout, wherever the checkout sits, and anywhere outside the temp folder. A test writes its own
  under the temp folder, outside the checkout. Names ending in .example, .sample or .template are not env files.

Local stays open: localhost, 127.0.0.1, ::1, a unix socket directory or no host, and sqlite URLs. A placeholder host
(example.test, db.invalid) may still appear in a child's environment or arguments; looking it up in this process is
refused like any other remote host, and the driver refuses any host that is not local.

`scrub_environ()` removes the production settings, secrets, proxies and libpq settings (PG*) a test could inherit,
keeping local values: the SQLite DATABASE_URL the conftest pins, and a local
RFX_TEST_PG_DSN / RFX_TEST_PG_URL.

Not covered: a child python process's own network calls and file reads (it is a separate process; children are
handed the session's scrubbed environment).
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import ipaddress
import os
import re
import shlex
import sys
import tempfile
from urllib.parse import unquote, urlsplit


class LiveConnectionRefused(RuntimeError):
    """A test tried to reach a database or host that is not on this machine, or a production .env file."""


PREFIX = "tests/no_live.py refused it: tests never reach a host or a database off this machine. "

LOCAL_NAMES = frozenset({"", "localhost", "127.0.0.1", "::1", "[::1]"})
# Hosted providers by name, for the checks that read text rather than sockets (a child's arguments and environment,
# the settings scrub): the database and sign-in provider, and the services the API calls (mail via
# api.cloudflare.com, Turnstile). In-process sockets need no list (`network_host_ok`).
_LIVE = r"supabase\.co|supabase\.com|supabase\.in|cloudflare\.com"
LIVE_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:" + _LIVE + r")", re.I)
LIVE_IN_TEXT = re.compile(r"[a-z0-9.-]*\b(?:" + _LIVE + r")\b", re.I)
LIVE_URL = re.compile(r"[a-z][a-z0-9+.-]*://(?:[^/\s@]*@)?([a-z0-9.-]*\b(?:" + _LIVE + r"))\b", re.I)
PG_URL = re.compile(r"postgres(?:ql)?(?:\+[a-z0-9]+)?://[^\s'\"]+", re.I)
CONNINFO_HOST = re.compile(r"(?:^|\s)(host|hostaddr)\s*=\s*('(?:[^'\\]|\\.)*'|[^\s]+)", re.I)
CONNINFO_SERVICE = re.compile(r"(?:^|\s)service\s*=", re.I)
LIBPQ_TOOLS = frozenset({"psql", "pg_dump", "pg_dumpall", "pg_restore", "pg_isready", "createdb", "dropdb",
                         "createuser", "dropuser", "pgbench", "vacuumdb", "reindexdb", "clusterdb", "pg_basebackup",
                         "pg_receivewal", "pg_recvlogical"})

# Connection settings and secrets a test could inherit: removed from os.environ for the session, unless the value is
# local (a sqlite URL, a postgres URL on this machine). Secrets (keys, tokens) are removed whatever they hold.
CONNECTION_NAME = re.compile(r"(^SUPABASE_|^MASTER_\w*(URL|DSN)$|DATABASE_URL$|_DB_URL$|_DSN$|_PG_URL$|^POSTGRES_|"
                             r"^DIRECT_URL$)")
SECRET_NAME = re.compile(r"(^SUPABASE_.*(KEY|SECRET|TOKEN)|^CLOUDFLARE_|^CF_API|^TURNSTILE_SECRET|"
                         r"^POSTGRES_PASSWORD$)")
PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
# libpq's own files (password, services, system config) are removed with every other PG* setting, never pointed
# elsewhere: the API's db_url_guard refuses any URL while PGSERVICEFILE is set, which would hide the refusal a test
# is about. A service name (service=, PGSERVICE) is refused here on its own.
KEEP_PG = frozenset({"PG_BIN", "PGBIN"})   # the tools' folder, not a libpq setting

TEMP_ROOTS = tuple({os.path.realpath(tempfile.gettempdir()), os.path.realpath("/tmp"),
                    os.path.realpath("/private/var/folders")})
# The checkout itself: an env file in it is refused even when the checkout sits under a temp folder.
REPO_ROOT = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENV_FILE = re.compile(r"^\.env(\..+)?$")
ENV_FILE_OK = re.compile(r"\.(example|sample|template)$")


# ------------------------------------------------------------------ what counts as local / live

def local_host(host: str) -> bool:
    """True for loopback names and addresses, a unix socket directory, or no host at all."""
    h = (host or "").strip().strip("'\"")
    if h.lower() in LOCAL_NAMES or h.startswith("/") or h.startswith("@"):
        return True
    try:
        return ipaddress.ip_address(h.strip("[]").split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def network_host_ok(host) -> bool:
    """An in-process lookup or connection may name only this machine: no host, a loopback name or address, or the
    unspecified address (0.0.0.0, ::)."""
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    h = host.strip().rstrip(".")
    if local_host(h):
        return True
    try:
        return ipaddress.ip_address(h.strip("[]").split("%", 1)[0]).is_unspecified
    except ValueError:
        return False


def live_host(host) -> bool:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return isinstance(host, str) and bool(LIVE_HOST.fullmatch(host.strip().rstrip(".").strip("[]")))


def _refuse(what: str, target: str) -> None:
    raise LiveConnectionRefused(PREFIX + f"{what} aimed at {target!r}. Mock the call, use a local or .test host, or "
                                "use the local Postgres (RFX_TEST_PG_URL on localhost).")


def check_hosts(hosts: str, what: str) -> None:
    """libpq allows a comma-separated host list; every one must be local."""
    for h in str(hosts).split(","):
        if not local_host(h):
            _refuse(what, h.strip())


def check_url(url: str, what: str) -> None:
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    hosts = []
    for piece in netloc.split(","):                     # postgres URLs may list several host:port pairs
        piece = unquote(piece)
        if piece.startswith("["):
            hosts.append(piece[1:].split("]", 1)[0])
        else:
            hosts.append(piece.rsplit(":", 1)[0] if piece.count(":") == 1 else piece)
    for _key, value in re.findall(r"[?&](host|hostaddr)=([^&]*)", parts.query or "", re.I):
        hosts.append(unquote(value))
    if re.search(r"[?&]service=", parts.query or "", re.I):
        _refuse(what, "a libpq service name")
    for h in hosts:
        check_hosts(h, what)


def check_text(text: str, what: str) -> None:
    """A command-line string or conninfo: every postgres URL, host= and live host name in it."""
    if not text:
        return
    for url in PG_URL.findall(text):
        check_url(url, what)
    for _key, value in CONNINFO_HOST.findall(text):
        check_hosts(value.strip("'"), what)
    if CONNINFO_SERVICE.search(text):
        _refuse(what, "a libpq service name")
    m = LIVE_IN_TEXT.search(text)
    if m:
        _refuse(what, m.group(0))


def check_pg_env(env, what: str) -> None:
    """The libpq settings a child (or a driver given no host) would use."""
    env = os.environ if env is None else env
    for name in ("PGHOST", "PGHOSTADDR"):
        if env.get(name):
            check_hosts(env[name], f"{what} (env {name})")
    if env.get("PGSERVICE"):
        _refuse(f"{what} (env PGSERVICE)", "a libpq service name")


def check_child_env(env, what: str) -> None:
    """A child's environment (given, or inherited when None): libpq settings must be local, and no connection
    setting may name a live host. A fake non-live value (db.example, stub.invalid) passes."""
    env = os.environ if env is None else env
    check_pg_env(env, what)
    for name, value in _env_items(env):
        if CONNECTION_NAME.search(name) and LIVE_IN_TEXT.search(value):
            _refuse(f"{what} (env {name})", LIVE_IN_TEXT.search(value).group(0))


def _env_items(env):
    for k, v in env.items():
        k = os.fsdecode(k) if isinstance(k, bytes) else str(k)
        v = os.fsdecode(v) if isinstance(v, bytes) else str(v)
        yield k, v


# ------------------------------------------------------------------ child processes

def _raw(args) -> list[str]:
    if isinstance(args, (str, bytes, os.PathLike)):
        args = [args]
    return [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in args or ()]


def _split(line: str) -> list[str]:
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


# psql / pg_dump options whose value is SQL, a file or a variable, never a connection setting.
NOT_CONNECTION = frozenset({"-c", "--command", "-f", "--file", "-v", "--set", "--variable", "-o", "--output", "-L",
                            "--log-file", "-P", "--pset", "-t", "--table", "-n", "--schema", "-T",
                            "--exclude-table", "-N", "--exclude-schema", "-F", "--format", "-j", "--jobs"})
HOST_OPTIONS = frozenset({"-h", "--host"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


def check_libpq(tokens: list[str], what: str) -> None:
    """A libpq tool's own arguments: -h/--host, -d/--dbname and positional conninfo or URLs."""
    skip = False
    for i, t in enumerate(tokens):
        if skip:
            skip = False
            continue
        if t in NOT_CONNECTION:
            skip = True
            continue
        if any(t.startswith(o + "=") for o in NOT_CONNECTION if o.startswith("--")):
            continue
        if t in HOST_OPTIONS:
            if i + 1 < len(tokens):
                check_hosts(tokens[i + 1], what)
            skip = True
            continue
        if t.startswith("--host="):
            check_hosts(t.split("=", 1)[1], what)
        elif t.startswith("-h") and not t.startswith("--") and len(t) > 2:
            check_hosts(t[2:], what)
        elif t.startswith("--dbname="):
            check_text(t.split("=", 1)[1], what)
        else:
            check_text(t, what)


def check_command(args, env=None, shell_line: bool = False, _depth: int = 0) -> None:
    """Refuse a child process that would reach a database off this machine, or that names a live host in a URL."""
    raw = _raw(args)
    what = "a child process (%s)" % (os.path.basename(raw[0].split()[0]) if raw and raw[0].split() else "?")
    if _depth == 0:
        check_child_env(env, what)
    for t in raw:                                       # `env PGHOST=... psql` or `PGHOST=... psql` in a shell line
        if t.startswith(("PGHOST=", "PGHOSTADDR=")):
            check_hosts(t.split("=", 1)[1], what)
        elif t.startswith("PGSERVICE="):
            _refuse(what, "a libpq service name")
    for i, t in enumerate(raw):
        if os.path.basename(t) in LIBPQ_TOOLS:         # psql ... (directly, or after env / bash -c splitting)
            check_libpq(raw[i + 1:], what)
            return
    for i, t in enumerate(raw):
        m = LIVE_URL.match(t.strip())                   # an argument that is a live URL (not a URL inside a script)
        if m:
            _refuse(what, m.group(1))
        shell_arg = i > 0 and raw[i - 1] == "-c" and os.path.basename(raw[0]) in SHELLS
        if (shell_line or shell_arg) and " " in t.strip() and _depth < 3:     # look inside a shell line only
            check_command(_split(t), env, False, _depth + 1)


# ------------------------------------------------------------------ psycopg2 (and psycopg, if ever installed)

def check_connect_args(args, kwargs, what: str) -> None:
    """A driver's connect(conninfo-or-URL, host=..., ...): every host it names must be local."""
    texts = [a for a in args if isinstance(a, str)] + [kwargs[k] for k in ("dsn", "conninfo")
                                                      if isinstance(kwargs.get(k), str)]
    for t in texts:
        check_text(t, what)
    for key in ("host", "hostaddr"):
        if kwargs.get(key):
            check_hosts(str(kwargs[key]), what)
    if kwargs.get("service"):
        _refuse(what, "a libpq service name")
    if not (kwargs.get("host") or kwargs.get("hostaddr") or any("host" in t or "://" in t for t in texts)):
        check_pg_env(None, what)                        # no host given: libpq falls back to PGHOST


def wrap_driver(module) -> None:
    """Check every connect() of a psycopg2 / psycopg module (and psycopg's Connection classes)."""
    name = module.__name__
    fn = getattr(module, "connect", None)
    if callable(fn) and not getattr(fn, "_no_live", False):
        def connect(*args, _fn=fn, _what=f"{name}.connect", **kwargs):
            check_connect_args(args, kwargs, _what)
            return _fn(*args, **kwargs)
        connect._no_live = True
        connect.__wrapped__ = fn
        module.connect = connect
    for cls_name in ("Connection", "AsyncConnection"):
        cls = getattr(module, cls_name, None)
        inner = getattr(cls, "connect", None) if cls is not None else None
        if inner is not None and not getattr(inner, "_no_live", False):
            def cls_connect(cls_, *args, _inner=inner, _what=f"{name}.{cls_name}.connect", **kwargs):
                check_connect_args(args, kwargs, _what)
                return _inner(*args, **kwargs)
            cls_connect._no_live = True
            setattr(cls, "connect", classmethod(cls_connect))


DRIVERS = ("psycopg2", "psycopg")


class _Hook(importlib.abc.MetaPathFinder):
    """Wraps a driver whenever it is (re)imported, even after a sys.modules swap."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in DRIVERS:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        original = spec.loader.exec_module

        def exec_module(module, _original=original):
            _original(module)
            wrap_driver(module)
        spec.loader.exec_module = exec_module
        return spec


HOOK = _Hook()


def guard_drivers() -> None:
    for name in DRIVERS:
        if sys.modules.get(name) is not None:
            wrap_driver(sys.modules[name])
    if HOOK not in sys.meta_path:
        sys.meta_path.insert(0, HOOK)


# ------------------------------------------------------------------ .env files

def check_open(path) -> None:
    """Refuse opening a .env / .env.* file in the checkout, or anywhere outside the temp folder."""
    if isinstance(path, int) or path is None:
        return
    try:
        p = os.fsdecode(path)
    except TypeError:
        return
    base = os.path.basename(p)
    if not ENV_FILE.match(base) or ENV_FILE_OK.search(base):
        return
    real = os.path.realpath(p)
    in_checkout = real.startswith(REPO_ROOT + os.sep)
    if not in_checkout and any(real == root or real.startswith(root + os.sep) for root in TEMP_ROOTS):
        return
    _refuse("opening an env file", real)


# ------------------------------------------------------------------ environment

def scrub_environ(environ=None) -> list[str]:
    """Remove production connection settings, secrets and proxies from `environ` (default os.environ); the names
    removed. A connection setting with a local value (sqlite, postgres on this machine) is kept."""
    environ = os.environ if environ is None else environ
    gone = []
    for name in list(environ):
        value = environ[name]
        drop = bool(SECRET_NAME.search(name) or name in PROXY_NAMES
                    or (name.startswith("PG") and name not in KEEP_PG))
        if not drop and (CONNECTION_NAME.search(name) or PG_URL.search(value) or LIVE_IN_TEXT.search(value)):
            if value.startswith("sqlite") or not value.strip():
                pass
            elif CONNECTION_NAME.search(name) and not PG_URL.search(value):
                drop = True                             # an HTTP endpoint or an opaque connection setting
            else:
                try:                                    # a URL-valued setting: kept only when it is local
                    check_text(value, "env " + name)
                except LiveConnectionRefused:
                    drop = True
        if drop:
            del environ[name]
            gone.append(name)
    return gone


# ------------------------------------------------------------------ the audit hook

_SOCKET_EVENTS = {"socket.getaddrinfo": 0, "socket.gethostbyname": 0, "socket.gethostbyname_ex": 0}
_ADDRESS_EVENTS = {"socket.connect": 1, "socket.connect_ex": 1, "socket.sendto": 1}
_STATE = {"installed": False}


def _audit(event: str, args) -> None:
    if event == "open":
        check_open(args[0])
    elif event in _SOCKET_EVENTS:
        if not network_host_ok(args[0]):
            _refuse("a network connection", args[0])
    elif event in _ADDRESS_EVENTS:
        address = args[_ADDRESS_EVENTS[event]]           # a unix socket's address is a path, not a tuple
        if isinstance(address, tuple) and address and not network_host_ok(address[0]):
            _refuse("a network connection", address[0])
    elif event == "subprocess.Popen":                   # (executable, args, cwd, env); shell lines are [sh, -c, line]
        check_command(args[1], args[3])
    elif event == "os.system":
        check_command(args[0], None, shell_line=True)
    elif event in ("os.posix_spawn", "os.exec"):        # (path, argv, env)
        check_command(args[1], args[2])
    elif event == "os.spawn":                           # (mode, path, args, env)
        check_command(args[2], args[3])


# ------------------------------------------------------------------ install

def install() -> None:
    """Install every guard (idempotent). The audit hook stays for the life of the process."""
    if not _STATE["installed"]:
        sys.addaudithook(_audit)
        _STATE["installed"] = True
    guard_drivers()


def installed() -> bool:
    return _STATE["installed"] and HOOK in sys.meta_path
