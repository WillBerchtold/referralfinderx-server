# Install

This page takes you from a clone of the repository to a running API by hand, first on your own machine with SQLite,
then on a server with Postgres. `docs/hosting.md` covers running it for real people. To set up a clinic with one
command that does all of this in containers, see `docs/set-up-your-clinic.md` instead.

## What you need

- **Python 3.13.** It is the version the tests run on and the one `requirements.lock` is resolved for;
  `.python-version` pins it. Other versions are not tested.
- **Git.**
- **A database.** A SQLite file on your own machine (nothing to install), or PostgreSQL on a server. The tests run
  on PostgreSQL 17.
- **On a server, a sign-in provider.** The API keeps no passwords. Either Supabase Auth, or the clinic's own
  identity system over OpenID Connect, such as Microsoft Entra ID, with no Supabase at all
  (`docs/auth-providers.md`, `docs/sign-in-with-microsoft-entra.md`). On your own machine the development
  sign-in needs nothing.

## Get the code and its packages

```sh
git clone https://github.com/WillBerchtold/referralfinderx-server.git
cd referralfinderx-server
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock
```

`requirements.lock` pins every package, with the sha256 of every file PyPI publishes for it, so pip installs
exactly the tree the tests ran against and refuses any file whose hash does not match. Install from it, not from
`requirements.txt`. For the tests, also `pip install -r requirements-dev.txt`.

## On your own machine (SQLite)

```sh
export DATABASE_URL=sqlite:///./local.db AUTH_DEV_MODE=1 APP_ENV=development
python -m app.admin db upgrade
python -m app.admin db load-reference --insurance sample
python -m app.admin bootstrap --org eastside-health --org-name "Eastside Community Health" \
    --username pat.master --email pat@example.org --apply
python -m app.admin seed --org eastside-health --source sample-data --apply
uvicorn app.main:app --reload
```

What each step does:

1. `db upgrade` builds the schema in the empty file and prints each revision it applied.
2. `db load-reference --insurance sample` loads the shared reference data: the insurance list, the geography and
   each town's center for the map. `--insurance sample` asks for the invented insurance list the sample directory
   uses; without it the command loads the U.S. list, which is what a real clinic uses (`docs/standard-names.md`).
3. `bootstrap` makes the first clinic and its first Master. With `AUTH_DEV_MODE=1`, `APP_ENV=development` and
   SQLite it uses the development sign-in, so no mail is sent. Without `--apply` it only says what it would do
   (`docs/first-run.md`).
4. `seed` adds the invented sample directory in `sample-data/` (528 offices) to that clinic
   (`docs/directory-source.md`). Leave it out for an empty directory.
5. `uvicorn` starts the API on <http://127.0.0.1:8000>.

Check it:

```sh
curl http://127.0.0.1:8000/health
curl -H "X-Dev-User-Email: pat@example.org" http://127.0.0.1:8000/me
curl -H "X-Dev-User-Email: pat@example.org" "http://127.0.0.1:8000/offices?limit=5"
```

With `AUTH_DEV_MODE=1` a request acts as an existing account by sending its address in `X-Dev-User-Email`, and the
OpenAPI pages are at <http://127.0.0.1:8000/docs>. The development sign-in starts only with `APP_ENV=development`
said outright, a SQLite database (`DATABASE_URL`, and `MASTER_READ_URL` when set) and no sign-in service
configured. Anything else, an unset `APP_ENV` included, refuses to start (`docs/auth-providers.md`). Never set
these switches on a server.

To use the companion web app ([referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app)) against this API, start its development server on <http://localhost:5173>, the
origin the API allows off production. Its own README covers it.

## On a server (Postgres)

1. Make an empty Postgres database and a role that owns it. The API connects as that role.
2. Set the settings `docs/hosting.md` lists, at least `APP_ENV=production`, `DATABASE_URL`, the sign-in provider's
   settings and `FRONTEND_URL`. `docs/configuration.md` lists every setting.
3. Run, from a shell on the server, with those settings:

   ```sh
   python -m app.admin db upgrade
   python -m app.admin db load-reference
   python -m app.admin bootstrap --org <slug> --org-name "<clinic name>" --username <username> --email <address>
   python -m app.admin bootstrap --org <slug> --org-name "<clinic name>" --username <username> --email <address> --apply
   ```

   The second `bootstrap` line makes the account. With `AUTH_PROVIDER=oidc` it prints a single-use setup link, on a
   terminal only, for you to hand over; Supabase mails the person an invite to set their own password.

4. Start the API behind a TLS proxy, for example:

   ```sh
   uvicorn app.main:app --no-proxy-headers --host 0.0.0.0 --port 8000
   ```

   Run it as one worker process (no `--workers`): the rate limiter keeps its counts in memory
   ([docs/hosting.md](hosting.md#one-worker-process)).

The API refuses to start, with one sentence naming the problem, if the database is not at the current schema
revision, or if a setting is missing or wrong. It never changes the schema itself.

## The admin command

Everything that sets up or repairs an installation runs from a shell on the server, never over HTTP:

| Command | What it does |
|---|---|
| `python -m app.admin db status` | Where the schema stands. Changes nothing. |
| `python -m app.admin db upgrade` | Applies every pending schema revision, in one transaction. |
| `python -m app.admin db load-reference [--insurance sample] [--without-centers]` | Loads the insurance list (the U.S. one, or the invented sample one with `--insurance sample`), the geography and the town centers, each once. |
| `python -m app.admin db load-town-centers --reference --apply` | Loads where the map measures each town from, for every town (`docs/map.md`). |
| `python -m app.admin db upgrade-reference --apply` | Moves a database loaded with an older geography or insurance tree to the version this release carries (`docs/data-model.md`). |
| `python -m app.admin bootstrap ...` | The first clinic and its first Master (`docs/first-run.md`). |
| `python -m app.admin recover ...` | Gets a clinic back into an account it cannot unlock (`docs/locked-out.md`). |
| `python -m app.admin seed ...` | Adds a directory source's offices to a clinic (`docs/directory-source.md`). |
| `python -m app.admin source sync ...` | Files a directory source's suggested changes and closures for review. |
| `python -m app.admin org name ...` | Changes a clinic's name. Its short name, which the commands find it by, stays. |
| `python -m app.admin org map ...` | Turns a clinic's map on or off (`docs/map.md`). |
| `python -m app.admin org specialty-links ...` | Turns a clinic's specialty links on or off (`docs/first-run.md`). |

`bootstrap`, `recover`, `seed`, `source sync` and `org` are dry runs until you add `--apply`.
`python -m app.admin <command> --help` lists each command's options.
