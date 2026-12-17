# Sign-in providers

The API does not keep passwords. A sign-in provider proves who is calling,
and the API then applies its own rules: the account's role, whether it is
disabled or expired, signed-out sessions, session limits and the second
factor. Those rules are the same whichever provider is in use.

## The setting

`AUTH_PROVIDER` chooses the provider:

| Value | Use |
|---|---|
| `supabase` | Real deployments. People sign in with a Supabase project. |
| `oidc` | Real deployments. People sign in with the clinic's own identity system over OpenID Connect (Microsoft Entra ID first). No Supabase. |
| `dev` | Your own machine only. No sign-in service at all. |

When `AUTH_PROVIDER` is not set, the API chooses:
`supabase` when `SUPABASE_URL` or `SUPABASE_JWT_SECRET` is set, otherwise
`dev` when `AUTH_DEV_MODE=1` and `APP_ENV=development`. `oidc` is never
chosen for you: set `AUTH_PROVIDER=oidc`.

The API refuses to start, with one plain sentence saying what to fix, when:

- `AUTH_PROVIDER` names a provider it does not know;
- the chosen provider is missing a setting it needs;
- nothing chooses a provider at all.

The admin command (`python -m app.admin`) reads the same setting and refuses
in the same way.

## Supabase

Settings:

- `SUPABASE_URL`: the project address. Tokens are checked against the
  project's public signing keys, kept for up to one hour. After revoking a
  signing key, restart the API so it drops the old one at once.
- `SUPABASE_JWT_SECRET`: only for older projects that still sign tokens with
  a shared secret.
- `SUPABASE_SERVICE_ROLE_KEY`: needed for account work (adding people,
  setup and recovery links, clearing second factors). It stays on the server.

## OpenID Connect (`oidc`)

The clinic's own identity system signs people in; the API keeps no
passwords and needs no Supabase. One issuer per installation. The setup, with
every Microsoft Entra step, is in
[sign-in-with-microsoft-entra.md](sign-in-with-microsoft-entra.md); the same
page has a shorter part for other OpenID Connect systems.

- The API accepts only an access token issued for it: signed with one of the
  issuer's published keys and an allowed asymmetric algorithm (never `none`
  or a shared secret), the exact issuer, the exact audience, the required
  scope, requested by the web app's client id, current (`exp`, `nbf`), with a
  session id, and (Entra) from the configured tenant, as a person, not a
  guest unless `OIDC_ALLOW_GUESTS=1`. ID tokens, tokens for other APIs and
  app-only tokens are refused.
- The second step happens at the identity system. With
  `OIDC_SECOND_STEP=token` the token must show it (`amr` holds `mfa`); with
  `provider` the installation states that the identity system requires it.
  The API's own authenticator screens and routes are off in this mode.
- Accounts are linked, never matched: a Master adds a person and gets a
  single-use setup link (`OIDC_SETUP_LINK_HOURS`, default 72). The person
  opens it and signs in; if the signed-in address equals the one the Master
  entered, the account is linked to the identity's permanent id (Entra: tenant
  and object id; otherwise the issuer and `sub`). An identity links to one
  account only. A matching address alone never opens an account. Only a new
  setup link from a Master (or `recover setup-link`) changes a link. Every
  link and every refusal is written to the clinic's Logs, without tokens.
- A session is the token's `sid` with its `auth_time` (when the person last
  signed in at the identity system), so a session ended here (signed out,
  idle, 12 hours, signed in elsewhere) stays ended through renewals and single
  sign-on; the web app's next sign-in asks for a fresh one (`prompt=login`).
  A token without `auth_time` is refused. The 12 hours count from when the API
  first saw the session, and "a recent sign-in" (before an email change) is
  `auth_time`.
- No setup link for a made-up sign-in address (`<username>@users.referralfinderx.internal`,
  from a Supabase installation): a Master's new setup link, or `recover
  setup-link --email`, replaces it with the person's work address first.
- No password routes: forgot-password, password-changed and the clinic's own
  reset answer 409 `no_passwords`; a Master's "reset password" issues a new
  setup link instead. `bootstrap` and `recover setup-link` print a setup link
  on a terminal for the first Master or a locked-out one.
- A missing or weak setting stops the start: `common`, `organizations` and
  `consumers` (Entra's shared endpoints), a personal-account tenant, a
  non-https issuer (http only for `localhost` with `APP_ENV=development`), a
  symmetric algorithm, a Supabase setting or `AUTH_DEV_MODE` beside it.

`tools/fake_oidc_issuer.py` is a local issuer for trying this mode on one
machine; the tests use their own in `tests/_fake_issuer.py`.

## Development

The development provider requires both `AUTH_DEV_MODE=1` and `APP_ENV=development`,
including when `AUTH_PROVIDER=dev` is explicit. Leaving `APP_ENV` unset stops startup.
Both `DATABASE_URL` and any configured `MASTER_READ_URL` must use SQLite.
Leave the Supabase settings unset. Use this provider only on your own machine.

A request acts as an existing account by sending its address in `X-Dev-User-Email`.
New accounts get a temporary password shown on screen and no mail is sent.

## Outside identity providers

Some sign-in services let a person sign in through another company's account
(Google, Microsoft, a SAML single sign-on). Through Supabase, the API refuses
those tokens: a token whose sign-in methods include `oauth`, `id_token` or
`sso/saml` is answered 403 `provider_sign_in_refused` before any account is
looked up. The way to sign in with the clinic's own identity system is the
`oidc` provider above, which links each person by a setup link.

## Adding a provider

The interface is `AuthProvider` in `app/auth_provider/base.py`. A new
provider:

1. Subclasses `AuthProvider` and gives itself a `key`, the value
   `AUTH_PROVIDER` will take.
2. Implements `_identify`, which turns a request's credentials into an
   `Identity`: subject, address, assurance level, sign-in methods, session
   id and expiry. It answers 401 when the credentials are missing or wrong.
3. Implements the account methods the users routes and the admin command
   call: create an account, setup and recovery links, clear second factors,
   look up, delete. Each one's contract is in its docstring in `base.py`.
4. Is added to `PROVIDERS` in `app/auth_provider/select.py`, with a check for
   the settings it needs.

A provider that signs people in elsewhere and links them by setup link sets
`uses_setup_links` (see `OidcProvider` in `app/auth_provider/oidc.py`).

`tests/test_auth_provider.py` covers the selection, the refusals and the
identity a provider returns.
