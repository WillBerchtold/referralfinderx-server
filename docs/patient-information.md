# The patient-information check

ReferralFinderX is for office information only, and people must not type patient information into it. Two checks are a
safety net, not a guarantee:

- **When someone saves,** text shaped like a Social Security number, or a labeled birth date, record number or member
  number, is refused, and nothing is stored. A name is noticed only in notes and other free text, right after a
  lower-case "patient", "pt" or "client".
- **Once a day,** the same rules read what is stored and clear most matches. Matches in usernames, email addresses and
  the clinic's name are only counted, for you to correct. `./setup` runs this for you: `./setup status` shows whether
  its container is running, and `docker logs referralfinderx-sweep-1` what each run did.

Neither catches everything, and both can flag ordinary text. Train your staff, and decide who looks into a refusal or a
removal. If patient information does get in, take it out in the
app, and remember that the office's history, undo points (kept 7 days) and backups can still hold a copy.

## What the API checks

The detector in `app/phi.py` reads both the original text and a normalized copy. Normalization folds
compatibility forms, standardizes selected spaces and hyphens, and removes format characters.
Five patterns look for common English forms.

| Rule | Pattern |
|---|---|
| `ssn` | Three, two and four digits separated by dashes or spaces |
| `dob` | A numeric date near a birth marker such as DOB, date of birth or born |
| `mrn` | A medical record or chart number with a label |
| `member-id` | A labeled member, subscriber, policy or insurance identifier |
| `patient-name` | A capitalized name following a lower-case patient, pt, pt. or client and a space. Common directory phrases such as patient Portal and client Services are excluded. A capitalized marker or a colon ("Patient: Jane Doe") is not read: it also starts ordinary directory text such as "New patient: Next available in 3 weeks" or "Pt. Alder Rd". |

The shared examples and expected rule names are in `tests/fixtures/phi_parity_corpus.json`.
The API makes the decision when a person saves.

| Text | Rules |
|---|---|
| Office notes and booking delays, personal notes, closure reasons and notes, custom values, change summaries and rejection reasons | All five |
| Team names and descriptions, ticket subjects, messages, internal notes, replies, retained technical details, addition requests including proposed names, notes on a request | All five |
| Display names and display preferences, including nested strings and keys | All five |
| Office and group names, specialties and subspecialties, town and region text, streets, phone and fax numbers, catalog, tag and area names, custom column names, saved filter names and contents, insurance plan and custom column names used as keys, usernames and email addresses | Four identifier rules |
| Office and group websites, including decoded URL parameters | SSN, birth date and medical record number |

The API checks change proposals and approval corrections, including keys, nested lists and site details.
Office fields follow the same rules as direct writes. Keys are plan, column or field names and get the four
identifier rules; other text gets all five checks.
An unchanged office value may be carried forward on edit. The scheduled scan checks stored values.
The setup and recovery commands also screen clinic names and slugs, new account details, actors and reasons.

The check excludes fixed choices and codes, validated references and identifiers used for lookup,
numeric ranges and flags, credentials, sign-in and password-reset lookups, and discarded technical data.
It does not scan arbitrary files, external services or backups.

## What happens on a match

A write normally returns HTTP 422 with `phi_refused`, the field and rule names. A list of proposed
additions can return HTTP 400 with the item position. Neither response quotes the match.

On an installation run by hand, schedule `python phi_sweep.py --apply` daily with the API's `DATABASE_URL`
exported. Omitting `--apply` gives counts only. Check each run for flagged values and incomplete runs.
The default limit is 50,000 rows per source. A run that reaches more rows reports incomplete and exits 1.

The sweep reads the fields above, including stored proposals. It clears matching strings, drops matching
JSON keys with their entries, deletes matching personal notes and replaces required names with neutral
labels. Pending changes omit affected office edits where possible to preserve current office data.
It also checks selected copies of rejection reasons and ticket and mail subjects. Snapshots follow
their retention schedule. This scan is not a general erasure of historical records or logs.

Login identifiers, clinic names and slugs, and administrative records are counted for manual correction
to preserve account access and audit history. Strings longer than 20,000 characters and structures beyond
the depth limit are also flagged. A JSON subtree containing such a value may need manual handling as a unit.

The people concerned receive field and rule labels for removals. Masters can see recent removals
at `GET /phi-review`. Its live scan covers personal notes, ticket subjects and messages.
See [retention](../RETENTION.md) for notification and copy handling.
