"""
Audit records for privileged actions.

The activity log records what people *read* -- searches, provider views, CSV
exports. This module records what people *do* to the system: account creation,
role changes, password resets, approvals, snapshot restores. For a directory
used in a clinical setting, the administrative actions are the ones an
investigation actually needs (OWASP Top 10 A09, security logging and
monitoring failures).

Two rules make this an audit trail rather than a log:

1. **These events are written by the server, never accepted from a client.**
   An event type a client may post is never one of ADMIN_EVENT_TYPES here.
   Without that split, any account with a session could post
   `user.role_changed` and forge a record of an administrative action it never
   performed.

2. **The record commits with the action, not separately.** `record` adds to the
   session and leaves the commit to the caller, so the audit row and the change
   it describes land in one transaction. A separate commit would let the action
   succeed while its record was lost, which is the failure that makes an audit
   trail worth less than no audit trail -- it would be silently incomplete
   rather than obviously absent.

Some of these events also alert the organization's Master accounts -- see the
hook at the bottom of `record` and the reasoning in app/alerts.py.
"""
from . import alerts
from .models import UsageEvent, User

# Every administrative action worth reconstructing after the fact. Named
# `subject.verb` so they sort together and read as distinct from the three
# client-reported types (search, provider_view, csv_export).
ADMIN_EVENT_TYPES = frozenset({
    "user.created",
    "user.deleted",
    "user.role_changed",
    # A Master changing someone's username -- which for an account provisioned
    # locally is also the name it signs in under, so the rename moves its
    # Supabase identity too. Recorded with the previous name as well as the new
    # one: every other record of that account, here and in the activity log,
    # names it by the username it had at the time, and this event is the only
    # thing that joins the two halves of its history back together.
    "user.renamed",
    "user.disabled",
    "user.enabled",
    "user.password_reset",
    # Self-service (POST /auth/forgot-password): the account asked for its own
    # recovery link and one was issued to its contact email. The actor is the
    # account itself; the link is never recorded.
    "user.password_reset_requested",
    "user.sessions_revoked",
    # POST /me/password-changed: the account changed its
    # own password and every other session was ended. The actor is the account
    # itself; no password or token is ever recorded.
    "user.password_changed",
    # POST /me/password-changed was
    # called but the sign-in service did not confirm a password change in the
    # last ten minutes, so nothing was changed. The actor is the account itself.
    "user.password_changed_refused",
    # POST /me/sign-out-everywhere: the account ended every one of its own
    # sessions, this one included. The actor is the account itself.
    "user.signed_out_everywhere",
    "user.mfa_reset",
    "change_request.approved",
    "change_request.rejected",
    "change_request.withdrawn",
    "snapshot.restored",
    # Support tickets. Only the status transitions are recorded, not the filing
    # or the replies: what an investigation needs to reconstruct is who decided
    # a report was resolved and when, and the thread itself is already the
    # record of what was said. Naming follows the `subject.verb` convention
    # above rather than a bare `ticket_status_changed`, so these sort with the
    # rest of the administrative trail in the Logs tab.
    "ticket.status_changed",
    # A Basic or Advanced reviewer flagging a shared ticket for Master review.
    # Recorded even though escalation changes nothing about who may act: the
    # question an investigation asks is "who decided this needed Master's
    # attention, and when", and the flag itself carries no author on screen
    # beyond a display name that can be renamed.
    "ticket.escalated",
    # Master opening the PHI review report on a page that contained at least one
    # personal note.
    #
    # The only event here that records a *read* rather than a change, and the
    # only one whose absence would be the problem it exists to prevent. Personal
    # notes are private to their author everywhere else in this application;
    # that report is the one deliberate, documented exception. An exception to
    # a privacy guarantee that leaves no trace is
    # indistinguishable from the guarantee not holding, so every page that shows
    # note text writes one of these. Pages that flagged only ticket text do not:
    # ticket threads are already org- and Master-readable, so reading them is
    # not an exception to anything.
    #
    # The details carry note ids and rule names, never note text -- see the
    # contract on `record` below.
    "phi_review.viewed",
    # Master exporting the activity log as CSV. The one export that carries
    # staff email addresses out of the system, so it leaves a trace of itself
    # in the trail it exports. The details carry the filters and the row
    # count, never the rows.
    "logs.exported",
    # A steward directly editing an office field, and the approval nudge's
    # verification of one -- both administrative changes to the directory
    # itself, not a read, so they belong in the audit trail rather than the
    # activity log.
    "office.edited",
    "office.verified",
    # Staff confirming a candidate NPI-to-provider association.
    "npi.association_verified",
    # Publishing a document to the product documentation.
    "docs.published",
    # An account recovered from the server (`python -m app.admin recover`,
    # app/admin/recovery.py). Attributed to the account recovered; the details
    # carry the action, the administrator's plain name and the reason given.
    # Alerts the clinic through app/alerts.py's ALERTING_EVENT_TYPES path --
    # see ALERT_SUMMARIES["user.breakglass"] there.
    "user.breakglass",
    # Nudges. A person answering an open nudge (POST /nudges/{id}/answer); the
    # ages seed raising a clinic's opening nudges from its own notes and Pedi
    # marks; and the seed's own reversal. Details carry ids
    # and codes only, never a note's text -- the same contract as every
    # other event here.
    "nudge.answered",
    "ages.seeded",
    "ages.seed_reversed",
    # Tickets on clinic teams. Details carry ids and fixed values only -- never
    # a team's name, a subject, a display name or any text; the Logs tab
    # resolves names by id. A username appears only on the two
    # `user.acting_role_*` rows, as on `user.role_changed`.
    "team.created",
    "team.updated",
    "team.archived",
    "team.ceiling_changed",
    "team.member_added",
    "team.member_removed",
    "team.lead_changed",
    "ticket_route.changed",
    "user.acting_role_raised",
    "user.acting_role_lowered",
    "ticket.taken",
    "ticket.assigned",
    "ticket.released",
    "ticket.moved",
    "ticket.category_changed",
    "ticket.sent_to_vendor",
    "ticket.vendor_withdrawn",
    # Contributor badges. A Master switching contributor badges on or off for the
    # clinic, and setting the clinic's own levels (details: the old and new
    # four numbers, or "defaults"); a Master leaving one account out of
    # contributor badges or including it again (details: `subject_id` and
    # `username`, as every `user.*` row). Numbers, ids and the username only
    # -- never a note, a subject or a payload value.
    "contributors.setting_changed",
    "contributors.thresholds_changed",
    "contributors.account_excluded",
    "contributors.account_included",
    # Bonus credits: a Master awarding credits to one person. Details:
    # `award_id`, `subject_id` and `username` (the recipient, as every
    # `user.*` row), `credits` and `giver_kind` -- never the reason.
    "contributors.credits_awarded",
    # Scheduled closures (app/scheduled_closures.py): the hourly pass closing an office on the day a steward approved
    # (the actor is the clinic's data hygiene engine account), and a steward cancelling a closing day before it
    # comes (DELETE /offices/{office_id}/scheduled-closure). Details: `office_id`, `request_id` and the day
    # (`closed_on` / `closing_on`) -- ids and a date, never the reason or notes.
    "scheduled_closure.applied",
    "scheduled_closure.cancelled",
    # The pass deleting a closing day it could not apply (the office was closed another way, or is no longer the
    # clinic's): the engine account, ids and the day only.
    "scheduled_closure.dropped",
    # Sign-in links: the account itself linking its Microsoft work account
    # (POST /me/sign-in-links/microsoft/finish), removing the link (DELETE /me/sign-in-links/microsoft), and a refused
    # finish (a fixed `reason` code). Details: `subject_id`, `username`, `provider` ("microsoft") and, on a refusal,
    # `reason` -- never the address, the provider's subject, the tenant or the nonce.
    "user.sign_in_link_added",
    "user.sign_in_link_removed",
    "user.sign_in_link_refused",
    # Directory sources (app/sources/): the seed command adding a source's offices to a clinic's directory, and a
    # sync filing a source's findings and closures in its review queue. The actor is the clinic's system account;
    # details are counts (and the seed's snapshot id) only.
    "directory.seeded",
    "directory.source_synced",
    # A Master loading the clinic's own spreadsheet of offices (POST /list-import/apply, app/list_load.py). Details
    # are counts and the load's snapshot id only: never a cell, a column name or a file name.
    "directory.list_loaded",
    # A Master downloading the clinic's whole list as a spreadsheet (POST /list-export, app/list_export.py). Details
    # are the counts of offices and plans in the file.
    "directory.list_exported",
    # The map's switch (organizations.map_view) turned on or off: by `python -m app.admin org map` from the server's
    # shell (the actor is the clinic's system account, `source` "admin_command"), or by a Master in Master settings
    # (`PUT /map/switch`, the actor is the Master, `source` "app", and `lookups` says whether the offices' street
    # addresses are now looked up). Details: `map_view` (the new value), `was` (the old one) and `source`.
    "organization.map_switched",
    # The specialty links switch (organizations.specialty_links) turned on or off by
    # `python -m app.admin org specialty-links`; no route changes it. Same actor and details as the map's switch,
    # with `specialty_links` for the new value.
    "organization.specialty_links_switched",
    # The clinic's name changed by `python -m app.admin org name`; no route changes it. The actor is the clinic's system
    # account. Details: `previous` and `current` (the names) and `source`.
    "organization.renamed",
})

# Bound on the recorded detail, matching MAX_EVENT_DETAILS_CHARS for client
# events. These payloads are small and server-built, so this is a backstop
# against a future caller passing something unbounded rather than a live limit.
MAX_AUDIT_DETAILS_CHARS = 2_000


def record(db, actor: User, event_type: str, **details) -> None:
    """Record that `actor` performed `event_type`.

    Does not commit. The caller's own commit is what makes this atomic with the
    action being recorded.

    `details` is deliberately keyword-only free-form: what identifies a change
    request is not what identifies a user. Every caller passes the subject's id
    and whatever field actually changed -- never a password, a token, or a note
    body, none of which belong in a record that gets exported to CSV.
    """
    if event_type not in ADMIN_EVENT_TYPES:
        # A typo here would write an event nobody ever queries for, which is
        # worse than a crash: the action looks audited and is not.
        raise ValueError(f"Unknown admin event type {event_type!r}")

    db.add(UsageEvent(
        org_id=actor.org_id,
        user_id=actor.id,
        event_type=event_type,
        details=details,
    ))

    # Security alerts hang off this call rather than off the twelve places that
    # make it, and that is the whole reason they are reliable. This function is
    # already the single point every administrative action passes through, it
    # already refuses an event type it does not know, and it already has the
    # actor and the no-commit contract an alert needs. Hooking each router
    # instead would mean the next privileged endpoint someone writes alerts
    # nobody until a reviewer notices -- a gap that looks exactly like a
    # deliberate exclusion.
    #
    # Only the alerting subset reaches alert_owners, so this adds one SELECT to
    # those kinds of action and nothing at all to the rest. The alert rows join
    # the caller's transaction, so an action that is refused after this point
    # rolls its alerts back with its audit row.
    if event_type in alerts.ALERTING_EVENT_TYPES:
        alerts.alert_owners(db, actor, event_type, details)


# The disjointness rule belongs next to any client allow-list of event types:
# that is the set an edit would widen, so it is the set the check has to sit
# next to. It cannot live here without importing a router into a module that
# routers import.
