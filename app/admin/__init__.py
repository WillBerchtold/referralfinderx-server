"""The server's admin command: `python -m app.admin`.

    python -m app.admin db status
    python -m app.admin db upgrade [--dry-run]
    python -m app.admin db load-reference [--dry-run]
    python -m app.admin db upgrade-reference [--apply]
    python -m app.admin db load-town-centers (--file PATH | --reference) [--states OH,WI] [--apply]
    python -m app.admin bootstrap --org SLUG --org-name NAME --username NAME --name "FULL NAME" --email ADDRESS [--apply]
    python -m app.admin recover status --org SLUG [--advanced]
    python -m app.admin recover ACTION --org SLUG --username NAME --reason TEXT --actor NAME [--apply]
        ACTION: setup-link | enable | disable | promote-master | reset-password | reset-mfa
    python -m app.admin seed --org SLUG --source FOLDER [--apply]
    python -m app.admin source sync --org SLUG [--source FOLDER] [--apply]
    python -m app.admin org map --org SLUG on|off [--apply]
    python -m app.admin org name --org SLUG --name NAME [--apply]

Whoever runs the server runs this from a shell on it. It is never reachable
over HTTP: no module of the API imports this package, and
`tests/test_admin_cli.py` walks every route and every imported module of
`app.main` to prove it. Nothing here starts a web server.

Every command that changes something is a dry run unless `--apply` is given,
except `db upgrade` and `db load-reference`, which apply unless `--dry-run`
is given (docs/install.md).
It needs `DATABASE_URL`; `bootstrap` and `recover` also need a sign-in
provider (`app/auth_provider/`, the same `AUTH_PROVIDER` setting as the API):
`SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`, except on a local
development database with `AUTH_DEV_MODE=1` and `APP_ENV=development`, where the development sign-in
stands in for Supabase. `seed`, `source sync`, `org`, `db upgrade-reference` and
`db load-town-centers` need no sign-in provider; `source sync` reads the
server's directory source (`DIRECTORY_SOURCE`, docs/directory-source.md)
unless `--source` names a folder.

It never prints, logs or stores a password, a token or a key. A password reset
goes through Supabase's own recovery flow, which mails the person a one-time
link; `--show-link-once` prints such a link instead, once, to the terminal
only, and refuses when the output is not a terminal. See docs/first-run.md and
docs/locked-out.md.
"""
