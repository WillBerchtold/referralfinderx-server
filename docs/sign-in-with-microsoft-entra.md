# Sign in with Microsoft Entra

A clinic that has Microsoft Entra ID can sign its staff in with their work
accounts. Supabase is then not needed at all: the installation is one Postgres
database, the API, the web app's files, and the clinic's own Entra tenant.

The API keeps no passwords in this mode. Entra checks the password and the
second step; the API checks every access token Entra issues for it, and
applies its own rules (roles, disabled accounts, sessions) as it does with any
provider.

> **Status.** The automated tests use a local stand-in for Entra. In December
> 2026 this was also tried by hand with one real tenant; no clinic has used it
> yet. [The checklist at the end](#what-a-real-entra-tenant-must-confirm) says
> what held there and what is still to confirm in yours.

With `./setup install`, do parts 1 to 7, read
[Before you hand out links](#before-you-hand-out-links), and run it: it does
parts 8 to 10.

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
- The address people will open, for example `https://referrals.example.org`.
- Your **tenant id** (Entra admin center > **Entra ID** > **Overview** >
  **Tenant ID**).

## 1. Register the API

Two registrations, one for the API (the resource) and one for the web app (the
client), is Microsoft's documented pattern for a single-page app calling its
own web API. One registration asking Entra for a token for its own `api://`
scope can be refused (`AADSTS90009`), so this page uses two.

1. Sign in to the [Microsoft Entra admin center](https://entra.microsoft.com).
2. Browse to **Entra ID** > **App registrations** > **New registration**.
3. **Name:** `ReferralFinderX API`.
4. **Supported account types:** **Accounts in this organizational directory
   only (single tenant)**. Do not choose a multitenant option: the API refuses
   Entra's shared `common`, `organizations` and `consumers` endpoints at
   startup.
5. **Redirect URI:** leave it empty. The API never signs anyone in itself.
6. Select **Register**. On the **Overview** screen, copy the **Application
   (client) ID**. This is the **API id**.

## 2. Expose the API's scope

On the API registration, **Manage** > **Expose an API**:

1. Next to **Application ID URI**, select **Add**, accept
   `api://<API id>`, and select **Save**.
2. Select **Add a scope**:
   - **Scope name:** `access_as_user`
   - **Who can consent:** **Admins only**
   - **Admin consent display name:** `Use ReferralFinderX`
   - **Admin consent description:** `Lets the ReferralFinderX web app call its
     API as the signed-in person.`
   - **State:** **Enabled**
   - Select **Add scope**.

## 3. Ask for v2.0 access tokens with `auth_time` and `amr`

Still on the API registration (access tokens belong to the API, so both
settings go here, not on the web app):

1. **Manage** > **Manifest**. In the `api` section set
   `"requestedAccessTokenVersion": 2`, then **Save**. The API accepts only
   v2.0 access tokens (`ver` 2.0, issuer
   `https://login.microsoftonline.com/<tenant id>/v2.0`).
2. **Manage** > **Token configuration** > **Add optional claim**. Token type
   **Access**, tick **auth_time**, select **Add**.
3. Back in **Manage** > **Manifest**, find `optionalClaims` and add `amr` to
   its `accessToken` list, beside `auth_time`, then **Save**:

   ```json
   {"name": "amr", "essential": false, "additionalProperties": [], "source": null},
   ```

   The **Add optional claim** list does not offer `amr`, so it has to be added
   here. **Token configuration** then shows it with a warning mark ("If STS
   does not support this claim, it will not be returned in the token"); Entra
   does send it.

`amr` says how the person signed in, and holds `mfa` after a second step. Entra
leaves it out of v2.0 access tokens unless the API asks for it, and
`OIDC_SECOND_STEP=token` (step 6) refuses every token without it.

`auth_time` is when the person last proved who they are at Entra. The API
needs it to tell a new sign-in from a renewal of an old one: a session that
ended in ReferralFinderX (signed out, an hour untouched, 12 hours, a sign-in
on another computer) stays ended, and the next sign-in asks Entra for a fresh
one. Without it, every sign-in is refused with "Your organization's sign-in
did not say when you signed in", naming this step.

## 4. Register the web app

1. **Entra ID** > **App registrations** > **New registration**.
2. **Name:** `ReferralFinderX`. **Supported account types:** single tenant, as
   in step 1.
3. **Redirect URI:** platform **Single-page application (SPA)**, address
   `https://<web app address>/sign-in/callback`.
4. Select **Register**. On the **Overview** screen, copy the **Application
   (client) ID**. This is the **web app id**.
5. **Manage** > **Authentication**:
   - On the **Redirect URI configuration** tab, select **Edit** beside
     **Single-page application** and add a second redirect address,
     `https://<web app address>/`, used after signing out. Select
     **Configure**.
   - On the **Settings** tab, leave **Access tokens** and **ID tokens**
     cleared under **Implicit grant and hybrid flows**. The web app uses the
     code flow with PKCE only.
   - On the same tab, leave **Allow public client flows** at **Disabled**.
6. Add no client secret or certificate. The web app is a public client and
   the API never calls Entra with a secret.

## 5. Let the web app use the API

1. On the **web app** registration, **Manage** > **API permissions** > **Add a
   permission** > **APIs my organization uses** > **ReferralFinderX API** >
   **Delegated permissions** > tick `access_as_user` > **Add permissions**.
2. Entra adds one permission of its own to every new registration, Microsoft
   Graph's `User.Read`. ReferralFinderX does not use it: open its **...** menu
   and select **Remove permission**, so that consent covers `access_as_user`
   only.
3. Select **Grant admin consent for <your organization>** and confirm.
4. Optional: on the **API** registration, **Expose an API** > **Authorized
   client applications** > **Add a client application**, enter the web app id
   and tick `access_as_user`.

Recommended: **Entra ID** > **Enterprise apps** > **ReferralFinderX** (the web
app) > **Properties**, set **Assignment required?** to **Yes**, then add the
people or groups who use ReferralFinderX under **Users and groups**. Entra
then refuses everyone else before the API sees them. The API still lets in
only people a Master added.

## 6. Require the second step

The API needs proof of the second step in each token, or your word that Entra
enforces it. Choose one, and set `OIDC_SECOND_STEP` to match (step 8).

**Recommended: a Conditional Access policy** (Microsoft Entra ID P1 or
higher), `OIDC_SECOND_STEP=provider`. **Entra ID** > **Conditional Access** >
**Policies** > **New policy**:

1. **Name:** `ReferralFinderX requires multifactor authentication`.
2. **Users or workload identities** > **Include:** **All users**, or a group
   that holds **every person a Master will add, Masters included**.
3. **Target resources** > **Resources** > **Include** > **Select resources** >
   **ReferralFinderX API** (the API registration: the policy applies when a
   token for it is issued).
4. **Grant** > **Grant access** > **Require multifactor authentication** (or
   **Require authentication strength** > **Multifactor authentication**) >
   **Select**.
5. **Enable policy:** **Report-only** first; check the sign-in logs; then
   **On**.

Use `provider` only while an enabled policy covers every person who can sign
in to ReferralFinderX. Your emergency access (break-glass) accounts are
normally excluded from such policies; never add one to ReferralFinderX, so no
one signs in here without the second step.

**Without Conditional Access** (for example Security defaults),
`OIDC_SECOND_STEP=token`: the API refuses every access token whose `amr` claim
does not include `mfa` (or `ngcmfa`), and the person sees "Your
organization's sign-in did not include its second step". `amr` arrives only if
the API registration asks for it (step 3, the manifest). Microsoft also says an
application should not depend on a claim being present, so prove it before you
hand out links: sign in once with a real second step (step 10) and check that
you get in. If you are refused with that sentence after a real second step,
check step 3 first; if `amr` still does not arrive, use a Conditional Access
policy and `provider` instead.

## 7. Guests

A guest in your tenant (a person from another organization or a personal
account) is refused by default. To let guests in, set `OIDC_ALLOW_GUESTS=1`
(on a `./setup` server, in `site/api.env`, then run `./setup install`); a
Master still has to add and link each one.

## Before you hand out links

A setup link works only when the address Entra sends equals the address
entered in ReferralFinderX. Entra sends the person's sign-in name, the **User
principal name** in **Entra ID** > **Users**. If it differs from their mail
address (`p.master@eastside.onmicrosoft.com` against
`pat@eastside.example.org`), either enter the sign-in name, or have Entra send
the mail address:

1. On the ReferralFinderX API registration, open **Token configuration** >
   **Add optional claim** > **Access** and choose `email`. Tick **Turn on the
   Microsoft Graph email permission**, then **Add**. The address sent is the one
   in **Users** > the person > **Properties** > **Contact information** >
   **Email**. If Entra sends none for a person, their setup link is refused as
   if they had signed in with a different account.
2. Answer `email` when `./setup install` asks for the claim, or later with
   `./setup change`. (By hand: `OIDC_EMAIL_CLAIM=email`.)

## 8. The API's settings

| Setting | Value |
|---|---|
| `AUTH_PROVIDER` | `oidc` |
| `OIDC_ISSUER` | `https://login.microsoftonline.com/<tenant id>/v2.0`, with your tenant id (**Entra ID** > **Overview** > **Tenant ID**). `common`, `organizations`, `consumers`, a domain name or the v1 issuer stop the start. |
| `OIDC_CLIENT_ID` | the **web app id** (step 4) |
| `OIDC_AUDIENCE` | the **API id** (step 1): a v2.0 token's `aud` is the API's application (client) ID |
| `OIDC_SCOPE` | `access_as_user` (the full `api://<API id>/access_as_user` works too) |
| `OIDC_SECOND_STEP` | `provider` with the Conditional Access policy, else `token` (step 6) |
| `FRONTEND_URL` | the web app's address; setup links open there |
| `OIDC_EMAIL_CLAIM` | optional; default `preferred_username` for Entra (the person's sign-in name). See "Before you hand out links" above. |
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
| `VITE_OIDC_CLIENT_ID` | the **web app id** (step 4) |
| `VITE_OIDC_SCOPE` | `api://<API id>/access_as_user` |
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
Master. The link works once, for that address only, for 72 hours. A setup
link always asks Microsoft for a fresh sign-in, even when the person is
already signed in to Microsoft 365 in that browser.

## 11. Add everyone else

In the app, a Master opens **Master settings** > **Users** > **Add a user**,
enters the person's work address, chooses their access level and team (make a
team first, in the **Teams** tab), and gets a setup link to hand over (or has
it mailed, when the API's mail is set up). The link is shown once. The person opens
it and signs in with Microsoft at that address; signed in as anyone else, the
link is refused. A Master's **New setup link** in a person's row replaces their
link (their Microsoft account was rebuilt, say) and signs them out everywhere.
It takes a work address too, which replaces the account's sign-in address:
use it for an account that came from a Supabase installation, whose sign-in
address is a made-up `<username>@users.referralfinderx.internal` that no
Microsoft account holds. No link is issued for a made-up address.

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
  and after 60 minutes without a request. After any of these, the next sign-in
  asks Microsoft for a fresh sign-in (`prompt=login`) once; it does not sign
  the person out of the rest of Microsoft 365. **Sign out** in
  ReferralFinderX does: it ends the session here and opens Entra's sign-out
  page.

## 13. When you are locked out

Whoever runs the server can always get a clinic back in: see
[locked-out.md](locked-out.md). The second step itself (a lost phone) is reset
in Entra.

Moving an existing installation from Supabase: the accounts keep their
roles, but their links to Supabase sign in to nothing, and accounts that
signed in with a username hold a made-up sign-in address. Give each Master a
setup link with `recover setup-link --email <their work address>`; the
Masters then give everyone else a **New setup link** from the app, with each
person's work address.

## Other OpenID Connect systems

Any identity system can be used if it issues **JWT access tokens for this API**
(not only ID tokens) through the authorization code flow with PKCE for a public
client, with:

- an exact `iss`, published keys (`jwks_uri` in its discovery document, over
  https) and an asymmetric algorithm;
- `aud` naming this API, the scope in `scp` or `scope`, the web app's client id
  in `azp` or `client_id`;
- `exp`, `iat`, a `sid` (session id) and `auth_time` (when the person last
  signed in there; `prompt=login` must give a new one);
- the person's address in `email` (with `email_verified` not false) or the
  claim `OIDC_EMAIL_CLAIM` names;
- `amr` including `mfa`, or `OIDC_SECOND_STEP=provider` if the system itself
  requires the second step for this app.

The account is linked to the issuer and its `sub`. A system that only issues
opaque access tokens, or only ID tokens, cannot be used. Tenant and guest
checks apply to Entra only.

## Try it on one computer first

Before you put it on a server, the web app, the API and a local database can
run on one computer against your real tenant. Entra accepts plain
`http://localhost` redirect addresses for single-page apps.

1. Add `http://localhost:5173/sign-in/callback` and `http://localhost:5173/`
   as redirect addresses on the web app registration (step 4).
2. Start the API from this repository with a local Postgres database (a
   SQLite file can lock up under the web app's side-by-side requests):

   ```
   createdb rfx_try
   export DATABASE_URL=postgresql://localhost/rfx_try APP_ENV=development FRONTEND_URL=http://localhost:5173
   export AUTH_PROVIDER=oidc OIDC_ISSUER=https://login.microsoftonline.com/<tenant id>/v2.0
   export OIDC_CLIENT_ID=<web app id> OIDC_AUDIENCE=<API id> OIDC_SCOPE=access_as_user
   export OIDC_SECOND_STEP=provider   # or token; see step 6
   python -m app.admin db upgrade && python -m app.admin db load-reference
   python -m app.admin bootstrap --org try-clinic --org-name "Try Clinic" \
       --username me --email <your work address> --apply
   uvicorn app.main:app --port 8000
   ```

3. Start the web app from its repository:

   ```
   VITE_AUTH_PROVIDER=oidc VITE_OIDC_ISSUER=https://login.microsoftonline.com/<tenant id>/v2.0 \
   VITE_OIDC_CLIENT_ID=<web app id> VITE_OIDC_SCOPE=api://<API id>/access_as_user \
   VITE_API_URL=http://localhost:8000 npm run dev
   ```

4. Open the setup link `bootstrap` printed, sign in, and work through the
   checklist below. Drop the `rfx_try` database when you are done, and remove the two
   `localhost` redirect addresses.

Without a tenant, `tools/fake_oidc_issuer.py` stands in for Entra in the same
shape (`OIDC_ISSUER=http://localhost:9400`, `OIDC_CLIENT_ID=rfx-web`,
`OIDC_AUDIENCE=rfx-api`, `OIDC_SECOND_STEP=token`, and the same values in the
web app); see the top of that file.

## What a real Entra tenant must confirm

The ticked lines held in the one real tenant tried by hand (Entra ID,
`OIDC_SECOND_STEP=token`, a passkey, one computer). The others have not been
tried with a real tenant yet. Check all of them in yours before you rely on it.

- [x] A sign-in yields a v2.0 access token with `aud` = the API id, `azp` =
      the web app id, `scp` = `access_as_user`, `tid`, `oid`, `sid`,
      `ver` = `2.0`, `nbf`.
- [x] `auth_time` is in that access token; it stays the same after a silent
      renewal; and it is newer after a sign-in the app started with
      `prompt=login` (an ended session, or a setup link).
- [x] `preferred_username` holds the person's work address (if not, see
      "Before you hand out links" above).
- [x] With `OIDC_SECOND_STEP=token`, `amr` holds `mfa` after a real second
      step, and a token without it is refused.
- [ ] With the Conditional Access policy on, a sign-in without the second
      step is stopped by Entra.
- [x] Two tabs of one browser share one session; neither signs the other out.
- [x] `sid` stays the same across a silent renewal and a later single
      sign-on, and a sign-in after Entra's sign-out page gets a new one.
- [ ] After **Sign out**, a request with the old token is refused.
- [x] **Sign out** in ReferralFinderX ends the session here and reaches
      Entra's sign-out page. (Entra
      may still sign the person in again without a password if another
      Microsoft session remains; that is Entra's choice, not a failure.)
- [ ] After an idle hour, the next sign-in shows Entra's sign-in screen once
      and then works, without signing the person out of other Microsoft 365
      apps.
- [ ] A guest's token carries `idp` (refused unless allowed).
- [ ] A disabled Entra user is refused new tokens, and the old access token
      stops at its expiry.
