# Configuration

The API reads its settings from environment variables, once, when it starts (a few are read again on each use,
noted below). The admin command (`python -m app.admin`) reads the same variables. `.env.example` lists every
setting with a placeholder; the API itself does not read a `.env` file, so export the values or let your host
set them. On a `./setup` server, put your own in `site/api.env`, one `NAME=value` a line, and run `./setup install`
again. Never put `DATABASE_URL` there: it would replace the one `./setup` made. The address and the sign-in settings
that `./setup` makes win over that file.

A setting that is wrong in a way that matters stops the start with one plain sentence, rather than quietly
meaning something else. Most number settings are the exception: an unreadable number falls back to its default, so a
typo cannot turn a limit off. `TRUSTED_PROXY_HOPS` is not: an unreadable value stops the start.

## The basics

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./referralfinderx.db` | The database. A SQLite file (`sqlite:///./local.db`) on your own machine, or Postgres (`postgresql://user:password@host:5432/dbname`) on a server. The admin command has no default: it refuses to run until this is set, so it never works on a database by accident. |
| `APP_ENV` | unset | `production` on a production server, `development` on your own machine. The development sign-in needs `development` exactly: unset, or any other value, keeps it from starting. For the rest, unset, `development`, `dev`, `local` or `test` count as a developer's machine and any other value counts as production: production sends Turnstile test secrets to Cloudflare like any other secret, and drops the local dev server's origin from the allowed browser origins. |
| `APP_NAME` | `ReferralFinderX` | The product name people see: the subject and text of every mail, and the title of the API pages. Plain text, 1 to 40 characters (letters, digits, spaces and `. , ' & + -`); anything else stops the start. The same rule as the web app's `VITE_APP_NAME`: set both to the same value. See `TRADEMARKS.md`. |
| `FRONTEND_URL` | unset | Where the web app is served, such as `https://app.example.org`. Setup and recovery links point here, it is allowed as a browser origin, and the password-reset bot check accepts only tokens solved on its host name. Add it to the sign-in provider's allowed redirect addresses. |
| `CORS_ORIGINS` | unset | More browser origins allowed to call the API, comma-separated. Each is a bare origin (`https://www.example.org`): no path, no wildcard; anything else stops the start. Unset, only `FRONTEND_URL` and, off production, the local dev server (`http://localhost:5173`) are allowed. |
| `API_ALLOWED_HOSTS` | unset (every host) | The host names the API answers to, comma-separated, such as `api.example.org`. Any other `Host` gets a plain 404, except `/health`. Set it to the API's public name, so the hosting platform's own address for the service cannot be used to go around a CDN in front of it. |
| `ENABLE_API_DOCS` | unset | `1` serves the OpenAPI schema at `/openapi.json` and its pages at `/docs` and `/redoc`. They are also on with `AUTH_DEV_MODE=1`. Otherwise those paths answer 404. |
| `TRUSTED_PROXY_HOPS` | `0` | Number of reverse proxies from 0 to 99. Zero uses the socket address and ignores `X-Forwarded-For`. Set the exact count and list every proxy in `TRUSTED_PROXY_PEERS`. Invalid counts stop startup. |
| `TRUSTED_PROXY_PEERS` | unset | Comma-separated proxy IPs or CIDRs. The API trusts one address from the right of `X-Forwarded-For` per listed hop, starting at the socket. Empty trusts none. Invalid ranges stop startup. |
| `TRUSTED_PROXY_RANGES` | unset | Comma-separated CIDR ranges (IPv4 and IPv6) of a CDN that sets `CF-Connecting-IP`. That header is believed only when the recorded hop is inside one of these ranges; unset, it is ignored. An entry that does not parse stops the start. |

## Sign-in

See `docs/auth-providers.md` for how a provider is chosen and how to add one.

| Setting | Default | Meaning |
|---|---|---|
| `AUTH_PROVIDER` | chosen for you | `supabase`, `oidc` (the clinic's own identity system; never chosen for you) or `dev` (which also needs `AUTH_DEV_MODE=1` and `APP_ENV=development`). Unset: `supabase` when `SUPABASE_URL` or `SUPABASE_JWT_SECRET` is set, otherwise `dev` when `AUTH_DEV_MODE=1`. An unknown name, a missing setting, or nothing chosen at all stops the start. |
| `AUTH_DEV_MODE` | unset | `1` turns on the development sign-in: a request acts as an existing account by sending its address in `X-Dev-User-Email`. Refused, and the API does not start, unless `APP_ENV=development` is set as well, the database is a local SQLite file and no Supabase setting is present. Never on a server. |
| `SUPABASE_URL` | unset | The Supabase project that signs people in. Tokens are checked against its public signing keys. |
| `SUPABASE_JWT_SECRET` | unset | Only for older Supabase projects that still sign tokens with a shared secret. |
| `SUPABASE_SERVICE_ROLE_KEY` | unset | The project's service key, for account work: adding people, setup and recovery links, clearing second factors, and the admin command's `bootstrap` and `recover`. Read on each use. It stays on the server; nothing prints or logs it. |
| `SUPABASE_EMAIL_PROVISIONING` | unset | `1` makes adding a person use Supabase's own email invite, which needs a real email address for them. Unset, the API makes the account itself and either mails a setup link through its own mail backend or shows the link or a temporary password to the Master who added the person. |
| `OIDC_ISSUER` | unset | With `AUTH_PROVIDER=oidc`: the issuer, exactly as its tokens' `iss` reads. Microsoft Entra ID: `https://login.microsoftonline.com/<tenant id>/v2.0`; `common`, `organizations`, `consumers`, a domain name, the personal-account tenant and the v1 issuer stop the start. Must be https (http only for `localhost` with `APP_ENV=development`). Its discovery document must name the same issuer. See `docs/sign-in-with-microsoft-entra.md`. |
| `OIDC_CLIENT_ID` | unset | The web app's client id. A token requested by any other client (`azp`, or `client_id`) is refused. |
| `OIDC_AUDIENCE` | unset | This API's identifier, exactly as the token's `aud` reads (Entra v2.0: the API's application id). |
| `OIDC_SCOPE` | unset | The scope a token must carry (`scp` or `scope`), e.g. `access_as_user`; a full `api://.../access_as_user` is read as its last part. |
| `OIDC_SECOND_STEP` | unset (required) | `token`: each access token must show the second step (`amr` holds `mfa` or `ngcmfa`). `provider`: the identity system itself requires it for this app (Entra: a Conditional Access policy). |
| `OIDC_ALGORITHMS` | `RS256` | Comma-separated signing algorithms accepted; only `RS`, `PS` and `ES` 256 to 512. |
| `OIDC_EMAIL_CLAIM` | `preferred_username` (Entra), `email` (others) | The claim holding the person's address, compared with the address a Master entered when a setup link is used: `email`, `preferred_username` or `upn`. |
| `OIDC_ALLOW_GUESTS` | `0` | Entra only: `1` lets a guest in the tenant link an account (a Master still adds them). |
| `OIDC_SETUP_LINK_HOURS` | `72` | How long a setup link works, 1 to 168 hours. |
| `MFA_ENFORCED` | unset | `1` requires a second factor: a sign-in without one is refused (403 `mfa_required`) on every route but `GET /me` and signing out, until the person completes it. |
| `CLINIC_SESSION_MAX_HOURS` | `12` | A sign-in ends this many hours after the password was entered, however active. Match it to the sign-in provider's own session setting. |
| `CLINIC_SESSION_IDLE_MINUTES` | `60` | A sign-in ends after this many minutes with no request. |
| `CLINIC_SESSION_MICROSOFT_IDLE_MINUTES` | `240` | The idle limit instead of the one above, for a session whose sign-in record shows a Microsoft sign-in that included Microsoft's own second step. The shipped providers refuse outside sign-ins (`docs/auth-providers.md`), so with them this limit does not come into play. |
| `TURNSTILE_SECRET_KEY` | unset | The Cloudflare Turnstile secret for the "Forgot password" form (the site key goes to the web app). Read on each use. Unset, that form is refused (503) outside development, so nothing is sent until it is set. Cloudflare's published test secrets answer locally off production; with `APP_ENV=production` the API refuses to start with one. |
| `SELF_SERVICE_RESET_DAILY_CAP` | `100` | The most recovery links the "Forgot password" form sends across the whole service in one UTC day. Kept in memory; a restart starts the count again. `0` sends none. |
| `MASTER_READ_URL` | unset | A read connection to a shared directory database. The API checks it only to refuse the development sign-in when it is set to anything but a local SQLite file. |

Accounts that sign in with a username and no email get the sign-in address `<username>@users.referralfinderx.internal`.
The domain is fixed in the code, under the reserved `.internal` name, which never resolves and receives no mail.
The web app's `VITE_AUTH_EMAIL_DOMAIN` must match it.

## Mail

See `docs/mail.md` for each backend.

| Setting | Default | Meaning |
|---|---|---|
| `MAIL_BACKEND` | `log` | `log` (delivers nothing; one log line per mail), `smtp` or `cloudflare`. Unset: `cloudflare` when `CLOUDFLARE_ACCOUNT_ID` or `CLOUDFLARE_EMAIL_TOKEN` is set, otherwise `log`. |
| `MAIL_FROM` | `<APP_NAME> <invites@example.org>` | The sender, `name@example.org` or `Name <name@example.org>`. Its domain must be one your mail service lets you send from. The default is a placeholder: set your own. |
| `MAIL_REPLY_TO` | `hello@example.org` | Where replies go, and the address the mails print for questions. A placeholder: set your own. |
| `MAIL_LOGO_URL` | unset | An https address of a small square image shown beside the name at the top of every mail (34 px). Unset, the mails carry no image. Mail clients fetch it from this address, so host it where a cross-origin image load is allowed. Anything but one https address stops the start. |
| `SMTP_HOST` | unset | Required with `MAIL_BACKEND=smtp`: the relay's host name. |
| `SMTP_PORT` | `587` (`465` with `SMTP_SSL=1`) | The relay's port. |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | unset | Optional, set together. Used to log in after the connection is encrypted. |
| `SMTP_STARTTLS` | `1` | Start plain and switch to TLS before anything is sent. `0` is allowed only for a relay on the same machine. |
| `SMTP_SSL` | `0` | `1` uses TLS from the first byte (usually port 465). Do not combine with `SMTP_STARTTLS=1`. |
| `CLOUDFLARE_ACCOUNT_ID` | unset | With `MAIL_BACKEND=cloudflare`: the 32-character account id. |
| `CLOUDFLARE_EMAIL_TOKEN` | unset | With `MAIL_BACKEND=cloudflare`: an API token with the "Email Sending: Edit" permission. |

## The directory source

See `docs/directory-source.md`.

| Setting | Default | Meaning |
|---|---|---|
| `DIRECTORY_SOURCE` | `none` | `none` (no source) or `file` (a folder of JSON files). Any other value is refused. |
| `DIRECTORY_SOURCE_PATH` | unset | With `DIRECTORY_SOURCE=file`: the folder that holds `offices.json`. |

## Hidden categories

By default nothing is hidden: every office a clinic loads or adds shows in every list, count, filter, the map and
search, and every standard specialty can be picked.

| Setting | Default | Meaning |
|---|---|---|
| `RESERVED_CATEGORIES_FILE` | unset (the shipped empty list, `app/vocabulary_sources/reserved.json`) | A JSON file naming categories to keep out of every directory read. An office is hidden when every specialty it names (its text, its main specialty, its links) is on the list, unless a keep pattern matches its name or subspecialty; a hidden specialty is never offered as a pick. Read again when the file changes; restart the API after changing the setting itself. A named file that is missing hides nothing and is logged. |

The file's shape (see `tests/fixtures/reserved-categories.json` for a filled example):

```json
{
  "entries": [
    {"kind": "specialty", "name": "Occupational Medicine", "reserved": true},
    {"kind": "office_kind", "name": "general_dentistry", "reserved": true}
  ],
  "office_kind_specialties": {"Dentistry": "general_dentistry"},
  "office_kind_keep": ["\\borthodont"],
  "office_kind_lifts": {}
}
```

`office_kind_specialties` maps a printed specialty to a hidden kind of office; `office_kind_keep` holds Python
regular expressions that keep an office shown (its own name, its printed subspecialty or a live subspecialty);
`office_kind_lifts` lifts a hidden kind for offices whose specialty is named
(`{"home_health": {"specialties": ["Home Health"]}}`).

## Background work

| Setting | Default | Meaning |
|---|---|---|
| `SCHEDULED_CLOSURES` | on | The hourly pass inside the API that closes each office on its approved closing day. `0` turns it off, and then nothing closes those offices. |
| `ADDRESS_LOOKUPS` | on | The pass inside the API that places offices on the map from their street addresses, with the U.S. Census Bureau's geocoder, for each clinic whose Master turned the map on (docs/map.md). `0` turns every outside lookup off for the whole server: nothing is sent, the map still turns on, and offices keep the points a directory source gave them. |
| `ADDRESS_LOOKUP_BATCH` | 1000 | The most addresses in one file sent to the geocoder (at most 10,000, the geocoder's own limit). |
| `ADDRESS_LOOKUP_TIMEOUT` | 300 | Seconds one file may take to come back before it counts as unanswered and waits to be sent again. |
| `ADDRESS_LOOKUP_URL` | the Census Bureau's batch address form | Where files are sent. Change it only for a copy of the same service. |
| `ADDRESS_LOOKUP_BENCHMARK` | `Public_AR_Current` | The geocoder's address data to match against. |

## Capacity

The defaults suit one API process on about one CPU. Each is a whole number; an unreadable value means the default.

| Setting | Default | Meaning |
|---|---|---|
| `DB_POOL_SIZE` | `5` | Postgres connections each process keeps open. |
| `DB_MAX_OVERFLOW` | `10` | More connections each process may open under load. `DB_POOL_SIZE` plus this must fit under the database's (or its pooler's) connection limit. |
| `DB_POOL_TIMEOUT` | `10` | Seconds a request waits for a free connection before it gets a 503 with `Retry-After`. |
| `DB_QUERY_CACHE_SIZE` | `100` | Compiled statements SQLAlchemy keeps per engine. Higher uses more memory. |
| `MAX_REQUESTS_IN_FLIGHT` | `80` | Requests inside the process at once; more get a 503 with `Retry-After`. `/health` is never refused. |
| `THREADPOOL_SIZE` | `MAX_REQUESTS_IN_FLIGHT` + 8 | Worker threads. A smaller value is raised to that floor. |
| `RATE_LIMIT_ADDRESS_CEILING` | `5500` | Requests a minute from one address, all routes together. |
| `RATE_LIMIT_OFFICE_CAP_SIMILAR` | `30` | `GET /offices/similar` calls a minute from one address, on top of each person's own limit. |
| `RATE_LIMIT_OFFICE_CAP_LOGS_EXPORT` | `2` | `POST /logs/export` calls a minute from one address, on top of each person's own limit. |
| `RATE_LIMIT_TOKEN_CACHE_SIZE` | `10000` | Verified tokens the rate limiter remembers, to tell a known caller from a stranger. A few MB. |
| `RATE_LIMIT_DISABLED` | unset | `1` turns every rate limit off. For the test suite only; with `APP_ENV=production` the API refuses to start. |

## Scripts and tests

These are read by the maintenance scripts in the repository root and `tools/`, and by the tests, not by the API.

| Setting | Read by | Meaning |
|---|---|---|
| `DB_GUARD_PRODUCTION_REF`, `DB_GUARD_SHARED_REF` | `tools/db_url_guard.py` and the scripts that use it | The project refs of a hosted production database and of a hosted shared directory database, letters and digits only. Unset, no URL is recognized as either, and every script refuses any remote host. |
| `RFX_BACKFILL_ALLOW_SQLITE` | `tools/backfill_clinic_tags.py`, `tools/backfill_specialty_links.py` | `1` lets the backfill run against a SQLite file, for trying it locally. |
| `RFX_ADD_ENTRIES_ALLOW_SQLITE` | `tools/add_standard_entries.py` | The same, for that tool. |
| `PGHOST`, `PGHOSTADDR`, `PGSERVICE`, `PGSERVICEFILE` | `tools/db_url_guard.py` | Not settings: the scripts refuse to run while one of them is set (`PGHOST` only when the URL names no host), because the Postgres client would honor it whatever the URL says. |
| `RFX_TEST_PG_URL`, `RFX_TEST_PG_DSN`, `RFX_TEST_PG_MASTER_SHAPE_URL` | the tests | Local throwaway Postgres databases for the Postgres tests (`CONTRIBUTING.md`). Unset, those tests skip. |
| `APP_NAME`, `TEMPLATE_CONTACT_ADDRESS`, `TEMPLATE_SECURITY_ADDRESS`, `TEMPLATE_LOGO_URL` | `auth-email-templates/gen.py` | The name, addresses and optional logo written into the Supabase email templates (`auth-email-templates/README.md`). |
