# Contributing

Thank you for taking a look. This project is shared as it is. Issues and pull requests are welcome, but reviews happen when there is time, and there is no promise that a change will be merged.

## Set up

You need Python 3.13 (`.python-version` pins it) and Git. From the repository folder:

```sh
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock         # the pinned runtime packages, with hashes
pip install -r requirements-dev.txt      # adds pytest and pytest-xdist
```

## Before you open a pull request

Run the same checks the CI workflow (`.github/workflows/ci.yml`) runs. All of them must pass.

```sh
python -m pytest -q -n 3                 # the tests, on SQLite
python tools/route_audit.py --check      # every route has an authorization check
python tools/check_lock_hashes.py requirements.lock --require-hashes
ruff check .                             # lint and import order (settings in pyproject.toml)
mypy                                     # type check of app/ (settings in pyproject.toml)
shellcheck -x setup tools/*.sh            # the shell scripts
```

### The tests on SQLite

`python -m pytest` needs no database server. Each test makes its own SQLite file in pytest's temporary folder, and no test reaches the network: a guard in `tests/` refuses any connection that is not to the local machine.

### The tests on Postgres

About 75 tests run only on Postgres, and skip without it. They need a throwaway Postgres 17 on your own machine (never a shared or hosted database: the tests refuse any host that is not local). Make two empty databases, bring the second to the current schema, and point the tests at them:

```sh
createdb -h 127.0.0.1 -U postgres rfx_test
createdb -h 127.0.0.1 -U postgres rfx_test_schema
DATABASE_URL=postgresql://postgres@127.0.0.1:5432/rfx_test_schema python -m app.admin db upgrade

export RFX_TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/rfx_test
export RFX_TEST_PG_DSN=$RFX_TEST_PG_URL
export RFX_TEST_PG_MASTER_SHAPE_URL=postgresql://postgres@127.0.0.1:5432/rfx_test_schema
python -m pytest -q -n 3
```

| Setting | What the tests use it for |
|---|---|
| `RFX_TEST_PG_URL` | Most Postgres tests. |
| `RFX_TEST_PG_DSN` | The race tests (several connections at once). The same database works. |
| `RFX_TEST_PG_MASTER_SHAPE_URL` | The snapshot-restore tests, which need a database already at the current schema (`db upgrade`). Each test runs in a transaction that is rolled back. |

### Secrets

The CI workflow runs [gitleaks](https://github.com/gitleaks/gitleaks) over the whole history. To run it yourself: `gitleaks git --redact --no-banner -v .`

## Adding a route

1. Put the route in the router file for its area under `app/routers/` (or a new one, included in `app/main.py`).
2. Give it an authorization dependency: `Depends(require_role(Role.lite))` (or `Role.staff`, `Role.steward`, `Role.owner`), with `require_role` from `app/auth.py` and `Role` from `app/models.py`. The roles are described in `docs/api.md`. A route without one fails `python tools/route_audit.py --check`. The only routes served without sign-in are the three in `UNAUTHENTICATED_ALLOWLIST` in `tools/route_audit.py`; adding to that list needs a written reason there.
3. Read and write only the caller's own organization's rows: filter every query on the caller's `org_id`, and look up any id the request names among that organization's rows only. `TENANCY.md` gives the rules. Then add the route to one of the four tables in `tests/test_tenant_isolation.py` (an id in the path, a list, a vocabulary value, or allow-listed with a reason). That test fails for a route in none of them, and proves that another organization's id answers 404 and its rows never appear.
4. Run every free-text value a request stores through the patient-information check (`app/phi_guard.py`) and the page-code check (`app/markup_guard.py`), as the existing routes do (`docs/patient-information.md`).
5. Regenerate the route table and commit it with the route: `python tools/route_audit.py > tests/route_table.txt`. `tests/test_route_table.py` fails when the table and the app differ.
6. Add tests beside the others in `tests/`, and document the route in `docs/api.md` if the [web app](https://github.com/WillBerchtold/referralfinderx-app) does not call it.

## Rules for changes

- **No real data.** Never add a real office, clinician, phone or fax number, address, NPI or email to the code, tests or sample data. Use invented values: phone numbers in 555-0100 to 555-0199, `example.org`, `example.com` and `.example` addresses, and NPIs that start with 9.
- **No patient information,** real or made up, anywhere in the repository. The tests that prove the patient-information check use shapes, not people.
- **No secrets.** Never commit a `.env` file, a key, a token or a database file.
- **Schema changes** come with a new revision appended to `REVISIONS` in `app/migrations/`, for both SQLite and Postgres; the baseline revision is never edited. `tests/test_migrations.py` checks that the revisions and the models agree.
- **Tests beside the code.** A behavior change comes with a test that shows it.
- **Comments say what the code does and why,** in plain present-tense sentences.
- **One topic per pull request,** with a short description of what changed and how you checked it.

By contributing, you agree that your contribution is licensed under the Apache License 2.0, as section 5 of the license says.

## Security problems

Do not open a public issue for a security problem. See [SECURITY.md](SECURITY.md).
