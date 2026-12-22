# Choices for each piece

[Set up ReferralFinderX for your clinic](set-up-your-clinic.md) needs a server, a web address and a sign-in
system; mail and an off-site backup are optional. This page lists a few known choices for each, what each is good
for, and where to read more. It is not a complete list and not a ranking: within each piece the choices are in
alphabetical order. **We have no arrangement with any of them**, and no link on this page earns anyone anything.

Prices change. Each price below names the page it comes from and the day it was read; check the page before you
buy. Prices are in U.S. dollars unless the page gives another currency, and leave out taxes.

## A server

ReferralFinderX needs one Linux server with Docker, 2 GB of memory and 2 processors (the smallest machine it has
been proven on), and about 10 GB of disk plus the map ([the guide](set-up-your-clinic.md#what-you-need)). Every plan
named below meets that; a plan with less, such as one processor, is left out. Any of these, or a machine your
clinic already runs, will do.

| Choice | Good for | A plan that fits, as read on 17 Dec 2026 | Source |
|---|---|---|---|
| A machine you already have | A clinic with its own server room or a virtual machine host; nothing new to pay for. The machine must be reachable from the internet on ports 80 and 443 for its certificate. | | |
| Akamai Cloud (Linode) | Simple monthly plans, U.S. data centers. | Shared 4 GB: $24/month (2 CPUs, 4 GB, 80 GB disk, 4 TB transfer) | [akamai.com/cloud/pricing/cpu](https://www.akamai.com/cloud/pricing/cpu) |
| Amazon Lightsail | A clinic that already uses Amazon Web Services. | 2 GB: $12/month (2 CPUs, 60 GB disk, 3 TB transfer); 4 GB: $24/month (2 CPUs, 80 GB disk) | [aws.amazon.com/lightsail/pricing](https://aws.amazon.com/lightsail/pricing/) |
| DigitalOcean | Simple monthly plans, U.S. data centers, plain documentation. | Basic 2 GB, 2 CPUs: $18/month (60 GB disk, 3 TB transfer); Basic 4 GB, 2 CPUs: $24/month (80 GB disk) | [digitalocean.com/pricing/droplets](https://www.digitalocean.com/pricing/droplets) |
| Hetzner Cloud | Low prices; U.S. locations in Virginia and Oregon. | CPX11 in the U.S.: €17.99/month (2 CPUs, 2 GB, 40 GB disk, 1 TB transfer); CPX21: €32.49/month (3 CPUs, 4 GB, 80 GB disk) | [hetzner.com/cloud/regular-performance](https://www.hetzner.com/cloud/regular-performance/) |

Choose Ubuntu 24.04 (the system the guide was tested on) or another Linux with Docker. If your clinic needs a
business associate agreement or a particular data location for its own policies, ask the provider; ReferralFinderX
is not for patient information, but your policies may still ask.

## A web address

People open ReferralFinderX at a name such as `https://referrals.yourclinic.org`.

| Choice | Good for | Source |
|---|---|---|
| A name under your clinic's own domain | Most clinics: ask whoever manages your domain (often your website's host or your IT provider) to add an `A` record for `referrals` pointing to the server's public address. No purchase. | Your domain's DNS host |
| Cloudflare Registrar | Buying a new domain; sells at the price the registry charges, shown when you search for a name. | [cloudflare.com/products/registrar](https://www.cloudflare.com/products/registrar/) |
| Namecheap | Buying a new domain, with DNS included. | [namecheap.com](https://www.namecheap.com/) |

The HTTPS certificate is free: the server gets it from Let's Encrypt and renews it by itself. Let's Encrypt limits
how many certificates one name may get (5 for the same set of names in 7 days, as read on 17 Dec 2026,
[letsencrypt.org/docs/rate-limits](https://letsencrypt.org/docs/rate-limits/)); running the setup again does not
ask for a new one.

## A sign-in system

ReferralFinderX keeps no passwords. People sign in with the clinic's own system, with its second step, over
OpenID Connect.

| Choice | Good for | Price, as read on 17 Dec 2026 | Source |
|---|---|---|---|
| Keycloak | A clinic with no sign-in system and someone to run one more server. Open source. | Free (Apache License 2.0); you run it yourself. | [keycloak.org](https://www.keycloak.org/) |
| Microsoft Entra ID | Clinics on Microsoft 365: staff sign in with their work accounts. The guide's screens are written for it. | Entra ID Free comes with Microsoft 365 business plans. Requiring the second step with Conditional Access needs Entra ID P1: $7 per user per month, also included in Microsoft 365 Business Premium. | [microsoft.com/en-us/security/business/microsoft-entra-pricing](https://www.microsoft.com/en-us/security/business/microsoft-entra-pricing) |
| Okta Workforce Identity | Clinics that already use Okta, or want a hosted system that is not Microsoft's. | Starter: $6 per user per month, with a $1,500 yearly minimum. | [okta.com/pricing](https://www.okta.com/pricing/) |

Without Conditional Access (for example with Security defaults), Entra can still send proof of the second step in each token; the
[Entra page](sign-in-with-microsoft-entra.md#6-require-the-second-step) explains both. Whatever system you use must
issue access tokens for the API; [Other OpenID Connect systems](sign-in-with-microsoft-entra.md#other-openid-connect-systems)
lists exactly what it must send.

## Mail (optional)

Without mail, ReferralFinderX shows each setup link to the Master who made it, to pass on by hand, and sends no
notices. That works. With mail, notices about accounts reach people by themselves ([docs/mail.md](mail.md)).

| Choice | Good for | Price, as read on 17 Dec 2026 | Source |
|---|---|---|---|
| Amazon Simple Email Service | Clinics on Amazon Web Services; SMTP. | $0.10 per 1,000 emails | [aws.amazon.com/ses/pricing](https://aws.amazon.com/ses/pricing/) |
| Microsoft 365 | Clinics on Microsoft 365: send from a mailbox or connector you already have; Microsoft's page compares the ways. | See your Microsoft 365 plan. | [learn.microsoft.com: send email using Microsoft 365](https://learn.microsoft.com/en-us/exchange/mail-flow-best-practices/how-to-set-up-a-multifunction-device-or-application-to-send-email-using-microsoft-365-or-office-365) |
| Postmark | A small sending service with SMTP. | Free for 100 emails a month; Basic $15/month for 10,000 | [postmarkapp.com/pricing](https://postmarkapp.com/pricing) |

## A copy of the backups somewhere else (optional, recommended)

`./setup backup` keeps its copies on the server. A copy somewhere else protects you if the server is lost.

| Choice | Good for | Price, as read on 17 Dec 2026 | Source |
|---|---|---|---|
| Amazon S3 | Clinics on Amazon Web Services. | S3 Standard in us-east-1: $0.023 per GB per month | [aws.amazon.com/s3/pricing](https://aws.amazon.com/s3/pricing/) |
| Backblaze B2 | Cheap storage that many backup tools can write to. | $6.95 per TB per month; the first 10 GB free | [backblaze.com/cloud-storage/pricing](https://www.backblaze.com/cloud-storage/pricing) |
| Your server provider's own backups | Copying the whole server, with one switch in the provider's console. | DigitalOcean: 20% of the server's price for weekly copies, 30% for daily; Hetzner: from €1.098/month; see each provider's page above | The provider pricing pages above |

A backup holds every account and office of your clinic. Keep the copies where only the people who look after the
server can read them.
