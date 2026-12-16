"""The no-live guard (tests/no_live.py): installed for the whole session, it refuses remote databases, any
non-loopback host looked up or connected to in this process, hosted-provider hosts handed to a child process, and
production .env files, and lets local work through."""
import os
import subprocess
import sys

import pytest

from . import no_live
from .no_live import LiveConnectionRefused


def test_the_guard_is_installed_for_the_session():
    assert no_live.installed()


@pytest.mark.parametrize("host", ["exampleproductionref.supabase.co", "aws-0-us-east-1.pooler.supabase.com",
                                  "project.supabase.co.", "api.cloudflare.com", b"api.cloudflare.com"])
def test_a_live_host_name_counts_as_live(host):
    assert no_live.live_host(host)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "example.test", "db.invalid",
                                  "supabase.co.example.test", "notsupabase.co", None, 0])
def test_other_names_do_not(host):
    assert not no_live.live_host(host)


@pytest.mark.parametrize("host", [None, "", "localhost", "127.0.0.1", "127.0.0.2", "::1", "[::1]", "0.0.0.0", "::",
                                  b"localhost", "localhost."])
def test_only_this_machine_is_a_network_host(host):
    assert no_live.network_host_ok(host)


@pytest.mark.parametrize("host", ["example.test", "api.example.com", "db.invalid", "10.1.2.3", "203.0.113.9",
                                  "2001:db8::1", b"api.example.com", "app.example.org."])
def test_every_other_network_host_is_refused(host):
    assert not no_live.network_host_ok(host)


def test_psql_to_a_remote_host_is_refused():
    for cmd in (["psql", "-h", "aws-0-us-east-1.pooler.supabase.com", "-c", "select 1"],
                ["psql", "postgresql://u:p@db.example.org:5432/postgres", "-c", "select 1"],
                ["pg_dump", "--host=10.1.2.3", "postgres"],
                "PGHOST=db.example.org psql -c 'select 1'"):
        with pytest.raises(LiveConnectionRefused):
            subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True)
    with pytest.raises(LiveConnectionRefused):
        subprocess.run(["psql", "-c", "select 1"], env={"PGHOST": "db.example.org"}, capture_output=True)
    with pytest.raises(LiveConnectionRefused):
        os.system("psql -h aws-0-us-east-1.pooler.supabase.com -c 'select 1'")


def test_a_child_handed_a_live_connection_setting_is_refused():
    env = {"PATH": os.environ.get("PATH", ""),
           "DATABASE_URL": "postgresql://postgres.x:pw@aws-0-us-east-1.pooler.supabase.com:6543/postgres"}
    with pytest.raises(LiveConnectionRefused):
        subprocess.run([sys.executable, "-c", "pass"], env=env, capture_output=True)


def test_the_driver_refuses_a_remote_host():
    psycopg2 = pytest.importorskip("psycopg2")
    for args, kwargs in ((("postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres",), {}),
                         (("host=db.example.org dbname=postgres",), {}),
                         ((), {"host": "db.example.org", "dbname": "postgres"})):
        with pytest.raises(LiveConnectionRefused):
            psycopg2.connect(*args, **kwargs)


def test_sqlalchemy_create_engine_on_a_remote_postgres_is_refused_at_connect():
    from sqlalchemy import create_engine
    engine = create_engine("postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres")
    try:
        with pytest.raises(LiveConnectionRefused):
            engine.connect()
    finally:
        engine.dispose()


def test_a_production_env_file_is_refused_and_a_temp_one_reads(tmp_path):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in (".env", ".env.production", ".env.viewer"):
        with pytest.raises(LiveConnectionRefused):
            open(os.path.join(here, name))
    mine = tmp_path / ".env"
    mine.write_text("DATABASE_URL=sqlite://\n")
    assert mine.read_text() == "DATABASE_URL=sqlite://\n"


def test_an_env_file_planted_in_a_checkout_under_the_temp_folder_is_refused(tmp_path, monkeypatch):
    """A checkout cloned under the temp folder: a real .env file in it is refused, while a test's own .env beside
    the checkout still reads."""
    checkout = tmp_path / "checkout"
    (checkout / "app").mkdir(parents=True)
    planted = (checkout / ".env", checkout / "app" / ".env.local")
    for path in planted:
        path.write_text("DATABASE_URL=sqlite://\n")  # written before the folder counts as the checkout
    monkeypatch.setattr(no_live, "REPO_ROOT", os.path.realpath(str(checkout)))
    for path in planted:
        with pytest.raises(LiveConnectionRefused):
            open(path)
    beside = tmp_path / ".env"
    beside.write_text("DATABASE_URL=sqlite://\n")
    assert beside.read_text() == "DATABASE_URL=sqlite://\n"


def test_localhost_passes():
    no_live.check_command(["psql", "-h", "localhost", "-c", "select 1"])
    no_live.check_command(["psql", "postgresql://postgres@127.0.0.1:5439/rfx_fuzz", "-c", "select 1"])
    no_live.check_connect_args(("postgresql://u@[::1]:5432/x",), {}, "test")
    no_live.check_connect_args((), {"host": "/tmp", "dbname": "x"}, "test")
    done = subprocess.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True,
                          env={"PATH": os.environ.get("PATH", ""), "DATABASE_URL": "postgresql://u@db.example.com/rfx"})
    assert done.stdout.strip() == "ok"          # a fake non-live host handed to a child keeps working


def test_scrub_keeps_local_settings_and_removes_production_ones():
    env = {"DATABASE_URL": "sqlite:////tmp/x.db", "RFX_TEST_PG_DSN": "postgresql://postgres@127.0.0.1:5439/t",
           "MASTER_READ_URL": "postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres",
           "SUPABASE_URL": "https://your-project-ref.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "k",
           "CLOUDFLARE_API_TOKEN": "t", "HTTPS_PROXY": "http://proxy.example.test:3128",
           "PGHOST": "db.example.org", "PGSERVICEFILE": "/x", "FRONTEND_URL": "https://your-project-ref.supabase.co",
           "MASTER_CLOSURE_SYNC": "0", "PG_BIN": "/opt/pg/bin"}
    gone = set(no_live.scrub_environ(env))
    assert gone == {"MASTER_READ_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "CLOUDFLARE_API_TOKEN",
                    "HTTPS_PROXY", "PGHOST", "PGSERVICEFILE", "FRONTEND_URL"}
    assert env["DATABASE_URL"] == "sqlite:////tmp/x.db" and env["MASTER_CLOSURE_SYNC"] == "0"
    assert env["RFX_TEST_PG_DSN"].startswith("postgresql://postgres@127.0.0.1") and env["PG_BIN"] == "/opt/pg/bin"
    assert not any(name.startswith("PG") and name != "PG_BIN" for name in env)


def test_the_session_environment_holds_no_production_setting():
    for name, value in os.environ.items():
        if no_live.CONNECTION_NAME.search(name):
            assert not no_live.LIVE_IN_TEXT.search(value), name
    assert os.environ["DATABASE_URL"].startswith("sqlite")


def test_in_process_lookup_of_a_remote_host_is_refused():
    import socket
    for host in ("api.example.com", "exampleproductionref.supabase.co", "auth.example.org.", "example.test",
                 "203.0.113.9"):
        with pytest.raises(LiveConnectionRefused):
            socket.getaddrinfo(host, 443)


def test_an_http_client_call_to_a_remote_host_is_refused():
    import httpx
    with pytest.raises(LiveConnectionRefused):
        httpx.get("https://api.example.com/health", timeout=1)


def test_replacing_getaddrinfo_does_not_lift_the_guard(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443))])
    s = socket.socket()
    try:
        with pytest.raises(LiveConnectionRefused):
            s.connect(("203.0.113.9", 443))
    finally:
        s.close()


def test_localhost_still_resolves():
    import socket
    assert socket.getaddrinfo("localhost", 80)
