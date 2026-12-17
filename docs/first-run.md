# First run: a new installation

This sets up an empty database, the first clinic and its first Master. Every
step runs from a shell on the server, with the server's own settings. None of
it is reachable over HTTP.

## What you need

- Python 3.13. It is the version the tests run on (3.13.15) and the one
  `requirements.lock` is resolved for; `.python-version` pins it. Other
  versions are not tested.
- `DATABASE_URL`: an empty Postgres database (or, on your own machine, a
  SQLite file path such as `sqlite:///./local.db`).
- A sign-in provider, one of:
  - `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`: the Supabase project that
    signs people in. The key stays on the server; the command never prints
    it. `AUTH_PROVIDER=supabase` is chosen anyway when `SUPABASE_URL` is set.
  - `AUTH_PROVIDER=oidc` and the `OIDC_` settings: the clinic's own identity
    system, such as Microsoft Entra ID
    ([sign-in-with-microsoft-entra.md](sign-in-with-microsoft-entra.md)).

  See `docs/auth-providers.md`.
- `FRONTEND_URL` (optional): where the invite link sends the person. Add it to
  the Supabase project's allowed redirect addresses. It is also allowed as a
  browser origin (CORS).
- `APP_ENV=production` on a production server. It keeps the development
  sign-in from starting, makes Cloudflare's Turnstile test secrets go to
  Cloudflare like any other secret, and drops the local dev server's origin
  from the CORS list. Unset (or `development`, `dev`, `local`, `test`) means a
  developer's machine; any other value counts as production.
- `CORS_ORIGINS` (optional): more browser origins allowed to call the API,
  comma-separated, each a bare origin such as `https://www.example.org` (no
  path, no wildcard). Unset, only `FRONTEND_URL` and, off production, the
  local dev server (`http://localhost:5173`) are allowed.

`docs/configuration.md` lists every setting; `docs/hosting.md` covers the rest
of a production server.

## Steps

1. Build the schema.

   ```
   python -m app.admin db upgrade
   ```

   It prints `Applied: 0001_baseline, 0002_sign_in_setup_links, 0003_geo_town_name_lookup`. Running it again prints `Nothing to
   do`. `python -m app.admin db status` tells you where the database stands at
   any time and changes nothing.

2. Load the shared reference data (the U.S. insurance list, the geography and each town's center for the map).

   ```
   python -m app.admin db load-reference
   ```

   It loads each set once and skips a set that is already there. It takes a few seconds and about 250 MB of
   memory. (Only the invented sample directory in `sample-data/` asks for `--insurance sample`.)

3. Create the clinic and its Master. First without `--apply`, to see what will
   happen:

   ```
   python -m app.admin bootstrap --org eastside-health --org-name "Eastside Community Health" \
       --username pat.master --email pat@example.org
   ```

   Then the same line with `--apply`. With Supabase, Supabase mails the
   invite to that address; the link in it lets the person set their own
   password. Nobody else ever sees or sets it.

   With `AUTH_PROVIDER=oidc`, run it on a terminal: it prints a single-use
   setup link, once, for you to hand to the person. They open it, sign in with
   their own identity system at that same address, and the account is theirs.
   The link is never stored (only a hash of it), logged or mailed.

4. Start the API. It refuses to start, and says why, if the database is not
   at the current revision.

After this, the Master adds everyone else in the app. `bootstrap` refuses a
clinic that already has a Master.

The Master can then load the clinic's own spreadsheet of offices from the app
(Master settings > Load a spreadsheet): see `docs/list-import.md`. A town the
geography from step 2 holds is linked to it; any other is kept as typed.

## Specialty links

A new clinic starts with specialty links off: an office save writes no
specialty links, and search matches the narrow specialty names.
With them on, an office save also links the office to each specialty it
names, and search matches the wider set of names those links bring in. No
route changes this setting. Turn it on or off for one clinic from the server:

```
python -m app.admin org specialty-links --org <slug> on            # dry run: says what would change
python -m app.admin org specialty-links --org <slug> on --apply    # turns it on
```

An applied change records an `organization.specialty_links_switched` row in
the clinic's Logs. The map has a switch of its own (`docs/map.md`).

## On your own machine

With `AUTH_DEV_MODE=1`, `APP_ENV=development` and a SQLite `DATABASE_URL`, the command uses the
development sign-in instead of Supabase: no invite is sent, and the API lets
you act as that person with the `X-Dev-User-Email` header. The command refuses
`AUTH_DEV_MODE=1` with any other database.

To try the `oidc` sign-in on one machine, with Postgres too, `tools/fake_oidc_issuer.py` stands in for the
clinic's identity system. Its address is plain http (`OIDC_ISSUER=http://localhost:<port>`), which is accepted
only with `APP_ENV=development` set: leaving `APP_ENV` unset is not enough, and step 3 and the API refuse to start
and say so. `bootstrap --apply` prints the setup link only when its output is a terminal, so run it in one, not
through a pipe or into a file.

## What gets recorded

Each applied command writes a row in `admin_actions` (what was asked, by
which command, and whether it finished) and a `user.created` row in the
clinic's Logs. Neither ever holds a password, a token or a link.
