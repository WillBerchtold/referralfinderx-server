# ReferralFinderX API

ReferralFinderX is a directory of medical offices for the referral teams at clinics. It keeps the details a referral needs in one place: fax and phone numbers, specialties, insurance accepted, ages seen, and whether an office is taking new patients. The people who use it keep it current, by suggesting changes that a reviewer approves. It holds no patient information.

This repository is the API: the server that stores each clinic's directory, its people and its logs, and answers the web app. One installation serves many clinics, each in its own separate directory. People sign in with one of four roles, and every answer covers the caller's own organization only.

## What is not in it

- **The data engine** that collects office details from outside sources and checks them is not included. The API has a seam for one instead: a **directory source** (`DirectorySource`) is how you bring your own data, from a folder of JSON files or from code you write ([docs/directory-source.md](docs/directory-source.md)).
- **The web app.** The screens people use live in the companion web app, in its own repository: [referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app).
- **Any real directory data.** The sample directory in `sample-data/` is invented. A team that runs this builds its own directory.

## Try it on your own computer

You need Python 3.13 and Git. This runs the API on a SQLite file with the invented sample directory, with no sign-in service and no mail.

```sh
git clone https://github.com/WillBerchtold/referralfinderx-server.git && cd referralfinderx-server
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock
export DATABASE_URL=sqlite:///./local.db AUTH_DEV_MODE=1 APP_ENV=development
python -m app.admin db upgrade
python -m app.admin db load-reference --insurance sample
python -m app.admin bootstrap --org eastside-health --org-name "Eastside Community Health" --username pat.master --email pat@example.org --apply
python -m app.admin seed --org eastside-health --source sample-data --apply
uvicorn app.main:app --reload
```

Then, in another terminal:

```sh
curl http://127.0.0.1:8000/health
curl -H "X-Dev-User-Email: pat@example.org" "http://127.0.0.1:8000/offices?limit=5"
```

`AUTH_DEV_MODE=1` is the development sign-in: a request acts as an existing account by sending its address in `X-Dev-User-Email`. The browsable API pages are at <http://127.0.0.1:8000/docs>. The development sign-in starts only with `APP_ENV=development`, a SQLite database and no sign-in service configured; otherwise the API refuses to start.

[docs/install.md](docs/install.md) explains each step and covers installing on a server with Postgres.

## Run the checks

```sh
pip install -r requirements-dev.txt
python -m pytest -q -n 3              # the tests, on SQLite
python route_audit.py --check         # every route has an authorization check
```

[CONTRIBUTING.md](CONTRIBUTING.md) covers the Postgres tests and adding a route.

## Documentation

- [docs/install.md](docs/install.md): from a clone to a running API, on your own machine and on a server
- [docs/configuration.md](docs/configuration.md): every setting, with its default and meaning
- [docs/hosting.md](docs/hosting.md): running it for real people: production settings, proxies, Postgres, mail, scheduled work, backups, and what your organization must decide
- [docs/first-run.md](docs/first-run.md): the first clinic and its first Master
- [docs/locked-out.md](docs/locked-out.md): if you are locked out
- [docs/api.md](docs/api.md): the API reference: conventions, roles and every route
- [docs/auth-providers.md](docs/auth-providers.md): sign-in providers and how to add one
- [docs/sign-in-with-microsoft-entra.md](docs/sign-in-with-microsoft-entra.md): signing in with the clinic's own Microsoft Entra ID (or another OpenID Connect system), with no Supabase
- [docs/list-import.md](docs/list-import.md): loading a clinic's own spreadsheet of offices from the app
- [docs/directory-source.md](docs/directory-source.md): bringing your own directory data
- [docs/mail.md](docs/mail.md): mail backends
- [docs/map.md](docs/map.md): the map and its points
- [docs/patient-information.md](docs/patient-information.md): the patient-information check, and its limits
- [docs/data-model.md](docs/data-model.md): the tables and how organizations are kept apart
- [docs/upgrade-and-backup.md](docs/upgrade-and-backup.md): upgrades and backups
- [TENANCY.md](TENANCY.md), [RETENTION.md](RETENTION.md), [SCHEMA-STANDARD.md](SCHEMA-STANDARD.md): the rules for tenancy, retention and the schema
- [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Status

This code is shared as it is, as an example that a team can pick up and run on its own. There is no hosted service, and no promise of support, fixes or updates. Issues and pull requests are welcome, and are read when there is time.

## License

The code is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for third-party material. The ReferralFinderX name and logo are not covered by the license; see [TRADEMARKS.md](TRADEMARKS.md).

Designed and built by Will Berchtold.
