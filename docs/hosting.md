# Hosting

How to run the API for real people when you put the pieces together yourself. `docs/install.md` gets it running;
`docs/configuration.md` lists every setting. This page covers what a server needs on top of that.
`docs/set-up-your-clinic.md` does all of it with one command (`./setup install`), with these settings already made.

## The pieces

| Piece | What it is |
|---|---|
| The API | This repository: one Python process (or several) behind a TLS proxy. |
| Postgres | Holds every organization's directory, accounts and logs. PostgreSQL 17 is the version the tests run on. |
| A sign-in provider | Proves who is calling: Supabase Auth, or the clinic's own identity system over OpenID Connect such as Microsoft Entra ID (`docs/auth-providers.md`, `docs/sign-in-with-microsoft-entra.md`). |
| A mail service | Optional. Sends invites, password-reset links and account notices (`docs/mail.md`). |
| The web app | The screens people use, built and served as static files from its own repository, [referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app). |

## Settings for a production server

Set at least these (`docs/configuration.md` has the rest):

| Setting | Why |
|---|---|
| `APP_ENV=production` | Keeps the development sign-in from starting, sends Turnstile test secrets to Cloudflare like any other secret, and drops the local dev server from the allowed browser origins. |
| `DATABASE_URL` | Your Postgres database. |
| `AUTH_PROVIDER=supabase`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, or `AUTH_PROVIDER=oidc` and the `OIDC_` settings | Sign-in and account work. Leave `AUTH_DEV_MODE` unset. |
| `FRONTEND_URL` | The web app's address: setup and recovery links point there, and it is allowed as a browser origin. Add it to the sign-in provider's allowed redirect addresses. |
| `CORS_ORIGINS` | Any other origin that calls the API from a browser. Never list a host name you do not own. |
| `API_ALLOWED_HOSTS` | The API's public host name, so the platform's own address for the service is not a way around your proxy or CDN. |
| `TRUSTED_PROXY_HOPS`, `TRUSTED_PROXY_PEERS`, `TRUSTED_PROXY_RANGES` | So the API reads the visitor's real address: the real number of your own proxies, `0` when there is none (below). |
| `MAIL_BACKEND`, `MAIL_FROM`, `MAIL_REPLY_TO` and the backend's own settings | Mail that reaches people, from an address you own. |
| `TURNSTILE_SECRET_KEY` | The "Forgot password" form stays off until it is set. |
| `APP_NAME` | Your own product name, if anyone outside your organization will use it (`TRADEMARKS.md`). |

Keep secrets (`SUPABASE_SERVICE_ROLE_KEY`, `SMTP_PASSWORD`, `CLOUDFLARE_EMAIL_TOKEN`, the database password,
`TURNSTILE_SECRET_KEY`) in your host's secret store, never in the repository.

### The service-role key

The API uses `SUPABASE_SERVICE_ROLE_KEY` only for the sign-in service's own account calls: adding people, setup
and recovery links, clearing second factors, and ending a caller's own sessions. It never reads or writes directory
data through the project's REST endpoint; it reaches the database through `DATABASE_URL` alone.

If `DATABASE_URL` is the database of the same Supabase project, that key is also full access to every clinic's data
through the project's REST endpoint, because the service role is not held back by the schema's row-level security.
Treat it like the database password. For the least access:

- Sign people in with one Supabase project and keep the database in another project, or on another Postgres host.
  Then the key opens accounts, not directory data.
- If both stay in one project and the project lets you turn off its REST data endpoint, turn it off. The API does
  not use it.
- Give the key only to the API and to whoever runs `python -m app.admin`. The web app never needs it.

## Starting and health checks

1. Run `python -m app.admin db upgrade` before starting a new version. The API refuses to start unless the
   database is at exactly the schema revision its code expects, and it never changes the schema itself.
2. Start it as ONE worker process, for example `uvicorn app.main:app --no-proxy-headers --host 0.0.0.0 --port 8000`
   (no `--workers` option, one instance). See [One worker process](#one-worker-process).
3. Point your host's health check at `GET /health`. It answers `{"status": "ok"}`, needs no sign-in, and is never
   refused by the host-name check or the in-flight cap.

Under load the API answers 503 with `Retry-After: 1` rather than queueing without limit (`MAX_REQUESTS_IN_FLIGHT`,
`DB_POOL_TIMEOUT`), and 429 when one caller or one address goes over its rate limit.

### One worker process

The server must run as one worker process: one uvicorn process with no `--workers` option, and one instance of it.
The rate limiter keeps its counts in that process's memory (`app/rate_limiter.py`), and so do the "Forgot password"
daily cap and the count of requests in flight. A second process keeps a second set of counts, so every limit a
caller meets is multiplied by the number of processes, and a probe's refused requests are split between them and may
never add up to an alert. A restart starts the counts again. The image (`Dockerfile`) and `./setup` run one process.

To serve more, give that one process more CPU and memory; `MAX_REQUESTS_IN_FLIGHT` and the database pool settings
(`docs/configuration.md`) scale with it. Several processes are not supported. If you run them anyway, divide the
`RATE_LIMIT_*` and `SELF_SERVICE_RESET_DAILY_CAP` settings by the number of processes, and add a per-address limit at
your proxy for the two public routes, `POST /sign-in-address` and `POST /auth/forgot-password`, whose own limits are
fixed.

## Proxies and the visitor's address

The visitor's address goes into rate limits, session rows and sign-in alerts, so the API must read it from the
right place. Terminate TLS at a proxy you control, and have it append the address it saw to `X-Forwarded-For`.

- Start uvicorn with `--no-proxy-headers` so the API sees the original socket peer.
  By default `TRUSTED_PROXY_HOPS=0` ignores `X-Forwarded-For` and uses that peer.
- For one local reverse proxy, set `TRUSTED_PROXY_HOPS=1` and `TRUSTED_PROXY_PEERS=127.0.0.1`.
  For multiple proxies set the exact count and list their IPs or narrow CIDRs, separated by commas.
  Each must append to a single header. The API checks each sender against that list from right to left,
  starting with the socket peer. Missing, duplicate, malformed or untrusted chains fall back to the peer.
  Restrict access to your proxies and set `API_ALLOWED_HOSTS`.
- If a CDN sits in front and sends the visitor's address in `CF-Connecting-IP`, list the CDN's published address
  ranges in `TRUSTED_PROXY_RANGES`. The header is believed only when the request reached your proxy from one of
  those ranges (with `TRUSTED_PROXY_HOPS=0`, when the connection itself comes from one of them).

## Postgres

- **Schema.** `python -m app.admin db upgrade` builds and changes it; nothing else does. Every revision runs in one
  transaction, so a failure leaves the database as it was.
- **The role.** The API connects as the role that owns the tables. The schema turns on row-level security on every
  table with no policies, and revokes table access from the `anon` and `authenticated` roles when they exist (they
  do on a Supabase project), so a client that reaches the database with those roles, such as a project's REST
  endpoint, reads and writes nothing. Tenant separation itself is in the API's code (`docs/data-model.md`).
- **Connections.** Each process keeps up to `DB_POOL_SIZE` plus `DB_MAX_OVERFLOW` connections (15 by default). The
  total across processes must fit under the database's connection limit, or its pooler's.
- **Time limits.** Each connection sets a 120-second statement timeout and a 60-second limit on an idle
  transaction, so a stalled request fails instead of holding a connection.

## Mail

The default backend, `log`, delivers nothing. Until you set up a real one, the app shows each setup link to the
Master who made the account, to pass on by hand. For SMTP, the connection must be encrypted (STARTTLS or TLS),
except to a relay on the same machine. See `docs/mail.md`.

`MAIL_FROM` must be an address on a domain your mail service lets you send from, with SPF and DKIM set up for it.
`MAIL_REPLY_TO` should reach a person.

## Scheduled work

- **Closing days.** The API closes each office on its approved closing day, in an hourly pass inside the process.
  Leave `SCHEDULED_CLOSURES` unset. Several processes running it at once is safe.
- **Offices on the map.** Once a Master turns the map on, the API places the clinic's offices from their street
  addresses in a pass inside the process, every 15 seconds (docs/map.md). The API needs to reach
  `geocoding.geo.census.gov` over HTTPS. Set `ADDRESS_LOOKUPS=0` on a system that may not send addresses out.
- **The patient-information sweep.** Run `python phi_sweep.py --apply` once a day from your scheduler, with the
  same `DATABASE_URL`. It clears stored text that looks like patient information
  (`docs/patient-information.md`). Without `--apply` it only counts.
- **A directory source.** If you use one, run `python -m app.admin source sync --org <slug> --apply` for each
  organization as often as you want its suggestions (`docs/directory-source.md`).

## Backups

The directory, the accounts and the logs all live in the Postgres database. Back it up with your database host's
backups or `pg_dump`, keep the copies somewhere the API's own credentials cannot delete, and test a restore before
you depend on it. A dump holds every organization's data: treat it like the database. `docs/upgrade-and-backup.md`
has the steps.

## What your organization must decide for itself

The code cannot make these choices for you.

- **No patient information, ever.** The directory is about offices, not patients. The API refuses text that looks
  like patient information and a daily sweep clears what gets through, but no check catches everything
  (`docs/patient-information.md`). Train your staff, and decide what you will do if it happens.
- **Who may sign in.** Decide who gets an account, at which role (Lite, Basic, Advanced, Master), and who removes
  accounts when people leave. Keep the number of Masters small. Decide who on your side may run
  `python -m app.admin recover` (`docs/locked-out.md`).
- **Your sign-in settings.** In the sign-in provider: turn off public sign-ups, require second factors
  (`MFA_ENFORCED=1` here as well), and set password and session rules that match your organization's policy.
- **Backups**, as above.
- **Where it runs and who can reach it.** Decide whether the API should be reachable from the internet or only
  from your network, and who looks after the servers, updates and certificates.
- **Updates.** Decide who watches this repository for fixes, and who applies them (`docs/upgrade-and-backup.md`).
- **Your own data.** No real directory data comes with this repository. The sample data is invented. Your team
  builds and keeps its own directory, and is responsible for checking it.
- **Your name and logo** if anyone outside your organization will use it (`TRADEMARKS.md`).
- **Your own review.** If your organization requires a security review before new software goes live, do it on
  your own deployment. Nothing in this repository replaces it.
