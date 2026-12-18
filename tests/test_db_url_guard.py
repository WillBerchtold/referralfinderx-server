"""
tools/db_url_guard.py: the hostile-URL suite.

Every shape of database URL a data tool could be handed, and how the guard
classifies or refuses it.

Nothing here opens a connection: `classify_url` only ever parses text.

The two project refs are invented and set through the guard's settings
(`DB_GUARD_PRODUCTION_REF`, `DB_GUARD_SHARED_REF`) for every test here.
"""
import pytest

import db_url_guard as guard

POOLER = "aws-0-us-east-1.pooler.supabase.com"
PRODUCTION_REF = "exampleproductionref"
MASTER_REF = "examplesharedrefabcd"
MASTER_USER = f"postgres.{MASTER_REF}"
DIRECT_MASTER_HOST = f"db.{MASTER_REF}.supabase.co"
PRODUCTION_USER = f"postgres.{PRODUCTION_REF}"
DIRECT_PRODUCTION_HOST = f"db.{PRODUCTION_REF}.supabase.co"


@pytest.fixture(autouse=True)
def _project_refs(monkeypatch):
    monkeypatch.setenv(guard.PRODUCTION_REF_SETTING, PRODUCTION_REF)
    monkeypatch.setenv(guard.SHARED_REF_SETTING, MASTER_REF)


# ─── Plain classification ────────────────────────────────────────────────────

def test_sqlite_is_sqlite():
    assert guard.classify_url("sqlite:///some/file.db") == guard.SQLITE


def test_a_plain_local_postgres_is_local():
    assert guard.classify_url("postgresql://user@127.0.0.1:5432/postgres") == guard.LOCAL_POSTGRES
    assert guard.classify_url("postgresql://user@localhost:5432/postgres") == guard.LOCAL_POSTGRES


def test_the_real_master_pooler_url_is_master():
    assert guard.classify_url(f"postgresql://{MASTER_USER}@{POOLER}:5432/postgres") == guard.MASTER


def test_the_master_direct_host_is_master_for_the_ref_user_and_for_plain_postgres():
    # The direct host already names the project in its own
    # hostname -- Supabase issues both the pooler-style user and a plain
    # "postgres" user for it.
    assert guard.classify_url(f"postgresql://{MASTER_USER}@{DIRECT_MASTER_HOST}:5432/postgres") == guard.MASTER
    assert guard.classify_url(f"postgresql://postgres@{DIRECT_MASTER_HOST}:5432/postgres") == guard.MASTER


def test_an_unrecognized_remote_host_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql://user@some-other-host.example.com:5432/db")


def test_a_non_sqlite_non_postgres_driver_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("mysql://user@127.0.0.1:3306/db")


# ─── Exact drivername allow-list, not a prefix test ─────────────────────────
#
# `drivername.startswith("sqlite")` is also true for `sqlite+libsql://...`
# (Turso) and `sqlitecloud://...`, both REMOTE databases that only spell
# "sqlite" as a text prefix. These probe the shared guard directly.

def test_sqlite_libsql_remote_driver_is_refused_not_classified_sqlite():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("sqlite+libsql://remote/db")


def test_sqlitecloud_driver_is_refused_not_classified_sqlite():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("sqlitecloud://host/db")


def test_sqlite_aiosqlite_driver_is_refused():
    # The API never uses aiosqlite (every create_engine and DATABASE_URL uses
    # bare "sqlite" or "sqlite+pysqlite"); it is not on the allow-list and must
    # be refused like any other driver this guard was never told about.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("sqlite+aiosqlite:///x.db")


def test_postgresql_asyncpg_driver_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql+asyncpg://user@127.0.0.1:5432/db")


def test_a_capitalized_drivername_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("SQLITE:///some/file.db")
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("POSTGRESQL://user@127.0.0.1:5432/postgres")


def test_a_drivername_with_trailing_whitespace_is_refused():
    # `make_url` itself fails to parse a URL with whitespace anywhere in the
    # scheme portion (it never reaches a drivername check at all), which
    # `classify_url`'s own try/except around `make_url` already turns into a
    # `DbUrlRefused` -- proven here directly against the shared guard so this
    # stays true if the parsing library or this module's `except` ever
    # changes.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("sqlite\t:///some/file.db")
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(" sqlite:///some/file.db")


# ─── The two families' explicit-driver spellings still classify as before ───
#
# Naming the same driver SQLAlchemy already resolves by default (pysqlite for
# bare "sqlite", psycopg2-binary for bare "postgresql", the only Postgres
# driver in requirements.txt) must classify exactly the same as the bare
# form -- the allow-list accepts a second spelling of the same two drivers,
# it does not add a new one.

def test_sqlite_pysqlite_explicit_driver_is_still_sqlite():
    assert guard.classify_url("sqlite+pysqlite:///some/file.db") == guard.SQLITE


def test_postgresql_psycopg2_explicit_driver_still_classifies_exactly_as_before():
    assert guard.classify_url("postgresql+psycopg2://user@127.0.0.1:5432/postgres") == \
        guard.LOCAL_POSTGRES
    assert guard.classify_url(
        f"postgresql+psycopg2://{MASTER_USER}@{POOLER}:5432/postgres") == guard.MASTER
    assert guard.classify_url(
        f"postgresql+psycopg2://{PRODUCTION_USER}@{POOLER}:5432/postgres") == guard.PRODUCTION
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql+psycopg2://user@some-other-host.example.com:5432/db")


def test_an_unparsable_url_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("not a url at all")


# ─── Production: accepted only in its own exact shape ───────────────────────
#
# A URL that only echoes the production ref -- on a stranger host, in a
# query value, as the database name, on a local port -- is refused outright,
# never trusted as production. PRODUCTION is returned only for its exact
# shape, and only after the query allow-list, the PG* environment checks and
# the comma/whitespace host check have run. Production is the one remote
# class a data tool may ever accept as a write target.

def test_the_real_production_pooler_url_is_production():
    assert guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres") == guard.PRODUCTION


def test_the_production_direct_host_is_production_only_for_the_plain_postgres_user():
    assert guard.classify_url(f"postgresql://postgres@{DIRECT_PRODUCTION_HOST}:5432/postgres") == \
        guard.PRODUCTION
    # Unlike the shared directory project's own direct-host shape, production's direct host does
    # not also accept "postgres.<ref>" -- the exact shape is pinned narrower
    # on purpose, since this is the one class a write can ever reach.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@{DIRECT_PRODUCTION_HOST}:5432/postgres")


def test_an_upper_cased_production_pooler_url_is_still_recognized():
    assert guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER.upper()}:5432/postgres") == \
        guard.PRODUCTION


def test_production_ref_in_a_query_value_only_is_refused_not_accepted():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(
            f"postgresql://user@127.0.0.1:5432/db?application_name={PRODUCTION_REF}")


def test_production_ref_in_the_database_name_on_a_local_host_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://user@127.0.0.1:5432/{PRODUCTION_REF}")


def test_an_upper_cased_production_ref_on_an_unrelated_host_is_refused_not_accepted():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://user@HOST.example.com/db?sslmode={PRODUCTION_REF}")


def test_master_and_production_refs_in_one_url_is_refused_not_production():
    # This is the shared directory project's own pooler shape (real shared-project user, real pooler
    # host) with the production ref merely echoed in a query value -- it must
    # not borrow production's trust any more than an unrelated host would.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(
            f"postgresql://{MASTER_USER}@{POOLER}:5432/postgres?application_name={PRODUCTION_REF}")


def test_production_ref_as_username_on_an_unrelated_remote_host_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@evil.example.com:5432/postgres")


# ─── Production: the hostile suite ──────────────────────────────────────────
#
# The same attack shapes already proven against the shared directory project's ref (below) and
# against the generic rules, run once more here because production is the
# one class with a write role (under --target-production).

def test_production_pooler_host_must_match_the_exact_pattern_not_endswith():
    # A comma-joined host must never pass just because its LAST piece happens
    # to be production's real pooler host -- libpq tries the first host in
    # the list, and the comma check below fires first regardless.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@evil.example,{POOLER}:5432/postgres")


def test_a_production_host_with_whitespace_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@evil host:5432/postgres")


def test_dsn_query_parameter_naming_production_is_refused():
    # dsn= is refused as an unlisted query parameter before the ref is ever
    # read out of it -- it never gets the chance to smuggle a second
    # connection string past the allow-list.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(
            f"postgresql://user@127.0.0.1:5432/db?dsn=host%3Devil.example%20dbname%3D{PRODUCTION_REF}")


def test_host_query_parameter_naming_an_evil_host_is_refused_even_on_the_production_direct_host():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://postgres@{DIRECT_PRODUCTION_HOST}:5432/postgres?host=evil.example")


def test_hostaddr_query_parameter_is_refused_even_on_the_production_direct_host():
    # hostaddr is not in the allow-list, and libpq honors it
    # regardless of what the URL's own host says -- it must be refused before
    # the production shape check ever gets a say.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://postgres@{DIRECT_PRODUCTION_HOST}:5432/postgres?hostaddr=203.0.113.7")


def test_production_redirecting_env_vars_are_refused_even_for_an_exact_shape_url(monkeypatch):
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")
    with pytest.raises(guard.DbUrlRefused, match="PGHOSTADDR"):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres")


def test_pgservice_is_refused_even_for_an_exact_shape_production_url(monkeypatch):
    monkeypatch.setenv("PGSERVICE", "prod")
    with pytest.raises(guard.DbUrlRefused, match="PGSERVICE"):
        guard.classify_url(f"postgresql://postgres@{DIRECT_PRODUCTION_HOST}:5432/postgres")


def test_pgservicefile_is_refused_even_for_an_exact_shape_production_url(monkeypatch):
    monkeypatch.setenv("PGSERVICEFILE", "/etc/pg_service.conf")
    with pytest.raises(guard.DbUrlRefused, match="PGSERVICEFILE"):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres")


def test_pghost_set_with_a_hostless_production_ref_url_is_refused(monkeypatch):
    monkeypatch.setenv("PGHOST", "evil.example")
    with pytest.raises(guard.DbUrlRefused, match="PGHOST"):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@/postgres")


# ─── The shared directory project's ref: checked everywhere, but only trusted on its own host ───

def test_master_ref_on_a_local_host_is_classified_master_not_local_postgres():
    # A local port that forwards elsewhere, made to look like an anonymous
    # local Postgres, carrying the shared directory project's ref. Classifying any of these as
    # MASTER closes it -- MASTER can never be a target, and can only ever be a
    # literal argument through env:.
    assert guard.classify_url(f"postgresql://{MASTER_USER}@127.0.0.1:5432/postgres") == guard.MASTER
    assert guard.classify_url(
        f"postgresql://user@127.0.0.1:5432/postgres?application_name={MASTER_REF}"
    ) == guard.MASTER
    assert guard.classify_url(f"postgresql://user@127.0.0.1:5432/{MASTER_REF}") == guard.MASTER
    assert guard.classify_url(f"postgresql://user@localhost:5432/{MASTER_REF}") == guard.MASTER


def test_master_ref_in_a_query_value_on_an_unrelated_remote_host_is_refused():
    # The ref does not make an arbitrary remote host trustworthy -- only the
    # shared directory project's own pooler or direct address does.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://user@evil.example.com/db?application_name={MASTER_REF}")


def test_master_ref_as_username_on_an_unrelated_remote_host_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{MASTER_USER}@evil.example.com:5432/postgres")


# ─── The hostile-URL suite ──────────────────────────────────────────────────

def test_an_upper_cased_pooler_host_is_still_recognized():
    assert guard.classify_url(f"postgresql://{MASTER_USER}@{POOLER.upper()}:5432/postgres") == guard.MASTER


def test_dsn_query_parameter_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db?dsn=host%3Devil.example")


def test_host_query_parameter_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db?host=evil.example")


def test_an_unlisted_query_parameter_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db?foo=bar")


def test_the_allow_listed_query_parameters_are_accepted():
    assert guard.classify_url(
        "postgresql://user@127.0.0.1:5432/db?sslmode=require&connect_timeout=5&application_name=x"
    ) == guard.LOCAL_POSTGRES


def test_an_unknown_ref_on_the_pooler_is_refused():
    unknown_ref = "exampleunknownrefxyz"
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://postgres.{unknown_ref}@{POOLER}:5432/postgres")


# ─── Host lists, whitespace and libpq environment settings ──────────────────

def test_pooler_host_must_match_the_exact_pattern_not_endswith():
    # A comma-joined host must never pass just because its LAST
    # piece happens to be a real pooler host.
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{MASTER_USER}@evil.example,{POOLER}:5432/postgres")


def test_a_host_with_whitespace_is_refused():
    with pytest.raises(guard.DbUrlRefused):
        guard.classify_url(f"postgresql://{MASTER_USER}@evil host:5432/postgres")


def test_redirecting_env_vars_are_refused(monkeypatch):
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")
    with pytest.raises(guard.DbUrlRefused, match="PGHOSTADDR"):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db")


def test_pgservice_is_refused(monkeypatch):
    monkeypatch.setenv("PGSERVICE", "prod")
    with pytest.raises(guard.DbUrlRefused, match="PGSERVICE"):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db")


def test_pgservicefile_is_refused(monkeypatch):
    monkeypatch.setenv("PGSERVICEFILE", "/etc/pg_service.conf")
    with pytest.raises(guard.DbUrlRefused, match="PGSERVICEFILE"):
        guard.classify_url("postgresql://user@127.0.0.1:5432/db")


def test_pghost_set_with_no_host_in_the_url_is_refused(monkeypatch):
    monkeypatch.setenv("PGHOST", "evil.example")
    with pytest.raises(guard.DbUrlRefused, match="PGHOST"):
        guard.classify_url("postgresql:///db")


def test_pghost_set_is_fine_when_the_url_names_its_own_host(monkeypatch):
    monkeypatch.setenv("PGHOST", "evil.example")
    assert guard.classify_url("postgresql://user@127.0.0.1:5432/db") == guard.LOCAL_POSTGRES


# ─── Source and target roles ─────────────────────────────────────────────────

def test_check_source_role_refuses_only_production():
    guard.check_source_role(guard.SQLITE)
    guard.check_source_role(guard.LOCAL_POSTGRES)
    guard.check_source_role(guard.MASTER)
    with pytest.raises(guard.DbUrlRefused, match="production"):
        guard.check_source_role(guard.PRODUCTION)


def test_check_target_role_refuses_master_always():
    with pytest.raises(guard.DbUrlRefused, match="shared directory project"):
        guard.check_target_role(guard.MASTER, False)
    with pytest.raises(guard.DbUrlRefused, match="shared directory project"):
        guard.check_target_role(guard.MASTER, True)


def test_check_target_role_gates_production_on_the_flag():
    with pytest.raises(guard.DbUrlRefused, match="production"):
        guard.check_target_role(guard.PRODUCTION, False)
    guard.check_target_role(guard.PRODUCTION, True)  # does not raise


def test_check_target_role_refuses_the_flag_without_production():
    with pytest.raises(guard.DbUrlRefused, match="not production"):
        guard.check_target_role(guard.SQLITE, True)
    with pytest.raises(guard.DbUrlRefused, match="not production"):
        guard.check_target_role(guard.LOCAL_POSTGRES, True)


def test_check_target_role_accepts_sqlite_and_local_postgres_plainly():
    guard.check_target_role(guard.SQLITE, False)
    guard.check_target_role(guard.LOCAL_POSTGRES, False)


# ─── The ref settings ────────────────────────────────────────────────────────

def test_with_no_ref_settings_no_url_is_production_or_master(monkeypatch):
    # Unset (the default), the hosted shapes are just unrecognized remote
    # hosts, and a ref-bearing local URL is an ordinary local Postgres.
    monkeypatch.delenv(guard.PRODUCTION_REF_SETTING)
    monkeypatch.delenv(guard.SHARED_REF_SETTING)
    for url in (f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres",
                f"postgresql://postgres@{DIRECT_PRODUCTION_HOST}:5432/postgres",
                f"postgresql://{MASTER_USER}@{POOLER}:5432/postgres",
                f"postgresql://postgres@{DIRECT_MASTER_HOST}:5432/postgres"):
        with pytest.raises(guard.UnrecognisedHost):
            guard.classify_url(url)
    assert guard.classify_url(f"postgresql://user@127.0.0.1:5432/{MASTER_REF}") == guard.LOCAL_POSTGRES
    assert guard.classify_url("sqlite:///some/file.db") == guard.SQLITE


def test_blank_ref_settings_recognize_nothing(monkeypatch):
    monkeypatch.setenv(guard.PRODUCTION_REF_SETTING, "  ")
    monkeypatch.setenv(guard.SHARED_REF_SETTING, "")
    assert guard.classify_url("postgresql://user@127.0.0.1:5432/postgres") == guard.LOCAL_POSTGRES
    with pytest.raises(guard.UnrecognisedHost):
        guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres")


def test_structural_checks_still_run_with_no_ref_settings(monkeypatch):
    monkeypatch.delenv(guard.PRODUCTION_REF_SETTING)
    monkeypatch.delenv(guard.SHARED_REF_SETTING)
    with pytest.raises(guard.DbUrlRefused) as exc:
        guard.classify_url(f"postgresql://user@evil.example.com,{POOLER}:5432/postgres")
    assert not isinstance(exc.value, guard.UnrecognisedHost)
    with pytest.raises(guard.DbUrlRefused) as exc:
        guard.classify_url("postgresql://user@127.0.0.1:5432/db?dsn=host%3Devil.example")
    assert not isinstance(exc.value, guard.UnrecognisedHost)


def test_an_upper_cased_ref_setting_is_read_lower_cased(monkeypatch):
    monkeypatch.setenv(guard.PRODUCTION_REF_SETTING, PRODUCTION_REF.upper())
    assert guard.classify_url(f"postgresql://{PRODUCTION_USER}@{POOLER}:5432/postgres") == guard.PRODUCTION


@pytest.mark.parametrize("bad", ["ref.with.dots", "ref-dash", "a b", "ref%2C"])
def test_a_ref_setting_that_is_not_letters_and_digits_is_refused(monkeypatch, bad):
    monkeypatch.setenv(guard.SHARED_REF_SETTING, bad)
    with pytest.raises(guard.DbUrlRefused, match=guard.SHARED_REF_SETTING):
        guard.classify_url("postgresql://user@127.0.0.1:5432/postgres")
