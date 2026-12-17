# Sign in with Microsoft Entra

A clinic that has Microsoft Entra ID can sign its staff in with their work
accounts. Supabase is then not needed at all: the installation is one Postgres
database, the API, the web app's files, and the clinic's own Entra tenant.

The API keeps no passwords in this mode. Entra checks the password and the
second step; the API checks every access token Entra issues for it, and
applies its own rules (roles, disabled accounts, sessions) as it does with any
provider.

> **Status.** This mode is built and tested against a local fake issuer that
> issues tokens shaped like Entra's. It has not yet been tested against a real
> Entra tenant. The checklist at the end of this page is what a first real
> tenant must confirm.

## How it works

- The web app signs a person in with the authorization code flow and PKCE, as
  a single-page application with no client secret.
- It asks Entra for an **access token for this API** and sends it with every
  request. The API accepts only that: signed by your tenant's published keys,
  issued by your tenant, for this API, carrying this API's scope, requested by
  this web app, for a person in your tenant, current, and showing the second
  step. An ID token, a token for Microsoft Graph or another API, an app-only
  token and a guest's token are all refused.
- **Who gets in:** only a person a Master added. A Master adds the person with
  their work address and gets a single-use **setup link**. The person opens it,
  signs in with Microsoft at that same address, and the account is linked to
  their Entra identity (tenant and object id). From then on the account is found
  by that identity alone. A matching address never links or opens an account
  by itself, and a changed address in Entra changes nothing here.

## Before you start

- A role in your tenant that can register applications (at least
  **Application Developer**, or **Cloud Application Administrator** to grant
  consent for everyone) and, for the second step, **Conditional Access
  Administrator**.
- The web app's address, for example `https://referrals.example.org`, and the
  API's address.
- Your **tenant id** (Entra admin center > **Entra ID** > **Overview** >
  **Tenant ID**).

## 1. Register the application

One registration serves as both the web app (the client) and the API (the
resource). You may use two; see "Two registrations" below.

1. Sign in to the [Microsoft Entra admin center](https://entra.microsoft.com).
2. Browse to **Entra ID** > **App registrations** > **New registration**.
3. **Name:** `ReferralFinderX`.
4. **Supported account types:** **Accounts in this organizational directory
   only (single tenant)**. Do not choose a multitenant option: the API refuses
   Entra's shared `common`, `organizations` and `consumers` endpoints at
   startup.
5. **Redirect URI:** platform **Single-page application (SPA)**, address
   `https://<web app address>/sign-in/callback`.
6. Select **Register**. Copy the **Application (client) ID**.

## 2. Authentication settings

On the registration, **Authentication**:

1. Under **Single-page application**, add a second redirect address,
   `https://<web app address>/`, used after signing out.
2. Under **Implicit grant and hybrid flows**, leave **Access tokens** and
   **ID tokens** cleared. The web app uses the code flow with PKCE only.
3. Under **Advanced settings**, leave **Allow public client flows** at **No**.
4. Do not add a client secret or certificate. The web app is a public client
   and the API never calls Entra with a secret.

## 3. Expose the API

On the registration, **Expose an API**:

1. Next to **Application ID URI**, select **Add** and accept
   `api://<application client id>`. Select **Save**.
2. Select **Add a scope**:
   - **Scope name:** `access_as_user`
   - **Who can consent:** **Admins only**
   - **Admin consent display name:** `Use ReferralFinderX`
   - **Admin consent description:** `Lets the ReferralFinderX web app call its
     API as the signed-in person.`
   - **State:** **Enabled**
3. Under **Authorized client applications**, select **Add a client
   application**, enter the same application (client) ID, and tick the
   `access_as_user` scope. (People are then not asked for consent.)

## 4. Ask for v2.0 access tokens

The API accepts only v2.0 access tokens (`ver` 2.0, issuer
`https://login.microsoftonline.com/<tenant id>/v2.0`).

1. On the registration, open **Manifest**.
2. In the `api` section, set `"requestedAccessTokenVersion": 2`.
3. Select **Save**.

## 5. Grant the permission

On the registration, **API permissions**:

1. Select **Add a permission** > **APIs my organization uses** (or **My
   APIs**) > **ReferralFinderX** > **Delegated permissions** > tick
   `access_as_user` > **Add permissions**.
2. Select **Grant admin consent for <your organization>** and confirm.

Optional, and recommended: on the registration's **Enterprise application**
(Entra ID > **Enterprise apps** > ReferralFinderX > **Properties**), set
**Assignment required?** to **Yes**, then add the people or groups who use
ReferralFinderX under **Users and groups**. Entra then refuses everyone else
before the API sees them. The API still lets in only people a Master added.

## 6. Require the second step

The API needs proof of the second step, or your word that Entra enforces it.
Choose one, and set `OIDC_SECOND_STEP` to match (step 8).

**Recommended: a Conditional Access policy** (Microsoft Entra ID P1 or
higher). In the admin center, **Entra ID** > **Conditional Access** >
**Policies** > **New policy**:

1. **Name:** `ReferralFinderX requires multifactor authentication`.
2. **Users or workload identities** > **Include:** **All users** (or the
   group who use ReferralFinderX). **Exclude:** your emergency access
   accounts only.
3. **Target resources** > **Resources** > **Include** > **Select resources** >
   **ReferralFinderX**.
4. **Grant** > **Grant access** > **Require multifactor authentication** (or
   **Require authentication strength** > **Multifactor authentication**) >
   **Select**.
5. **Enable policy:** **Report-only** first; check the sign-in logs; then
   **On**.

With the policy on, set `OIDC_SECOND_STEP=provider`. The API then also
accepts a token whose `amr` claim does not name `mfa` (for example a sign-in
whose second step Entra remembered), because you have said Entra enforces it
for this app.

**Without Conditional Access** (for example Security defaults), set
`OIDC_SECOND_STEP=token`. The API then refuses every access token whose `amr`
claim does not include `mfa` (or `ngcmfa`), and the person sees "Your
organization's sign-in did not include its second step". Microsoft documents
the `amr` claim in its access token claims reference, but also says an
application should not depend on a claim being present; test with a real
sign-in before relying on this setting.

## 7. Guests

A guest in your tenant (a person from another organization or a personal
account) is refused by default. To let guests in, set `OIDC_ALLOW_GUESTS=1`;
a Master still has to add and link each one.

## 8. The API's settings

| Setting | Value |
|---|---|
| `AUTH_PROVIDER` | `oidc` |
| `OIDC_ISSUER` | `https://login.microsoftonline.com/<tenant id>/v2.0`, with your tenant id. `common`, `organizations`, `consumers`, a domain name or the v1 issuer stop the start. |
| `OIDC_CLIENT_ID` | the application (client) ID |
| `OIDC_AUDIENCE` | the application (client) ID (a v2.0 token's `aud` is the API's client ID) |
| `OIDC_SCOPE` | `access_as_user` (the full `api://<id>/access_as_user` works too) |
| `OIDC_SECOND_STEP` | `provider` with the Conditional Access policy, else `token` |
| `FRONTEND_URL` | the web app's address; setup links open there |
| `OIDC_EMAIL_CLAIM` | optional; default `preferred_username` for Entra (the person's sign-in name, usually their work address) |
| `OIDC_ALLOW_GUESTS` | optional; `1` lets guests link |
| `OIDC_ALGORITHMS` | optional; default `RS256`. Only asymmetric algorithms are accepted. |
| `OIDC_SETUP_LINK_HOURS` | optional; how long a setup link works, 1 to 168 hours (default 72) |

Leave every `SUPABASE_*` setting and `AUTH_DEV_MODE` unset; the API refuses to
start beside them. A missing or weak setting stops the start with one
sentence saying what to fix.

The API reads your tenant's keys from
`https://login.microsoftonline.com/<tenant id>/v2.0/.well-known/openid-configuration`
and keeps them for an hour; a new key Entra publishes is picked up on the
first token that uses it. If Entra cannot be reached and no keys are held,
sign-in answers "The sign-in service could not be reached" until it can.

## 9. The web app's settings

Built into the web app's files (see the web app's `docs/hosting.md`):

| Setting | Value |
|---|---|
| `VITE_AUTH_PROVIDER` | `oidc` |
| `VITE_OIDC_ISSUER` | the same issuer as the API |
| `VITE_OIDC_CLIENT_ID` | the application (client) ID |
| `VITE_OIDC_SCOPE` | `api://<application client id>/access_as_user` |
| `VITE_OIDC_BUTTON_LABEL` | optional; `Sign in with Microsoft` is the default for Entra |

The web app's security headers then allow `https://login.microsoftonline.com`
and nothing wider.

## 10. Add the first person

On the server, after `python -m app.admin db upgrade` and
`python -m app.admin db load-reference` (`docs/first-run.md`):

```
python -m app.admin bootstrap --org eastside-health --org-name "Eastside Community Health" \
    --username pat.master --email pat@eastside.example.org
```

Read what it says, then run the same line with `--apply`, on a terminal. It
prints a single-use setup link once. Hand it to the person in person or over
a channel you trust. They open it, select **Sign in with Microsoft**, sign in
as `pat@eastside.example.org` with the second step, and are the clinic's
Master. The link works once, for that address only, for 72 hours.

## 11. Add everyone else

In the app, a Master opens **Master settings** > **Users** > **Add a user**,
enters the person's work address, and gets a setup link to hand over (or has it
mailed, when the API's mail is set up). The link is shown once. The person opens
it and signs in with Microsoft at that address; signed in as anyone else, the
link is refused. A Master's **New setup link** in a person's row replaces their
link (their Microsoft account was rebuilt, say) and signs them out everywhere.

## 12. When someone leaves

- **Disable or remove the account in ReferralFinderX.** It stops at its next
  request.
- **Disabling the person in Entra** stops new tokens. An access token Entra
  already issued keeps working until it expires: by default a random time
  between 60 and 90 minutes after it was issued (75 on average), per
  Microsoft's access token documentation. To end it at once, also disable the
  account in ReferralFinderX, and use **Revoke sessions** on the person in the
  Entra admin center.
- The web app's refresh token for a single-page application lasts at most 24
  hours, and ReferralFinderX also ends every session 12 hours after it began
  and after 60 minutes without a request.

## 13. When you are locked out

Nothing here depends on Entra being right about ReferralFinderX's roles, so
the server's admin command can always get a clinic back in
(`docs/locked-out.md`):

```
python -m app.admin recover status --org eastside-health
python -m app.admin recover setup-link --org eastside-health --username pat.master \
    --reason "Pat called the front desk line; new laptop account" --actor "Jordan Example"
```

Run the second line again with `--apply`, on a terminal. It prints a new
setup link once and signs the account out everywhere. If the only Master has
left, `promote-master` a trusted person first, then give them a setup link.

Moving an existing installation from Supabase: the accounts keep their
roles, but their links to Supabase sign in to nothing. Give each Master a
setup link with `recover setup-link`; the Masters then give everyone else a
new setup link from the app.

The second step itself (a lost phone) is reset in Entra, not here.

## Two registrations

You may register the API and the web app separately. Then `OIDC_AUDIENCE` is
the API registration's client ID, `OIDC_CLIENT_ID` the web app's, the scope is
exposed on the API registration, the web app's registration is granted it,
and `requestedAccessTokenVersion` is set on the API registration. The API
refuses any token whose `azp` is not the web app's client ID.

## Other OpenID Connect systems

Any identity system can be used if it issues **JWT access tokens for this API**
(not only ID tokens) through the authorization code flow with PKCE for a public
client, with:

- an exact `iss`, published keys (`jwks_uri` in its discovery document, over
  https) and an asymmetric algorithm;
- `aud` naming this API, the scope in `scp` or `scope`, the web app's client id
  in `azp` or `client_id`;
- `exp`, `iat` and a `sid` (session id);
- the person's address in `email` (with `email_verified` not false) or the
  claim `OIDC_EMAIL_CLAIM` names;
- `amr` including `mfa`, or `OIDC_SECOND_STEP=provider` if the system itself
  requires the second step for this app.

The account is linked to the issuer and its `sub`. A system that only issues
opaque access tokens, or only ID tokens, cannot be used. Tenant and guest
checks apply to Entra only.

## What a real Entra tenant must confirm

The tests use a local fake issuer. Before relying on this mode, a first real
tenant should confirm:

- [ ] A sign-in yields a v2.0 access token with `aud` = the client ID, `azp`,
      `scp` = `access_as_user`, `tid`, `oid`, `sid`, `ver` = `2.0`, `nbf`.
- [ ] `preferred_username` holds the person's work address (or set
      `OIDC_EMAIL_CLAIM`).
- [ ] With the Conditional Access policy on, a sign-in without the second
      step is stopped by Entra; with `OIDC_SECOND_STEP=token`, `amr` holds
      `mfa` after a real second step.
- [ ] `sid` stays the same across a silent token refresh, and a new sign-in
      after signing out gets a new one.
- [ ] Signing out of ReferralFinderX ends the Entra session (the end-session
      page), so the next sign-in asks again.
- [ ] A guest's token carries `idp` (refused unless allowed).
- [ ] A disabled Entra user is refused new tokens, and the old access token
      stops at its expiry.
