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
| `dev` | Your own machine only. No sign-in service at all. |

When `AUTH_PROVIDER` is not set, the API chooses:
`supabase` when `SUPABASE_URL` or `SUPABASE_JWT_SECRET` is set, otherwise
`dev` when `AUTH_DEV_MODE=1` and `APP_ENV=development`.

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

## Development

The development provider requires both `AUTH_DEV_MODE=1` and `APP_ENV=development`,
including when `AUTH_PROVIDER=dev` is explicit. Leaving `APP_ENV` unset stops startup.
Both `DATABASE_URL` and any configured `MASTER_READ_URL` must use SQLite.
Leave the Supabase settings unset. Use this provider only on your own machine.

A request acts as an existing account by sending its address in `X-Dev-User-Email`.
New accounts get a temporary password shown on screen and no mail is sent.

## Outside identity providers

Some sign-in services let a person sign in through another company's account
(Google, Microsoft, a SAML single sign-on). The API refuses those tokens: a
token whose sign-in methods include `oauth`, `id_token` or `sso/saml` is
answered 403 `provider_sign_in_refused` before any account is looked up. The
refusal sits in the provider interface, so it holds for every provider.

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

A generic OpenID Connect provider would plug in here. It would also need a
rule for linking an outside identity to an existing account, which the API
does not have yet; until it does, outside identity tokens stay refused.

`tests/test_auth_provider.py` covers the selection, the refusals and the
identity a provider returns.
