# Tenancy

What an organization (a tenant) is in this API, what keeps one organization's rows away from another's, and what
proves it.

## What a tenant is

A tenant is one row in `organizations` and every row keyed to it. The organization's `kind` is `tenant`; the
schema also allows one row of kind `core` (`uq_organizations_one_core`), a shared dataset that is not a clinic.

**Tables that carry `org_id` directly.** The directory (`offices`, `towns`, `regions`, `region_towns`,
`specialties`, `subspecialties`, `subspecialty_specialties`, `insurance_plans`, `insurance_status_sources`,
`office_insurance_node_answers`, `custom_columns`, `location_mappings`, `office_scheduled_closures`, `office_points`,
`map_lookups`), its structure
(`directory_groups`, `group_aliases`, `practices`, `facilities`, `providers`, `provider_licenses`,
`provider_affiliations`, `office_providers`, `contact_lines`, `age_ranges`), its links and tags (`office_specialties`,
`practice_specialties`, `provider_specialties`, `office_aliases`, `tags`, `office_tags`, `facility_tags`,
`group_tags`, `practice_tags`, `provider_tags`), its sources and audit (`directory_sources`, `directory_audit`,
`core_matches`, `snapshots`, `text_flags`), people and their activity (`users`, `user_sessions`, `usage_events`,
`admin_actions`, `change_requests`) and tickets and teams (`support_tickets`, `ticket_events`, `ticket_routes`,
`teams`, `team_members`, `vendor_requests`).

**Tables that carry no `org_id` and reach it through another row:**

| Table | Reaches its tenant through |
|---|---|
| `personal_notes` | the author's account, and the office it is attached to |
| `saved_filters` | the account that owns it |
| `notifications` | the account whose inbox it is |
| `ticket_messages` | the ticket |
| `office_insurance_status`, `office_custom_values`, `office_subspecialties`, `office_closures` | the office |

The three private tables are the ones to remember. A note, a saved filter and a notification belong to a person,
and the account row is what puts them in a tenant. Scoping them by their account is the tenant check.

**Shared reference tables, owned by no organization:** the geography (`geo_counties`, `geo_towns`, `geo_places`,
`geo_reference`), the insurance tree (`insurance_nodes`, `insurer_reference`) and `town_centers`. The admin command
loads them (`db load-reference`, `db load-town-centers`); they hold public reference data and nothing a clinic
typed. `geocode_cache` (`app/migrations/unmapped.py`) holds points by normalized street address for a geocoding
job; it has no model, and no route reads it.

## Keys that carry the boundary

A key from one tenant table into another carries `org_id` first, so the database itself refuses a row that pairs
one organization's row with another's. Examples: `team_members` reaches `teams` through `(org_id, team_id,
team_kind)` and `users` through `(org_id, user_id)`; `office_specialties` reaches `offices` through `(org_id,
office_id)` and `specialties` through `(org_id, specialty_id)`. The targets hold a matching unique key
(`uq_users_org_id`, `uq_offices_org_id_id`, `uq_teams_org_id`, `uq_specialties_org_id_id`, and so on).

`tests/test_fk_indexes.py` checks that every composite foreign key leads an index in column order.
`tests/test_link_tables_tenancy.py` proves the cross-organization refusals on SQLite and on a Postgres database
built from the migration.

## The boundary

Four rules about the code.

1. **`org_id` comes from the account row and nowhere else.** It is read from `user.org_id` after the token is
   verified. No route takes an organization identifier: not in a path, not in a query string, not in a body. The
   admin command (`python -m app.admin`) names an organization with `--org`; it runs only from a shell on the
   server.
2. **A read across the boundary answers 404.** Never 403. A 403 confirms the row exists, which tells a caller which
   ids are real in an organization they cannot read. Ownership is a filter inside the query, so the row is never
   loaded.
3. **A list never carries another tenant's row.** Every collection query filters on `org_id`, or on the account
   that owns the row, before it pages.
4. **No shared mutable state.** No table is written by one organization and read by another, and no tenant's rows
   are cached across requests: the in-process caches hold the vendored reference files and computations keyed by
   their own inputs. The rate limiter keys on person or address: `user:<sub>` for a verified bearer,
   `addr:<address>` with no bearer, `bad:<address>` for a bearer that failed the check, and `ceil:<address>` as the
   outer ceiling (`app/main.py`).

One deliberate exception to rule 2: an object id sent in a request *body* rather than a path may be refused with
400. `successor_office_id` on a closure request is the case: it answers "The office named as successor was not
found". A path id is a lookup; a body id is a field being validated.

## What is shared

The application code, the schema and the reference tables above. One deployment serves every organization, and
one set of tables holds them all. Nothing else crosses: no shared directory content, no shared catalog, no shared
accounts, no shared tickets, no shared activity log. A value that looks the same in two tenants (a specialty called
"Cardiology") is two rows that read alike, and renaming one does not touch the other.

A directory source (`docs/directory-source.md`) feeds an organization's directory only when an administrator runs
the `seed` or `source sync` command for that one organization, and everything it touches belongs to that
organization.

## Specialty links setting

`organizations.specialty_links` is a per-organization setting, off by default. While it is off, an office save in
that organization writes no specialty links, and its search uses the narrow specialty names. While it is on, an
office save writes the office's specialty links, and search uses the widened names (`app/specialty_links.py`). An
organization of kind `core` always behaves as on. No route changes the setting: `python -m app.admin org
specialty-links --org <slug> on|off [--apply]` does, and records the change in that organization's Logs
(`docs/first-run.md`).

## Adding an organization

`python -m app.admin bootstrap` creates the organization and its first Master (`docs/first-run.md`). Everyone else
is added in the app by that Master. `python -m app.admin seed` can then fill its directory from a directory source.

## What the harness proves

`tests/test_tenant_isolation.py` seeds two organizations with the same shapes of row and walks the live route
table, the same way `tools/route_audit.py` does for authorization. Every route is in one of four tables:

| | Checked |
|---|---|
| Routes with an object id in the path | The other tenant's id answers 404 (never 403, 200 or 500), and the caller's own id still resolves |
| Routes that return rows | The other tenant's markers and row keys appear nowhere in the response body, and the caller's own rows do appear |
| Routes taking a vocabulary term | Acting on a term another tenant uses changes none of their rows |
| Everything else | Allow-listed, with a reason recorded per route |

Every check runs in both directions. A route in none of the four tables fails the build, so a new route cannot
ship until its tenancy is declared.

Two things it does not prove:

- **That the database refuses every bad write.** There are no row-level security policies. Row-level security is
  *enabled* on every table, and every privilege of the `anon` and `authenticated` roles is revoked
  (`app/migrations/sql/0001_baseline.postgresql.sql`), so no direct database client using those roles can read a
  table at all. The boundary the API relies on is the one enforced in the application and proven by this walk;
  policies would add a second, untested tenancy rule beside the tested one. What the database does refuse on its
  own is a row that links across organizations through the composite keys above.
- **The second filter on the private tables.** Notes, saved filters and notifications are scoped by the account
  that holds them, and an account belongs to one organization, so the harness cannot build a caller for whom the
  account check passes and the tenant check has work left to do. The note reads still join the office and filter on its
  organization, the filter that would matter if an account ever spanned organizations;
  `tests/test_private_tables_office_filter.py` builds that caller directly and fails if the join is dropped.

## Review

Review this policy whenever the system would hold data one tenant is meant to read from another. Adding such a case
replaces rule 4 rather than bending it.
