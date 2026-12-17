# If you are locked out

Most account problems are fixed inside the clinic: a Master resets another
person's password or second factor in the app. This page is for the rest: the
only Master has lost their authenticator or password, is disabled, or has
left. Whoever runs the server fixes it from a shell on the server, with
`python -m app.admin recover`. Nothing here is reachable over HTTP.

## Before you start

- Confirm who is asking, through a channel you already trust (a call back to
  the clinic's known number, not a reply to an email). Write down who asked
  and why: that goes in `--reason`, and the clinic will see it in its Logs.
- The command needs the server's `DATABASE_URL` and its sign-in settings:
  `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`, or `AUTH_PROVIDER=oidc`
  and the `OIDC_` settings (on your own machine, `AUTH_DEV_MODE=1` and
  `APP_ENV=development` with a SQLite database instead).

## See where things stand

```
python -m app.admin recover status --org eastside-health
```

It lists the clinic's Masters: enabled or not, how many second factors each
has, and whether each has signed in. It changes nothing.

## Fix it

Every action is a dry run until you add `--apply`. Run it once without, read
what it says it will do, then run the same line with `--apply`.

```
python -m app.admin recover reset-password --org eastside-health --username pat.master \
    --reason "Pat called the front desk line; password and phone both lost" --actor "Jordan Example"
```

| Action | What it does |
| --- | --- |
| `reset-password` | Supabase mails the person a one-time recovery link (its own recovery flow). Signs them out everywhere. |
| `reset-mfa` | Removes every second factor, so they enroll a new one at the next sign-in. Signs them out everywhere. |
| `disable` | Turns off sign-in for the account and signs it out everywhere. Refused if it would leave the clinic with no enabled Master. |
| `enable` | Turns sign-in back on. |
| `promote-master` | Makes the account a Master. Use it when the only Master is gone: promote a trusted Advanced person. |
| `setup-link` | With `AUTH_PROVIDER=oidc` only: prints a new single-use setup link on your terminal, once, and signs the account out everywhere. The person opens it and signs in with the clinic's identity system at the account's address; the account is then linked to that identity. Use it for a lost or changed identity, and when moving an installation from Supabase. `--email <work address>` replaces the account's sign-in address first (needed for an account from a Supabase installation, whose made-up `…@users.referralfinderx.internal` address no identity system holds). |

With `AUTH_PROVIDER=oidc` there are no passwords and the second step belongs to
the clinic's identity system: `reset-password` and `reset-mfa` are refused and
point to `setup-link` (a lost phone is reset by the identity system's
administrator). See [sign-in-with-microsoft-entra.md](sign-in-with-microsoft-entra.md).

`--actor` is your plain name. `--reason` is required. Neither may hold patient
details; the command refuses text that looks like it does. The organization's
system account is never recovered.

### When the person has no mailbox

Add `--show-link-once` to `reset-password`. The command prints a one-time
recovery link on your terminal, once, for you to hand over in person. The
link opens the app at `FRONTEND_URL` (which must be set) and holds a
single-use code, never a session. It refuses when its output is not a
terminal (a file, a pipe or a log), and the link is never stored, logged,
alerted or mailed.

## What the clinic sees

- A `user.breakglass` row in the clinic's Logs: the action, the account, your
  name and the reason. Never a password, a token or a link.
- An alert in the app for the clinic's other Masters, or, when there is no
  other Master, its Advanced people. The alert names you and the action, not
  the reason.
- The same sentence by email, to the same people, when mail is configured.

## The order of things, and what happens on a failure

1. The intent is recorded first, in `admin_actions` (`started`).
2. The command checks that the clinic's Logs can take the audit row. If not,
   it stops there and changes nothing.
3. It asks Supabase to make its change. If Supabase refuses, the intent is
   marked `failed` with Supabase's reason, and nothing else changes.
4. It makes the local change, writes the Logs row and the alert, and marks the
   intent `completed`, together.
5. It mails the notice.

If step 4 fails after Supabase made its change, the command says so, and the
intent is marked `failed`: run `recover status` and the same action again.
