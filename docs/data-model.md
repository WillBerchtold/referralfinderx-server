# Data model and tenant separation

One deployment serves many organizations (clinics). Each organization keeps its own directory, its own people and
its own logs, in the same tables as every other organization. This page is the map; `TENANCY.md`,
`SCHEMA-STANDARD.md` and `RETENTION.md` hold the rules in full.

## The main tables

The models are in `app/models.py`; the schema they describe is built by `python -m app.admin db upgrade` from the
revisions in `app/migrations/`.

| Area | Tables | What they hold |
|---|---|---|
| Organizations | `organizations` | One row per clinic: its name, its short name (`slug`, what the admin command's `--org` takes) and its switches (`map_view`, `specialty_links`). |
| The directory | `offices`, `towns`, `regions`, `specialties`, `subspecialties`, `insurance_plans`, `custom_columns` and their link tables | The offices a clinic refers to: name, address, phone and fax, specialties, insurance answers, ages seen, new-patient status, notes, map point, and the catalog lists those values come from. |
| Structure | `directory_groups`, `practices`, `facilities`, `providers` and their link tables | How offices group into practices and systems, and the clinicians at them. |
| Changes | `change_requests`, `office_closures`, `office_scheduled_closures` | Suggested edits, additions and closures, waiting for a reviewer or decided. |
| Undo | `snapshots` | An undo point taken before each catalog or bulk directory change, kept 7 days; a Master restores one. |
| People | `users`, `user_sessions`, `teams`, `team_members` | Accounts with their role, their sign-in sessions, and teams. |
| Personal | `personal_notes`, `saved_filters`, `notifications` | Private to one person. |
| Support | `support_tickets`, `ticket_messages`, `ticket_events`, `ticket_routes` | The clinic's own help tickets. |
| Logs | `usage_events`, `admin_actions` | What people did (the Logs a Master reads), and what the admin command did on the server. |

## Tenant separation

Every tenant row carries `org_id`, or reaches it through one row that does (a note through its author, a ticket
message through its ticket). Four rules hold the boundary, and tests prove each one:

1. **The organization comes from the account, never from the request.** It is read from the signed-in account's
   row after the token is verified. No route takes an organization id in a path, a query or a body.
2. **A read across the boundary answers 404, never 403,** so a caller cannot learn which ids exist elsewhere.
3. **A list never carries another organization's row.** Every list filters on `org_id` before it pages.
4. **No shared mutable state.** No table is written by one organization and read by another, and no cache holds
   one organization's rows across requests.

The database helps too: a key from one tenant table to another carries `org_id` first, so the database itself
refuses a row that pairs one organization's office with another's specialty.

The tests: `tests/test_tenant_isolation.py` walks every route the app serves and proves that another
organization's ids answer 404 and its rows never appear; a route nobody has classified fails the test.
`tests/test_link_tables_tenancy.py` proves the database refusals on SQLite and Postgres. `TENANCY.md` lists the
tables, the keys and the few reviewed exceptions.

The admin command is the one place that names an organization, with `--org`, and it runs only from a shell on the
server.

## Shared reference data

A few tables belong to no organization. They hold public reference data, loaded by the admin command, and nothing
a clinic typed:

- **The insurance tree** (`insurance_nodes`, `insurer_reference`): insurers and their lines, which an organization's
  own insurance plans point at. The repository ships an invented tree, `app/data/insurance/`, for the sample
  directory; load your own in the same format for real insurers.
- **The geography** (`geo_counties`, `geo_towns`, `geo_places`, `geo_reference`): towns, counties, their other
  names and ZIP codes, from public Census files (see below and `NOTICE`).
- **Town centers** (`town_centers`): where the map measures each town from (`docs/map.md`).

`python -m app.admin db load-reference` loads the insurance tree and the geography, each once, and skips a set
that is already there.

### Geography reference

The API ships one geography reference, `app/data/geo/geography-census-2020.1.json`, with a `.sha256` file beside it. For Connecticut, the District of Columbia, Delaware, Maine, Maryland, Massachusetts, New Hampshire, New Jersey, New York, Pennsylvania, Rhode Island and Vermont, it holds every town under its Census GEOID, along with its county, its other names (villages, post office names and neighborhoods) and its ZIPs. These rows come from public U.S. Census Bureau and USPS files. For Arizona, California, Colorado, Minnesota, Nebraska, New Mexico, North Carolina, Ohio, Oregon, Texas, Virginia and Wisconsin, it holds only the towns and counties the sample directory uses, taken from Census TIGER/Line place files. `python -m app.admin db load-reference` loads the file into `geo_counties`, `geo_towns` and `geo_places`. To cover more places, write your own file in the same format and name it `geography-<version>.json`, with the same `<version>` in its `"version"` field and the file's sha256 in a `.sha256` file beside it. Then point `PINNED_VERSION` and `PINNED_SHA256` in `app/geo_reference.py` at your file and run the command on an empty database. The loader refuses a file whose checksum, version or pin does not match. The loader reads three lists, so each needs these fields. Each `counties` row needs `id` (the five-digit county FIPS code), `state` and `name`. Each `towns` row needs `geoid` (a 10-digit county subdivision or 7-digit place GEOID), `state`, `name`, `display`, `label`, `kind` and `county_id`. Each `other_names` row needs `geoid` (its town), `state`, `key`, `name`, `card`, `kind` and `scope`. Other keys, such as `zips` and `sources`, are kept for readers and are not loaded.

## What is kept, and for how long

Everything an organization stores is kept while the organization's data is kept. Undo points (snapshots) expire
after 7 days, and a person's own notes and an account can be removed on request. `RETENTION.md` has the details,
and `docs/patient-information.md` covers the patient-information controls.

## Conventions

Table and column names, keys, indexes and the checks that hold them are in `SCHEMA-STANDARD.md`. A schema change
is a new revision in `app/migrations/`, never an edit to an old one (`docs/upgrade-and-backup.md`).
