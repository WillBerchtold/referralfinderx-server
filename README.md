# ReferralFinderX API

ReferralFinderX is a directory of medical offices for the referral teams at clinics. It keeps the details a referral needs in one place: fax and phone numbers, specialties, insurance accepted, ages seen, and whether an office is taking new patients. The people who use it keep it current, by suggesting changes that a reviewer approves. It holds no patient information.

This repository is the API: the server that stores each clinic's directory, its people and its logs, and answers the web app. Each clinic or health system runs its own copy; one copy can keep several units apart, each with its own directory, people and logs. People sign in with one of four roles, and every answer covers the caller's own organization only.

**To set it up for your clinic, start with [docs/set-up-your-clinic.md](docs/set-up-your-clinic.md):** one page and one command, `./setup install`, on a Linux server with Docker. `./setup try` runs a trial with invented data on your own computer.

## What is not in it

- **The data engine** that collects office details from outside sources and checks them is not included. The API has a seam for one instead: a **directory source** (`DirectorySource`) is how you bring your own data, from a folder of JSON files or from code you write ([docs/directory-source.md](docs/directory-source.md)).
- **The web app.** The screens people use live in the companion web app, in its own repository: [referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app).
- **Any real directory data.** The sample directory in `sample-data/` is invented. A team that runs this builds its own directory.

## Run it from the code

For development: [docs/install.md](docs/install.md) runs the API from a clone with Python 3.13, a SQLite file, the
invented sample directory and the development sign-in, in a few commands, then covers a server with Postgres by hand.

## Run the checks

```sh
pip install -r requirements-dev.txt
python -m pytest -q -n 3              # the tests, on SQLite
python tools/route_audit.py --check   # every route has an authorization check
```

[CONTRIBUTING.md](CONTRIBUTING.md) covers the Postgres tests and adding a route.

## Documentation

- [docs/set-up-your-clinic.md](docs/set-up-your-clinic.md): set it up for your clinic with one command; [docs/options.md](docs/options.md): choices for the server, web address, sign-in, mail and backups
- [docs/install.md](docs/install.md): from a clone to a running API by hand, on your own machine and on a server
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
