# Schema standard

How tables, keys and schema changes are built in this API. New tables follow it; the checks named below hold the
existing ones to it.

## 1. Where the schema lives

- `app/models.py` declares every table the application maps. `app/migrations/unmapped.py` declares the tables that
  exist in the schema on purpose without a model (`geocode_cache`).
- The schema is built and changed only by the revisions in `app/migrations` (`REVISIONS`), applied in order by
  `python -m app.admin db upgrade`. Each applied revision leaves a row in `schema_migrations`. There is no
  third-party migration library.
- Revision `0001_baseline` creates the whole schema on an empty database from frozen SQL, one file per supported
  database (`app/migrations/sql/0001_baseline.sqlite.sql`, `0001_baseline.postgresql.sql`). A later change to the
  models never alters what the baseline creates; a schema change is a new revision appended to `REVISIONS`. Never
  edit or reorder a revision that has shipped.
- The API refuses to start unless the database is exactly at the newest revision, and `db upgrade` refuses a
  database that records a revision this code does not know, or that holds application tables but no
  `schema_migrations` table.

## 2. PostgreSQL specifics

- Application tables live in the `public` schema.
- The baseline enables row-level security on every table, with no policies, and revokes every table and sequence
  privilege from the `anon` and `authenticated` roles when those roles exist. Any client that reaches the database
  with those roles reads and writes nothing. The tenancy boundary itself is enforced in the application
  (`TENANCY.md`).
- A new table created by a later revision needs the same two statements: `ENABLE ROW LEVEL SECURITY`, and no grant
  to `anon` or `authenticated`.

## 3. Naming

Every named index and constraint in the baseline uses one of four prefixes:

- **`ix_`**: an index. `ix_<table>_<column>` for one column, `ix_<table>_<col1>_<col2>` for several.
- **`uq_`**: a unique constraint or unique index, e.g. `uq_offices_org_id_id`, `uq_specialties_org_vocab_key`.
- **`ck_`**: a CHECK constraint, e.g. `ck_organizations_kind`, `ck_geocode_cache_status`.
- **`fk_`**: a foreign key, e.g. `fk_organizations_seeded_from_org_id`.

Table names are plural and lower_snake_case (`offices`, `change_requests`, `office_subspecialties`).

## 4. Tenant tables

- A tenant-scoped table carries `org_id`, `NOT NULL`, as a foreign key to `organizations.id`, unless it reaches
  its organization through an owning row (an account or an office); `TENANCY.md` lists both kinds.
- `org_id` comes first in a composite unique key, and first in a composite foreign key into another tenant table,
  so the database refuses a row that pairs one organization's row with another's. The target table needs a unique
  key that starts with `org_id` (for example `uq_offices_org_id_id` on `(org_id, id)`).
- Reference data that every organization reads alike (the geography, the insurance tree, town centers) has no
  `org_id` and is loaded only by the admin command. Anything a clinic can edit is tenant-scoped.

## 5. Columns

- Prefer `NOT NULL DEFAULT ''` for optional text, so "not recorded" has one representation rather than two. Use a
  nullable column when the difference between empty and unknown matters, and say so in the model.
- Put a CHECK constraint on any column with a fixed set of values (`kind IN (...)`), and on a pair of columns that
  must be set together (a point's `lat` and `lon`).

## 6. Checks that hold the schema to this standard

- `tests/test_migrations.py`: the baseline plus every later revision builds exactly what the models declare, on
  SQLite and on PostgreSQL; an upgrade runs twice cleanly; a failed upgrade leaves nothing behind.
- `tests/test_fk_indexes.py`: every foreign key, single-column or composite, leads an index in column order.
- `tests/test_link_tables_tenancy.py`: the link tables keep `org_id` in every key, and the database refuses a
  cross-organization link.
- `tests/test_tenant_isolation.py`: every route that touches a table is placed in one of the isolation harness's
  four route tables.

## 7. New-table checklist

- [ ] Declared in `app/models.py` (or `app/migrations/unmapped.py` for a table no route may map), and created by a
      new revision appended to `REVISIONS`, for SQLite and PostgreSQL.
- [ ] On PostgreSQL: row-level security enabled, no grant to `anon` or `authenticated` (§2).
- [ ] Tenant-scoped: `org_id NOT NULL` keyed to `organizations`, first in every composite unique and composite
      foreign key (§4). Or its owning row is named in `TENANCY.md`.
- [ ] Indexes and constraints named with `ix_`, `uq_`, `ck_` or `fk_` (§3).
- [ ] Every foreign key leads an index (`tests/test_fk_indexes.py`).
- [ ] Every new route that touches the table is placed in `tests/test_tenant_isolation.py`'s route tables.
- [ ] `tests/test_migrations.py` passes on SQLite and PostgreSQL.
