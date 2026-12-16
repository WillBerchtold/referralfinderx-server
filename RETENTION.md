# Data retention

What the API keeps, for how long, and what it removes.

## The default: kept while the organization's data is kept

Nothing in the audit trail or the directory's change trail expires on a timer. A record written today stays
readable for as long as the organization's data is held, and goes with the rest of the organization's data.

That covers:

| Data | Written by | Kept |
|---|---|---|
| Administrative audit events in `usage_events`: account creation and deletion, role changes, password and second-factor resets, sign-outs, change-request decisions, snapshot restores, patient-information review reads and sweeps | The server only (`app/audit.py`) | While the organization's data is kept |
| The directory's change trail: `change_requests` and the office values those decisions produced | The server, from the review queue | While the organization's data is kept |
| Tickets, their messages and events, and `vendor_requests` | The server | While the organization's data is kept |
| Notifications | The server | While the organization's data is kept |

`GET /notifications` reads at most the last 30 days when asked with `since_days`; that is a read window, and no
notification is deleted by it.

### Why no shorter window

The application holds a directory of referral destinations: practice names, specialties, locations, phone and fax
numbers, insurance acceptance, and whether an office takes new patients. It is not meant to hold patient
information, and the controls below refuse and clear text that looks like it. The usual reason for a short
window, limiting how long identifiable patient data is held, does not apply.

What it does hold is a record of who changed the directory and who approved it. That record's value does not
decay: "when did this number change, and on whose authority" is asked about old entries as often as new ones.

## What expires

- **Snapshots** (`app/snapshots.py`) are an undo buffer for catalog and directory operations, kept for
  `SNAPSHOT_RETENTION_DAYS` (7 days). Older ones are removed when the next snapshot is taken, and by the
  patient-information sweep, so an organization that stops taking snapshots does not keep old ones forever.

## Removed on request

- **A personal note** is deleted by its author. Notes are private to their author.
- **An account** can be disabled, which suspends access and keeps the username, role and the record of what that
  person did, or deleted. Deletion is recorded (`user.deleted`) before the row goes. The account's private rows
  (personal notes, saved filters, notifications) go with it; the organization's records (tickets, change requests,
  the audit log, snapshots) stay, with the reference to the account cleared. The `user.deleted` row keeps the id
  and username, so those records can still be traced to the person.

## Who reads the logs

`/logs`, `/logs/event-types` and `/logs/export` are for the Master role only. The raw log carries account names,
and the CSV export is an unencrypted file of that history; handle it accordingly.

The directory history routes, open to the Advanced role, read `change_requests` and the office record, never
`usage_events`.

## Patient-information controls

[The patient-information check](docs/patient-information.md) lists the fields, rules, exemptions and
manual corrections. Routes screen typed text before saving it. The ORM checks new and changed values.
The scheduled sweep uses the same field rules and reports only counts to the scheduler.

Run `python phi_sweep.py --apply` daily. Without `--apply` the scan only counts. A personal note is deleted,
a required name gets a replacement label and other matches are cleared or removed. The sweep records
`phi.swept` and sends a `phi_removed` notice naming the field and rule to the author or relevant staff.
Shared office and catalog fields notify enabled Masters. Copies of rejection reasons in audit rows and
notifications, ticket subjects in notifications and mail subjects in security alerts are checked separately
without a second notice.

`GET /phi-review` lists recent removals for Masters and checks personal notes, ticket subjects and messages
on demand. Showing a private note records `phi_review.viewed`.

**Copies outside the tables.** A database backup or dump taken before a sweep still holds the old text until it
expires; that is outside the application's reach. Within it, restoring a snapshot blanks any custom-column value
that would bring a match back (with the same `phi.swept` record and `phi_removed` notice the sweep writes), and
`GET /snapshots/{id}` masks a matching value in its answer.

## Review

Revisit this policy if the application ever holds patient-identifiable data on purpose: the reasoning above would
no longer apply, and a compliance-driven window would replace it.
