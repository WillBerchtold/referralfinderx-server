"""The app's empty schema, built once per test process and copied.

``Base.metadata.create_all`` on a new SQLite file emits DDL for every table and index
(about 0.6-0.8 s). The copy of a file it already built is well under a millisecond and
leaves byte-for-byte the database create_all would have left. ``tests/conftest.py``'s
``db_session`` does this; this module gives the
same thing to the test files that build their own engine.

The template is ``create_all`` (the models' tables and the few unmapped ones in
``app/migrations/unmapped.py``) plus the migration runner's ``schema_migrations`` rows for
every revision, so the API's start-up check accepts it. ``tests/test_migrations.py`` proves
that ``create_all`` builds exactly the schema the frozen baseline builds, which is what makes
this copy a faithful stand-in for ``python -m app.admin db upgrade``.

``create_schema(engine)`` is a drop-in for ``Base.metadata.create_all(bind=engine)``:

* the engine is SQLite on a FILE that does not exist yet -> the template is copied there.
  No ``create_all`` after the copy: it could only add a table the copy lacks, and the
  template's key holds every table name in the metadata at the moment of the copy, so
  there is none (it was a ~15 ms no-op inspection of every table);
* anything else (Postgres, ``:memory:``, a file that already exists, a URL with query
  options) -> exactly ``Base.metadata.create_all(bind=engine)``, nothing else.

The template is keyed by the metadata's shape (every table, column, type, nullability,
key, default, constraint and index), so a model or index a later import registers on
``Base`` gets a fresh template rather than a stale copy. One template per key per
process; xdist workers each build their own.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from sqlalchemy import create_engine

from app import migrations
from app.db import Base
from app.migrations import unmapped

_templates: dict[tuple, Path] = {}


def schema_key(metadata=None) -> tuple:
    """Every table, column (name, type, nullability, key), index and constraint in the
    metadata: about 1 ms, so it can run on every call. (Compiling the full DDL as the key
    cost ~35 ms a call, most of what the copy saves.)"""
    md = Base.metadata if metadata is None else metadata
    return tuple(
        (
            t.name,
            tuple((c.name, type(c.type).__name__, c.nullable, c.primary_key, c.server_default is not None)
                  for c in t.columns),
            tuple(sorted((i.name or "", tuple(i.columns.keys()), bool(i.unique)) for i in t.indexes)),
            tuple(sorted((type(k).__name__, k.name or "") for k in t.constraints)),
        )
        for _, t in sorted(md.tables.items())
    )


def empty_schema_file(target: Path) -> None:
    """Write the app's empty schema to ``target`` (a path that will be a SQLite file)."""
    key = schema_key()
    template = _templates.get(key)
    if template is None or not template.is_file():
        template = Path(tempfile.mkdtemp(prefix="rfx-test-schema-")) / "schema.db"
        builder = create_engine(f"sqlite:///{template}")
        try:
            Base.metadata.create_all(bind=builder)
            unmapped.metadata.create_all(bind=builder)
            with builder.begin() as conn:
                for revision in migrations.REVISIONS:
                    migrations.record(conn, revision)
        finally:
            builder.dispose()
        _templates[key] = template
    shutil.copyfile(template, target)


def _fresh_sqlite_file(engine) -> Path | None:
    url = engine.url
    if url.get_backend_name() != "sqlite" or url.query:
        return None
    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return None
    path = Path(database)
    if path.exists():
        return None
    return path


def create_schema(engine) -> None:
    """``Base.metadata.create_all(bind=engine)``, from a copied template when the engine is
    a SQLite file that does not exist yet. See the module docstring."""
    path = _fresh_sqlite_file(engine)
    if path is not None and path.parent.is_dir():
        empty_schema_file(path)
        return
    Base.metadata.create_all(bind=engine)
