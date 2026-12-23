# Set up ReferralFinderX for your clinic

This page is for the person who looks after a clinic's computers. It takes you from nothing to a working
ReferralFinderX on your own server, with one command that asks plain questions. Nobody hosts it for you: the copy
you install is yours, on your server, and its data stays there. Costs, privacy, backups and who to write to are on
one page to hand around: [For your IT team](for-your-it-team.md).

## What it is, and what it is not

ReferralFinderX is a directory of the medical offices your referral team sends patients to: fax and phone numbers,
specialties, insurance accepted, ages seen, and whether an office is taking new patients. The people who use it
keep it current, by suggesting changes that a reviewer approves.

- **It is not for patient information.** It is about offices, not patients. Tell your staff before they start that
  they must not type patient information into it. A check refuses some of it, as a safety net and not a guarantee
  ([patient-information.md](patient-information.md)).
- **It keeps no passwords.** People sign in with the clinic's own sign-in system, with its second step.
- **It comes with no directory data.** You load your own list of offices on the first day.

## Try it first (optional)

On any computer with Docker 28 or newer, a trial runs with invented offices and nothing to sign up for. (Older
Docker versions can let other computers on the same network reach ports meant for this computer only; the trial
checks and stops if Docker is older.)

```sh
git clone https://github.com/WillBerchtold/referralfinderx-server.git
cd referralfinderx-server
./setup try
```

It asks nothing, builds for 5 to 15 minutes, and ends with a setup link. Open it in a browser on the same
computer, choose **Sign in** beside Pat Master on the trial's sign-in page (invented people, no password), and look
around at <http://localhost:8484>. The map has streets around Milwaukee only. The trial must never hold real data.
End it, and delete everything it made (its data and its own images), with `./setup try --stop`.

## What you need

| | What | Cost |
|---|---|---|
| A server | Linux with 2 GB of memory and 2 processors, the smallest machine this was proven on; 10 GB of free disk for the program and its data, plus twice the size of the map's streets (32 MB to 1.5 GB a state). Tested on Ubuntu 24.04. | $12 to $24 a month for the cloud plans that meet the minimum (€17.99 at Hetzner), or a machine you already have ([options.md](options.md#a-server)) |
| Docker | Docker Engine with its Compose plugin (version 2.24 or newer), and Git. Nothing else is installed on the server itself. | Free |
| A web address | A name such as `referrals.yourclinic.org` in your DNS, pointing to the server's public address. Ports 80 and 443 must reach the server from the internet: the server gets its own HTTPS certificate from Let's Encrypt and renews it by itself. | Usually nothing: a name under your clinic's domain ([options.md](options.md#a-web-address)) |
| A sign-in system | Microsoft Entra ID, or another OpenID Connect system such as Okta or Keycloak, and someone who can register applications in it. | Often one you already have ([options.md](options.md#a-sign-in-system)) |
| The first person | The name and work email of the person who will run ReferralFinderX day to day (the first Master). | |
| About an hour | The command itself takes 10 to 20 minutes, most of it waiting while it builds. Registering ReferralFinderX in your sign-in system comes first. | |

To put Docker and Git on Ubuntu 24.04 (this is what the guide was tested with), then log out and in again:

```sh
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2 docker-buildx git
sudo usermod -aG docker "$USER"
```

IPv6 works too, when the server has it: add an `AAAA` record for the name. Mail and an off-site copy of the
backups are optional; [options.md](options.md) lists choices for both.

### Before you start: your sign-in system

ReferralFinderX asks your sign-in system who someone is; your sign-in system needs to know about ReferralFinderX
first.

- **Microsoft Entra ID:** do parts 1 to 7 of [Sign in with Microsoft Entra](sign-in-with-microsoft-entra.md) in
  the Entra admin center. The web app's redirect addresses are `https://<your address>/sign-in/callback` and
  `https://<your address>/`. Keep the tenant id and the two Application (client) IDs to hand. Parts 8 to 10
  are done for you by the setup.
- **Another OpenID Connect system:** register a public single-page application (code flow with PKCE, no secret)
  with the same two redirect addresses, and an API (audience) with one scope. It must issue JWT access tokens for
  the API; [Other OpenID Connect systems](sign-in-with-microsoft-entra.md#other-openid-connect-systems) lists
  exactly what they must hold.

## The one command

On the server:

```sh
git clone https://github.com/WillBerchtold/referralfinderx-server.git
cd referralfinderx-server
./setup install
```

It asks the questions below one at a time, each with the reason and, where it can guess, an answer in brackets
that Enter accepts. Then it builds, starts the database, loads the reference data, makes the first account,
starts everything and fetches the map. At the very end it prints the web address and, last and alone, a **setup link**
for the first person.

If anything stops it, such as a lost connection or Ctrl-C, run `./setup install` again: it keeps the answers and the
work already done and goes on from there. To correct a wrong answer, run `./setup change`. Running the install again
once everything is installed is safe and changes nothing.

Your answers are kept in `site/settings.env`; the database password is made on the server and kept in
`site/secrets.env`, which only you can read. Neither is ever printed.

## The questions, and where to find each answer

1. **The web address people will open,** such as `https://referrals.yourclinic.org`. It must already be in DNS;
   the setup asks again if it is not. Whoever manages your clinic's domain adds the record. When it does not point to
   this server's own address, the setup shows both and asks. That is normal behind a router or a firewall, and at
   many cloud providers.
2. **Your clinic's name,** as it should appear in the app.
3. **The first person's name.** They get the first account, the Master, and add everyone else in the app.
4. **Their work email address,** exactly as your sign-in system knows it. For Entra that is the person's sign-in
   name (Entra ID > Users > the person > User principal name); see
   [Before you hand out links](sign-in-with-microsoft-entra.md#before-you-hand-out-links).
5. **An email address for people who cannot open the app.** The loading screen shows it, so anyone who opens the web
   address can read it. A shared one is best, such as your help desk's.
6. **How people sign in:** 1 for Microsoft Entra ID, 2 for another OpenID Connect system, 3 if you do not have
   one. Answer 3 stops the setup cleanly and points to [options.md](options.md#a-sign-in-system); your answers so
   far are kept for when you run it again.
7. **The sign-in values.**
   - For Entra: the **tenant id** (Entra ID > Overview > Tenant ID), the **API's Application (client) ID** (the
     ReferralFinderX API registration's Overview, part 1), the **web app's Application (client) ID** (the web app
     registration's Overview, part 4), the claim that holds a person's **work address** (`preferred_username`, unless
     [Before you hand out links](sign-in-with-microsoft-entra.md#before-you-hand-out-links) says otherwise), and
     whether a **Conditional Access policy** requires the second step (part 6).
   - For another system: the **issuer** exactly as its tokens name it, the web app's **client id**, the API's
     **audience**, the **scope** the web app asks for, the claim that holds the person's **email** (usually
     `email`), and whether the system itself requires the **second step**.

   The setup checks the values with your sign-in system before it goes on, and asks again, saying which value to
   look at, when one is wrong. Microsoft checks the API id, the scope and the redirect address only when someone
   signs in, so for Entra the first sign-in with the setup link is the last check.
8. **The states you refer patients to,** as two-letter codes (`RI, MA`), or `none`. The map gets street detail
   there; the rest of the country is drawn zoomed out. Near the end the setup shows the download size and asks
   before it fetches anything.

### Changing an answer later

Run `./setup change`. It lists your answers, asks the one you pick again, and then does what follows from it. A new web
address, contact address or sign-in value builds the web app again, which needs about 6 GB free.

- **A new web address:** change the redirect addresses in your sign-in system too. Setup links not yet used stop
  working.
- **A new tenant or issuer:** nobody's account matches any more, the Masters' included. Give a Master a new setup link
  with `./setup unlock`; they give everyone else a new one in the app. Correcting only the application IDs or the scope
  in the same tenant does not do this.
- **The first person:** once their account is made, `./setup unlock` corrects its work address.

### The map's streets

The streets come from OpenStreetMap, through the public daily builds that Protomaps publishes. The setup cuts out
only your states and copies them onto your server, so the map never loads from anyone else's server. Protomaps
asks that its downloads be copied, not linked to, and keeps each build for about a week, which is why the setup
copies one ([Protomaps' download page](https://docs.protomaps.com/basemaps/downloads)). The map shows the
OpenStreetMap credit.

A state takes 32 MB (Hawaii) to 1.5 GB (California, New York, Texas), most of them 250 to 750 MB, and the rest of
the country about 21 MB. The setup needs about twice the download free on disk while it works.

Everything else works without the streets. If the download is cut off, the parts already fetched are kept and the
next `./setup install` goes on from there. To add streets later, or to change the states, run `./setup change`.

## Your first day

1. **The first sign-in.** Give the setup link to the first person in person or over a channel you trust. It works
   once, for their work address, for 72 hours. They open it, choose **Sign in with Microsoft** (or **Sign in with your
   organization**), and sign in with their work account and its second step. If the link is lost or runs out before
   they use it, or their address was wrong, run `./setup unlock` for a new one.
2. **Load your spreadsheet.** Most clinics already keep a list of the offices they refer to. In the app:
   **Master settings > Load a spreadsheet**, then choose the file (.xlsx or .csv). Nothing has to be reformatted
   first; the app matches the columns, asks about the ones it is not sure of, and shows what it will load before
   it loads it ([list-import.md](list-import.md)).
3. **Turn on the map.** **Master settings > Map**, one switch. When it is on, the street addresses of your offices
   (not the names of offices or doctors) are sent to the U.S. Census Bureau to place them on the map
   ([map.md](map.md)). Offices it cannot place are listed there, to fix or to place by hand.
4. **Make a team.** **Master settings > Teams > Create a team.** Everyone below Master must be on one.
5. **Add people.** **Master settings > Users > Add a user**, with each person's username, name, work address, access
   level and team. Lite looks offices up; Basic also suggests changes; Advanced also reviews them; Master also
   manages people and settings. Each person gets their own setup link to pass on, the same way as the first. Keep
   the number of Masters small.

## Keeping it healthy

| Command | What it does |
|---|---|
| `./setup status` | Says in plain words whether each part is running, whether the address answers, the database size, the map's age, the last backup and the free disk. It ends with "All is well." or with what needs attention, and exits with 1 when something does. |
| `./setup change` | Changes an answer you gave: the web address, the clinic's name, the contact address, the sign-in values or the states. |
| `./setup unlock` | Gets a Master back in: lists the Masters and makes a new setup link for one of them, turning a disabled account back on first if you say so. When the only Master has left, it makes someone else a Master ([locked-out.md](locked-out.md)). |
| `./setup backup` | Takes a backup of the database into `site/backups/` and keeps the newest 14. The one from before an update that did not finish stays as well, until an update has finished or you have gone back. |
| `./setup restore FILE` | Puts a backup back. It asks first, then checks the file and reads it into a new database beside the one in use, while ReferralFinderX keeps running; only when the copy is whole and at this version does it switch to it. A damaged, cut-short or wrong file, a full disk or a stop part way changes nothing. The data it replaced is kept until the next backup: `./setup restore --undo` goes back to it. |
| `./setup update` | Takes a backup, then updates to the newest release, and removes the images of the version before. If the update fails, it says exactly how to go back; the version you had keeps running until the new one has been built. It offers fresh map streets once they are more than 6 months old. |

Everything starts again by itself when the server restarts. To stop it for a while, for work on the server, run
`docker compose --project-name referralfinderx stop`, and `docker compose --project-name referralfinderx start` when
you are done: a stop you asked for lasts until you start it, even through a restart.

**Who is told when something breaks.** Nothing tells anyone by itself. Point an uptime monitor (your clinic's
own, or any free one) at `https://<your address>/api/health`: it answers `{"status": "ok"}` while the API is up. It
does not check the database; `./setup status` does, and the nightly line below runs it.

**A daily backup.** The install takes the first backup. For one every night, add one line to the crontab of the
user who installed it (`crontab -e`), with your own folder and address:

```
MAILTO=it@yourclinic.org
30 2 * * * cd /home/you/referralfinderx-server && ./setup backup >/dev/null && ./setup status >/dev/null || ./setup status
```

Every night it takes a backup and checks the server; if either fails, cron mails what `./setup status` says. Cron
can mail only if the server has a mail program, and a new cloud server usually has none (`command -v sendmail`
prints nothing): then nothing is mailed, the backups are still taken, and `./setup status` says when the last one
is more than a day old. Copy `site/backups/` somewhere off the server now and then
([options.md](options.md#a-copy-of-the-backups-somewhere-else-optional-recommended)): a backup holds every
account and office, so keep it where only the people who look after the server can read it.

**Mail (optional).** Without mail, the app shows each setup link to the Master who made it. To send notices by
mail, put the mail settings from [mail.md](mail.md) in a file `site/api.env`, make it readable by you only
(`chmod 600 site/api.env`), and run `./setup install` again.

**Updates.** Run `./setup update` when a new release comes out; watch the repository's releases to know. Run it
yourself, in a terminal: a release can ask a question the one before did not have. After 1.0.1 it asks for the email
address shown to people who cannot open the app.

## When something goes wrong

- Run `./setup status`. Each line that is not "ok" says what is wrong.
- The full output of the build and of each start is in `site/logs/`; when a step fails, the setup shows its last
  lines either way.
- A step that stopped part way: run the same command again.
- An update failed and nobody can sign in: `./setup status` shows how to try it again, and the two commands that bring
  back the version and the data from before it.
- Everything was stopped on purpose, or did not start with the server:
  `docker compose --project-name referralfinderx start`.
- The address does not answer: check that DNS points to this server and that ports 80 and 443 are open to it.
  The certificate needs port 80 to be reachable from the internet.
- Nobody can sign in as a Master: run `./setup unlock` ([locked-out.md](locked-out.md)).
- The database is damaged or lost: `./setup restore` with the newest file in `site/backups/`.
- The server is lost, or you are moving to a new one: point the DNS name to the new server, copy `site/api.env` there
  if you made one, and run `./setup install` with the same answers. Ignore the setup link it prints, and run
  `./setup restore FILE` with a backup you copied off the old one.
- Still stuck: [who to write to](for-your-it-team.md#help).

## Removing it

1. If you may want the data again, run `./setup backup` and copy `site/backups/` off the server, or
   [take the offices out as a spreadsheet](upgrade-and-backup.md#taking-the-data-out).
2. From the folder you installed from, stop it and delete its containers, its data and its images:

   ```sh
   docker compose --project-name referralfinderx down --volumes --rmi all
   ```

3. Delete the folder itself (it holds your answers, the database password and the backups), and the backup line
   from the crontab (`crontab -e`), if you added it.
4. Docker keeps the official images it downloaded for the build and the map (postgres, python, node, caddy,
   go-pmtiles) and its build cache. If this server runs nothing else in Docker, `docker image prune --all` and
   `docker builder prune --all` remove them; if it does, leave them.
5. Remove the DNS record and, in your sign-in system, the two registrations you made for ReferralFinderX.

## Going further

The pages above are all you need. For the parts underneath: [install.md](install.md) and
[hosting.md](hosting.md) install and run the API by hand, without this setup; [configuration.md](configuration.md)
lists every setting; [hosting.md](hosting.md#what-your-organization-must-decide-for-itself) lists what your
organization must decide for itself.
