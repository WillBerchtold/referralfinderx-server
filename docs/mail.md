# Mail

The API sends mail in a few places: an invite or password-reset link for a
person you add, the reset link someone asks for on the sign-in screen, and a
short notice when an administrator changes an account from the server. A
**mail backend** does the sending. You choose one with a single setting.

On a `./setup` server, put the settings below in a file `site/api.env`, one
`NAME=value` a line, make it readable by you only (`chmod 600 site/api.env`),
and run `./setup install` again. Put a password that holds `$` or `#` in
single quotes. In a container `localhost` is the container
itself, so give a relay on the same server by its network name or address.

## The setting

`MAIL_BACKEND` chooses the backend:

| Value | Use |
|---|---|
| `log` | The default. Delivers nothing. Writes one log line per mail. Good for trying the API on your own machine. |
| `smtp` | Any mail relay that speaks SMTP. |
| `cloudflare` | Cloudflare Email Service (Email Sending). |

When `MAIL_BACKEND` is not set, the API uses `cloudflare` if
`CLOUDFLARE_ACCOUNT_ID` or `CLOUDFLARE_EMAIL_TOKEN` is set, and `log`
otherwise.
SMTP settings alone never switch the backend on; set `MAIL_BACKEND=smtp`.

The API refuses to start, with one plain sentence saying what to fix, when:

- `MAIL_BACKEND` names a backend it does not know;
- the chosen backend is missing a setting it needs, or a setting is not
  valid (a port that is not a number, an account id of the wrong shape);
- `SMTP_STARTTLS=0` is set for a relay that is not on the same machine.

## Settings for every backend

- `MAIL_FROM`: the sender, as `name@example.org` or
  `Name <name@example.org>`. The domain must be one your mail service lets you
  send from. The built-in default is an example.org placeholder; set your
  own.
- `MAIL_REPLY_TO`: where replies go, and the address the mails print for
  questions. The built-in default is an example.org placeholder; set your
  own.
- `APP_NAME`: the product name in every subject and in the mail's header
  (default ReferralFinderX; see `TRADEMARKS.md`).
- `MAIL_LOGO_URL`: optional. The https address of a small square image shown
  beside the name. The repository ships no logo, so unset means no image.
  Mail clients load it from that address; host it where a cross-origin image
  load is allowed (a `Cross-Origin-Resource-Policy: same-site` header makes
  it show as broken on iPhone).

## The log backend

Nothing leaves the server. For each mail the API writes one line:

```
Mail not delivered (MAIL_BACKEND=log): to a clinic.example address, subject: You're invited to ReferralFinderX
```

The line holds the recipient's **domain** and the subject, and nothing else:
not the name part of the address, not the body, and never a setup link or a
token. A test checks that a setup link never reaches the log.

Because nothing was delivered, the API reports the mail as not sent. Where it
would have mailed a setup link, the screen shows the link instead so you can
pass it on yourself, exactly as it does when no mail service is set up.

## The SMTP backend

Settings:

| Setting | Meaning |
|---|---|
| `SMTP_HOST` | Required. The relay's host name. |
| `SMTP_PORT` | Optional. 587 by default, 465 with `SMTP_SSL=1`. |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | Optional, but set together. Used to log in after the connection is encrypted. |
| `SMTP_STARTTLS` | `1` by default. The connection starts plain and switches to TLS before any password or message is sent. |
| `SMTP_SSL` | `0` by default. `1` makes the connection TLS from the first byte (usually port 465). Do not combine with `SMTP_STARTTLS=1`. |

The connection must be encrypted. If the server does not offer STARTTLS, the
mail is not sent and nothing is sent in the clear. Certificates are checked
against the system's trusted authorities. The one exception: for a relay on
the same machine (`localhost`, `127.0.0.1` or `::1`) you may set
`SMTP_STARTTLS=0`.

Connections time out after 10 seconds. A failed send is logged with a short
reason (`refused: 535 SMTPAuthenticationError`, `failed: TimeoutError`),
never the password, the message or a link.

Example, a relay with a login:

```
MAIL_BACKEND=smtp
SMTP_HOST=smtp.example.org
SMTP_USERNAME=api-sender
SMTP_PASSWORD=...
MAIL_FROM=Example <invites@example.org>
MAIL_REPLY_TO=help@example.org
```

Example, a relay running next to the API:

```
MAIL_BACKEND=smtp
SMTP_HOST=127.0.0.1
SMTP_PORT=25
SMTP_STARTTLS=0
```

## The Cloudflare backend

Settings: `CLOUDFLARE_ACCOUNT_ID` (the 32-character account id) and
`CLOUDFLARE_EMAIL_TOKEN` (an API token with the "Email Sending: Edit"
permission). The `MAIL_FROM` domain must be onboarded under Email Service,
Email Sending. The mail goes through Cloudflare's REST API; a mail the
service accepts, queues or sends counts as sent, and one it refuses or
reports bounced on the spot counts as not sent.

## When a mail is not sent

A mail failure never undoes the account or the link. The API reports that the
mail was not sent, and the person adding the account passes the setup link on
by hand. Logs say why in a few words and never include the address, the
message or the link.

## For developers

`app/emailer.py` builds each mail (subject, text, HTML) and hands
it to `app.mailer.current().send(message)`. A backend is a class in
`app/mailer/` with a `send(message)` that returns a result (sent or not sent,
and a short reason) and never raises for a delivery failure. Add one to
`BACKENDS` in `app/mailer/select.py` with its own settings check. The log
backend is the development mailer.
