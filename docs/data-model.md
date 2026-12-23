# Data model and tenant separation

One deployment can hold several organizations, such as the units of one health system. Each organization keeps its own directory, its own people and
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

- **The insurance list** (`insurance_nodes`, `insurer_reference`): insurers and their lines, which an organization's
  own insurance plans point at. The repository ships two lists in `app/data/insurance/`: U.S. insurers from public
  CMS and Medicaid.gov files for a real clinic (the default), and an invented list for the sample directory
  (`db load-reference --insurance sample`). A database holds one of them; see `docs/standard-names.md`.
- **The geography** (`geo_counties`, `geo_towns`, `geo_places`, `geo_reference`): towns, counties and their other
  names, from public Census and USPS files (see below and `NOTICE`).
- **Town centers** (`town_centers`): where the map measures each town from (`docs/map.md`).

`python -m app.admin db load-reference` loads the insurance tree and the geography, each once, and skips a set
that is already there.

### Geography reference

`app/data/geo/geography-census-2025.2.json.gz` (with a `.sha256` file beside it) holds every town of the 50 states
and the District of Columbia under its Census GEOID: its county, its center, its other names (villages, post office
names, neighborhoods) and the ZIPs whose land it holds. Outside New England, New York, New Jersey, Pennsylvania and
DC, a town is a Census place, incorporated or Census-designated; in eleven Midwest states a township people write as
their town is one too (shown as "Canton Township" or "Town of Vienna"). A town is shown by the name people use
("Nashville", "Louisville", "Honolulu", "Boise", "Ventura"), with its official Census name ("Nashville-Davidson",
"Urban Honolulu") and GEOID kept underneath. Puerto Rico is not included yet. Every row
comes from public U.S. Census Bureau and USPS files; `tools/build_geography.py` remakes the file from them and the
file's `sources` list names each one with its checksum.

`python -m app.admin db load-reference` loads it into `geo_counties`, `geo_towns` and `geo_places` on a new
database. A database that holds an older version moves with `python -m app.admin db upgrade-reference --apply`
(a dry run without `--apply`): new rows are added and changed ones updated in one transaction; a clinic's offices
and towns are not touched, except that a town stored under a Census town's name without its GEOID gets it, when only
one town of the state carries that name. Any other town without a GEOID stays as it is and can still be searched. The
same command moves an older insurance tree.

**How a typed town becomes the standard one.** When someone types a town, `app/geo_names.py` compares it with the
towns and other names of the state, ignoring case, accents, punctuation, "St."/"Saint" and similar shorthands,
"City of", a type word ("city", "township") and a trailing ", ST". One town found: that is the town, filed under
its GEOID. Two or more (Springfield, NJ; Washington Township, NJ): the office's ZIP or county decides; when they do
not and exactly one of the towns is a city ("Rochester", NY: the city and two towns of Rochester), the city is the
town; otherwise the name is reported as not settled and nothing is picked. A post office name decides only when no
town carries the name; without a ZIP, one the Postal Service gives a post office in a single town is that town
("New York" is the post office of Manhattan, so "New York", NY is filed under Manhattan; New York City itself is
five towns, its boroughs). "DC" and "Washington" in DC are Washington. Nothing found: the town is kept exactly as typed,
as the clinic's own text, and it still shows in the directory and its filters. `GET /vocabulary/standard?kind=town`
gives the same answer to the screens, with close spellings offered as suggestions (`docs/standard-names.md`).

To ship your own geography, write a file in the same format, name it `geography-<version>.json.gz` with that
version inside it, put its sha256 in the `.sha256` file, and point `PINNED_VERSION` and `PINNED_SHA256` in
`app/geo_reference.py` at it. The loader refuses a file whose checksum, version or pin does not match.

## What is kept, and for how long

Everything an organization stores is kept while the organization's data is kept. Undo points (snapshots) expire
after 7 days, and a person's own notes and an account can be removed on request. `RETENTION.md` has the details,
and `docs/patient-information.md` covers the patient-information controls.

## Conventions

Table and column names, keys, indexes and the checks that hold them are in `SCHEMA-STANDARD.md`. A schema change
is a new revision in `app/migrations/`, never an edit to an old one (`docs/upgrade-and-backup.md`).
