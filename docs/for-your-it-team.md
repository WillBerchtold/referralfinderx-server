# For your IT team

One page of answers for IT and compliance. ReferralFinderX is a directory of the offices a clinic refers patients to:
names, addresses, phone and fax numbers, specialties and insurance. It is free, open source software (Apache 2.0) that
you run on your own server. Nobody hosts it for you, and it was first released in December 2026.

**Look first:** the [map demo](https://referralfinderx.com/map/) has invented offices and needs nothing installed.

| Question | Answer |
|---|---|
| What does it cost? | The software is free. A rented server that fits is about $12 to $24 a month ([choices](options.md#a-server)). If your clinic has no sign-in system, you need one too ([choices and cost](options.md#a-sign-in-system)). |
| What server? | Linux with Docker, 2 GB of memory, 2 processors, 10 GB of disk plus room for the street map. Tested on Ubuntu 24.04. |
| What else? | A name in your DNS, ports 80 and 443 open from the internet (it gets its own HTTPS certificate), and Microsoft Entra ID or another OpenID Connect sign-in system. |
| Can it sit behind a VPN? | Not with the one-command setup, because the certificate needs the internet. Without signing in, a visitor can reach only the sign-in page, the street map file, and the first person's work address, shown as the one to write to. [By hand](hosting.md), you choose. |
| How long does it take? | About an hour: registering it in your sign-in system, then one command that runs 10 to 20 minutes ([the guide](set-up-your-clinic.md)). |

## Privacy

**It is not for patient information.** It has no field for a patient, and your staff must not type patient information
into it. A check when someone saves, and again once a day, catches some of what looks like it. That is a safety net, not
a guarantee: most names, for example, pass unnoticed ([what it catches](patient-information.md)).

**What leaves your server:**

- **The street addresses of the offices in your list**, to the U.S. Census Bureau, only after a Master turns the map
  on. No office or doctor names. To forbid it, put `ADDRESS_LOOKUPS=0` in `site/api.env` and run
  `./setup install`.
- **Sign-in traffic** to your own sign-in system, and **mail** to your own mail service if you set one up.
- **Downloads:** the software (GitHub, Docker Hub, PyPI, npm) when you install or update, the street map (Protomaps)
  when you fetch it, and the certificate (Let's Encrypt).

There is no tracking, and nothing is sent to the people who make ReferralFinderX.

## Accounts

- Only people a Master adds can sign in, with their work account. No passwords are kept here.
- Your sign-in system asks for the second step. ReferralFinderX checks that it was done only if you told the setup that
  your system does not itself require it.
- There are four levels: Lite, Basic, Advanced and Master. The Logs show who changed what.
- When someone leaves, a Master disables or removes them, which works at their next request. Do this as well as
  closing their work account. Sessions end after 60 minutes unused, or 12 hours.

## Running it

- **Backups:** `./setup backup`, run nightly by a cron line you add, keeps the newest 14 on the server. Copy them
  elsewhere, and protect them: they are not encrypted. `./setup restore` puts one back.
- **Updates:** `./setup update` takes a backup, then moves to the newest release. Nothing updates by itself. Watch the
  releases on GitHub.
- **Monitoring:** nothing tells you by itself that the server is down. Point your monitor at
  `https://<your address>/api/health`. That does not check the database; `./setup status` does.
- **Your data:** take the offices out as a spreadsheet, or everything as a PostgreSQL dump, at any time
  ([how](upgrade-and-backup.md#taking-the-data-out)).
- **If the project ends:** your copy keeps running, and the license lets you or anyone else keep changing it. Fixes
  would stop, so plan to take your data out.

## Help

There is no support contract and no promised reply. Ask a question at the address on
[referralfinderx.com](https://referralfinderx.com) or in the repository's
[issues](https://github.com/WillBerchtold/referralfinderx-server/issues), which are public. Report a security problem
privately ([SECURITY.md](../SECURITY.md)). Never send patient information.
