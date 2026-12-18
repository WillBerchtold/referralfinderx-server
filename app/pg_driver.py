"""Keep a bare `postgresql://` URL on psycopg2.

SQLAlchemy 2.1 changed the default driver for a URL that names no driver
(`postgresql://...`) from psycopg2 to psycopg 3. This service installs only
psycopg2-binary, and production's DATABASE_URL, the scripts and the tests all
spell the bare form, so without this every Postgres engine would fail with
`No module named 'psycopg'`. Registering the psycopg2 dialect under the bare
name (SQLAlchemy's own dialect registry, `sqlalchemy.dialects.registry`) keeps
the driver the code base was written and tested against. An explicit
`postgresql+psycopg2://` URL is unaffected, and so is `postgresql+psycopg://`
if a later change ever installs psycopg 3 and asks for it by name.

Imported from `app/__init__.py`, so anything that imports the `app` package
gets it before its first engine, and from `tools/db_url_guard.py`, which every
stand-alone script that opens a database already imports.
"""
from sqlalchemy.dialects import registry

registry.register("postgresql", "sqlalchemy.dialects.postgresql.psycopg2", "PGDialect_psycopg2")
