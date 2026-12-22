# If you are locked out

Most account problems are fixed inside the app, by a Master. This page is for the rest: the only Master cannot sign
in, is disabled, or has left. Whoever runs the server fixes it from a shell on the server. Nothing here is reachable
over HTTP.

Confirm who is asking first, through a channel you already trust (a call back to the clinic's known number, not a
reply to an email). Write down who asked and why: that goes in `--reason`, and the clinic will see it in its Logs.

A lost phone or password is reset in your own sign-in system, not here (unless you sign in with Supabase, below).

## On a server set up with `./setup`

**The first person has never signed in:** run `./setup install` again. It offers a new setup link for the work
address given at setup. If that address was wrong, make the link as below, with `--email`.

**Anyone else:** the commands run inside the API's container, in a terminal. `<clinic>` is `RFX_CLINIC_SLUG` in
`site/settings.env`. See where things stand:

```sh
docker exec -it referralfinderx-api-1 python -m app.admin recover status --org <clinic>
```

It lists the clinic's Masters by username, whether each is enabled and whether each has signed in. It changes
nothing. If the Master is shown as disabled, first run the line below with `enable` in place of `setup-link`; that
alone may be enough. To give a Master a new setup link:

```sh
docker exec -it referralfinderx-api-1 python -m app.admin recover setup-link --org <clinic> \
    --username <username> --reason "New laptop account; Pat called from the front desk" --actor "Jordan Example"
```

Read what it says it will do, then run the same line with `--apply` at the end. It prints a single-use link, once,
and signs the account out everywhere. The person opens it within 72 hours and signs in at the account's work address.

- **The work address was wrong, or has changed:** add `--email <right address>`.
- **The only Master has left:** use `promote-master` in place of `setup-link`, with the username of a trusted
  Advanced person, who sees it at the top of their account menu in the app. Then disable the old account in the app.

## On a server run by hand

Run `python -m app.admin recover ...` with the server's `DATABASE_URL` and its sign-in settings: `AUTH_PROVIDER=oidc`
and the `OIDC_` settings, or `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`.

## Every action

Each is a dry run until you add `--apply`, and each needs `--org`, `--username`, `--reason` and `--actor` (your plain
name). Neither the reason nor the name may hold patient details; the command refuses text that looks like it does.
The organization's system account is never recovered.

| Action | What it does |
| --- | --- |
| `setup-link` | With `AUTH_PROVIDER=oidc` only (every `./setup` server): prints a new single-use setup link and signs the account out everywhere. The account is then linked to whoever opens it, signed in at the account's address. `--email <work address>` replaces that address first, which an account from a Supabase installation needs. |
| `disable` | Turns off sign-in for the account and signs it out everywhere. Refused if it would leave the clinic with no enabled Master. |
| `enable` | Turns sign-in back on. |
| `promote-master` | Makes the account a Master. |
| `reset-password` | With Supabase only: Supabase mails the person a one-time recovery link. Signs them out everywhere. With `--show-link-once` it prints the link on your terminal instead, for a person with no mailbox; `FRONTEND_URL` must be set. |
| `reset-mfa` | With Supabase only: removes every second factor, so they enroll a new one at the next sign-in. Signs them out everywhere. |

A link is shown only on a terminal, never into a file, a pipe or a log, and it is never stored, logged or mailed.

## What the clinic sees

- A `user.breakglass` row in the clinic's Logs: the action, the account, your name and the reason. Never a password,
  a token or a link.
- An alert in the app for the clinic's other Masters, or, when there is no other Master, its Advanced people. The
  alert names you and the action, not the reason. The same sentence goes by email when mail is set up.

## If it fails part way

The command records what it is about to do in `admin_actions`, checks that the Logs can take the entry, and only then
makes the change. If Supabase refuses its part, nothing else changes. If a later step fails, the command says so: run
`recover status` and the same action again.
