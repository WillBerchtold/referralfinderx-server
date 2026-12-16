# Supabase Auth email templates

The thirteen emails Supabase Auth can send, in the same design as the
application's own invite (`app/emailer.py`). Before switching
one on, paste its body into the Supabase project's Authentication → Emails
page and set the subject from `manifest.json`.

The application sends its own invite and password-recovery emails through its
mail backend (`docs/mail.md`), so in normal operation Supabase sends none of
these. The seven security notices (password changed, email changed, phone
changed, sign-in method linked or removed, verification method added or
removed) are sent only when their "Enable notification" toggle is on.

## Files

| File | What it is |
|---|---|
| `gen.py` | Writes the thirteen `<slug>.html` files and `manifest.json` from one layout |
| `validate.py` | Checks tag balance, size under 20 KB, and that each template uses only the variables Supabase supplies to it |
| `manifest.json` | Slug, dashboard name, subject line and variables per template |
| `<slug>.html` | The body source, one per dashboard template |

```bash
APP_NAME="Example Referrals" \
TEMPLATE_CONTACT_ADDRESS=help@mail.example.org \
TEMPLATE_SECURITY_ADDRESS=security@mail.example.org \
TEMPLATE_LOGO_URL=https://mail.example.org/email-mark.png \
python3 gen.py && python3 validate.py
```

| Setting | What it sets | Default |
|---|---|---|
| `TEMPLATE_CONTACT_ADDRESS` | Where questions go; use the address `MAIL_REPLY_TO` names | `hello@example.org` |
| `TEMPLATE_SECURITY_ADDRESS` | Where the security notices send an unexpected change | `security@example.org` |
| `APP_NAME` | The product name in every subject and template; the same setting and rule as the API's (`docs/configuration.md`) | ReferralFinderX |
| `TEMPLATE_LOGO_URL` | Optional: an https address of the 32 px mark in the masthead | none: the masthead shows the name only |

The address defaults are placeholders, and the committed templates carry them.
Set your own and regenerate before you paste a template into the dashboard.
The ReferralFinderX name is not licensed with the code: a deployment that
offers the service to other people sets its own name (`TRADEMARKS.md`).

## Updating a template

1. Edit the wording in `gen.py`, regenerate, validate.
2. In the dashboard open Authentication → Emails → the template, set the
   subject from `manifest.json`, replace the body source with the file, save.
3. Commit the regenerated files.

## Rules the templates follow

- No organization is named; the invite says "you've been invited".
- Questions go to one public address (`TEMPLATE_CONTACT_ADDRESS`), never a
  personal mailbox and never a help desk.
- Colors are the design's light theme (canvas #ecede8, ink #131513, accent
  #11763c), the font is an Arial fallback
  stack, the button is one table cell with a 6 px radius, and the name is
  live text in one piece. Light only: no dark-mode block,
  no `color-scheme` meta tags.
- The invite and reset templates use the application's setup-link contract
  (`{{ .SiteURL }}/#setup_token={{ .TokenHash }}&type=invite|recovery`),
  which the web app reads; the rest use Supabase's
  `{{ .ConfirmationURL }}` and show the one-time code as well, because some
  mail clients strip buttons.
