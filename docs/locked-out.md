# If you are locked out

Most account problems are fixed inside the app, by a Master. This page is for the rest: the only Master cannot sign
in, is disabled, or has left. Whoever runs the server fixes it from a shell on the server. Nothing here is reachable
over HTTP.

Confirm who is asking first, through a channel you already trust (a call back to the clinic's known number, not a
reply to an email). A lost phone or password is reset in your own sign-in system, not here (unless you sign in with
Supabase, below).

## On a server set up with `./setup`

```sh
./setup unlock
```

It lists the clinic's Masters and asks who needs to get back in, who asked and why, and your name. It says what it
will do before it does it.

- **The Master cannot sign in, or never has:** choose them. The setup shows their work address, to correct if it is
  wrong, and prints a single-use setup link, once. The person opens it within 72 hours and signs in at that address.
  Any link they had before stops working, and they are signed out everywhere. If you change the address, the work
  account they used before can still sign in until the new link is opened: if it should not, block it in your own
  sign-in system first.
- **The Master is disabled:** choose them. The setup asks before it turns their sign-in back on, then makes the link.
- **The only Master has left:** block their work account in your own sign-in system. Then type 0 and choose who becomes
  a Master, who disables the old account in the app. If nobody else has an account, choose the Master who left instead
  and type the new person's work address: the link gives them that account, and they change its name in the app.

## On a server run by hand

Run `python -m app.admin recover ...` with the server's `DATABASE_URL` and its sign-in settings: `AUTH_PROVIDER=oidc`
and the `OIDC_` settings, or `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`. `recover status --org <clinic>` lists the
Masters (with `--advanced`, the Advanced people). Each action below is a dry run until you add `--apply`, and each
needs `--org`, `--username`, `--reason` and `--actor` (your plain name). Neither the reason nor the name may hold
patient details; the command refuses text that looks like it does. The clinic's system account is never recovered.

| Action | What it does |
| --- | --- |
| `setup-link` | With `AUTH_PROVIDER=oidc` only: prints a new single-use setup link and signs the account out everywhere. The account is then linked to whoever opens it, signed in at the account's address. `--email <work address>` replaces that address first, which an account from a Supabase installation needs. |
| `enable`, `disable` | Turns sign-in on or off for the account. `disable` signs it out everywhere, and is refused if it would leave the clinic with no enabled Master. |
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
makes the change. If a step fails, it says so: do the same again.
