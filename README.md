# ReferralFinderX

ReferralFinderX is a directory of medical offices for the referral teams at clinics. It keeps the details a referral needs in one place: fax and phone numbers, specialties, insurance accepted, ages seen, and whether an office is taking new patients. The people who use it keep it current, by suggesting changes that a reviewer approves. It is not for patient information.

It is free. Each clinic or health system runs its own copy, on its own server, with its own list.

## For a clinic

1. **Look:** the [map demo](https://referralfinderx.com/map/) has invented offices and needs nothing installed.
2. **Ask IT:** [For your IT team](docs/for-your-it-team.md) is one page on cost, the server, privacy, accounts, backups and help.
3. **Set it up:** [docs/set-up-your-clinic.md](docs/set-up-your-clinic.md) is one guide and one command, `./setup install`, on a Linux server with Docker. `./setup try` runs a trial with invented data on your own computer.

## What is in this repository

The setup, and the API: the server that stores a clinic's directory, its people and its logs, and answers the web app. One copy can keep several units apart, each with its own directory, people and logs. Every answer covers the caller's own organization only.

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

For a clinic:

- [Set it up](docs/set-up-your-clinic.md), with [choices](docs/options.md) for the server, web address, sign-in, mail and backups
- [Sign in with Microsoft Entra](docs/sign-in-with-microsoft-entra.md) or another OpenID Connect system
- [Load your spreadsheet](docs/list-import.md) and [turn on the map](docs/map.md)
- [The patient-information check](docs/patient-information.md), and its limits
- [Mail](docs/mail.md), [upgrades, backups and taking the data out](docs/upgrade-and-backup.md), and [if you are locked out](docs/locked-out.md)

To run it by hand, or work on it:

- [Install](docs/install.md), [first run](docs/first-run.md), [hosting](docs/hosting.md) and [every setting](docs/configuration.md)
- [The API reference](docs/api.md), [the tables](docs/data-model.md), [sign-in providers](docs/auth-providers.md), [directory sources](docs/directory-source.md) and [standard names](docs/standard-names.md)
- [TENANCY.md](TENANCY.md), [RETENTION.md](RETENTION.md), [SCHEMA-STANDARD.md](SCHEMA-STANDARD.md), [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Status

This code is shared as it is, as an example that a team can pick up and run on its own. There is no hosted service, and no promise of support, fixes or updates. Issues and pull requests are welcome, and are read when there is time.

## License

The code is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for third-party material. The ReferralFinderX name and logo are not covered by the license; see [TRADEMARKS.md](TRADEMARKS.md).

Designed and built by Will Berchtold.
