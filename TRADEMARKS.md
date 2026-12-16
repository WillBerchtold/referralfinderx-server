# The ReferralFinderX name and logo

The code in this repository is licensed under the Apache License 2.0. The license covers the code. It does not cover the name "ReferralFinderX" or the ReferralFinderX logo (section 6 of the license says the same).

This page is a plain statement of how the name and logo may be used. It is not legal advice.

## What you may do

- Run, change and share the code under the Apache License 2.0.
- Say truthfully that your deployment or product is "based on ReferralFinderX" or "built from the ReferralFinderX source code".
- Use the name in a sentence that refers to this project, for example in an article, a talk or a comparison.

## What you may not do

- Offer a hosted service, an app or a product to other people under the name ReferralFinderX or with its logo. Use your own name and your own logo.
- Suggest that the ReferralFinderX project or its author made, endorses, supports or certifies your deployment.
- Use a name or logo so close to ReferralFinderX that people could confuse the two.

## Putting your own name and logo on the API

- **Name:** set `APP_NAME` on the server (see `.env.example` and [docs/configuration.md](docs/configuration.md)). It changes the subject and text of every mail the API sends and the title of its API pages. It follows the same rule as the web app's `VITE_APP_NAME`, so set both to the same value. The Supabase email templates take the same setting when you regenerate them (`auth-email-templates/README.md`).
- **Logo:** the API ships no logo. Mail shows the name as text. To show your own logo in mail, set `MAIL_LOGO_URL` to the https address of an image you host; for the Supabase templates, set `TEMPLATE_LOGO_URL` when you regenerate them.

The companion web app ([referralfinderx-app](https://github.com/WillBerchtold/referralfinderx-app)) has its own name setting and logo files; its own TRADEMARKS.md lists them.

## Questions

If you are unsure whether a use is fine, ask before you use it: open an issue in this repository.
