"""
Security alerts: two channels, two audiences.

The audit trail (app/audit.py) records every administrative action, and the
Logs tab shows it. That is a record you go and look at. Nothing pushed a
privileged action towards the people responsible for it, so an account
promoted to Master at 2am would be discoverable only by someone who thought to
look for it. This module is that push, and it has two destinations:

1. **Master accounts, in-app.** A defined subset of audited clinic actions
   writes a notification to every other Master account in that clinic, in the
   same transaction as the action itself (`alert_owners`, `ALERT_SUMMARIES`,
   `NOT_ALERTED`). One kind,
   `user.breakglass` (an account recovered from the server's admin command),
   falls back to the clinic's Advanced accounts when no other Master is
   enabled (`recipients`).

2. **Whoever runs the installation, in the log.** `write_operator_alert`
   writes a signal about the installation itself (a client piling up refused
   sign-ins, the request limiter at capacity, a ticket sent out of the
   organization) as one WARNING line on the `app.alerts` logger. A clinic
   Master has no standing over a platform-wide signal like a request flood.

**Delivery to Masters is in-app**, through the notifications table and its
polling client.


## What is NOT covered, and cannot be

**Failed password attempts never reach this API.** Passwords, magic links and
sessions belong to Supabase; this application only ever sees a signed token
that already succeeded. A wrong password is refused by the identity provider
and leaves no trace here, so no amount of code in this repository can alert on
one. Alerting on password failures needs the signal at its source: a Supabase
auth webhook or a log drain feeding something outside this API. That work is
not part of this feature.

What this API *can* see is a request arriving with a missing, invalid, expired
or revoked token, and that is what `alert_owners_out_of_band` reports when it
piles up from one client (see the probe counters in app/main.py). It is a
different signal from a failed password and is named as one.


## Two write paths for a Master alert, deliberately different

1. `alert_owners` -- called from inside `audit.record`, adds notification rows
   to the caller's session and **does not commit**. The same contract audit
   records and change-request notifications follow, and for the same reason: an
   action that lands without the alert announcing it leaves Master believing
   nothing happened. An action that is refused must leave no alert, and the
   caller's rollback is what guarantees that.

2. `alert_owners_out_of_band` -- called from middleware, which has no request
   transaction of its own. It writes an operational alert to the log (above),
   never a Master one.


## Who is told, for a Master alert

Every enabled Master account in the actor's organization, except the actor.

The actor is left out because that is what this codebase already does with a
notification about your own action: `_notify_submitter` in
routers/change_requests.py skips the submitter who decided their own request
("already knows the outcome, and a toast telling them so reads as a bug rather
than as a service"), and routers/tickets.py skips the author of the reply.
Following it here has one consequence worth stating plainly: in an
organization with a single Master account, that account performs every
administrative action, so these alerts are silent. The audit trail still
records all of it. Alerts become useful the moment there is a second Master --
which is also the moment "who did that" stops having an obvious answer.
"""
import json
import logging
import re
import uuid as uuid_module

from sqlalchemy import event
from sqlalchemy.orm import Session

from .models import Role, User
from .notifications import create_notification

logger = logging.getLogger(__name__)

# The one notification type this module writes. `payload["summary"]` is the
# whole message: the web app branches on `type`, never on which module wrote
# the row it is rendering.
ALERT_TYPE = "security_alert"

# The user-facing names for the four roles, mirroring the web app's copy of
# the same labels. Duplicated on purpose: this module writes the
# sentence the recipient reads, and a sentence that says "steward" names a
# database value rather than anything in the interface.
ROLE_LABELS = {
    Role.lite.value: "Lite",
    Role.staff.value: "Basic",
    Role.steward.value: "Advanced",
    Role.owner.value: "Master",
}

# Which audited actions are worth interrupting a Master account for, and the
# sentence each one reads as. The two are one constant rather than two, so an
# event cannot be added to the alerting set without someone writing the words
# it will put on a colleague's screen.
#
# The line above each entry is why it is here. Everything absent is absent on
# purpose -- see NOT_ALERTED below.
ALERT_SUMMARIES = {
    # A new account is a new way in. Nothing else in the system grants one.
    "user.created": "{actor} created the account {username} ({role}).",
    # An account and its access disappearing is the change hardest to undo.
    "user.deleted": "{actor} deleted the account {username} ({role}).",
    # The only action that changes what somebody is allowed to do.
    "user.role_changed": "{actor} changed {username} from {previous} to {current}.",
    # For a locally provisioned account the username is what it signs in under,
    # so a rename moves its identity at Supabase with it.
    "user.renamed": "{actor} renamed the account {previous_username} to {username}.",
    # Someone lost their access. If that was not intended, minutes matter.
    "user.disabled": "{actor} disabled the account {username}.",
    # A credential was issued for an account by somebody who is not its owner.
    "user.password_reset": "{actor} issued new sign-in details for {username}.",
    # Removing the second factor lowers what it takes to hold that account.
    "user.mfa_reset": "{actor} reset two-step sign-in for {username}.",
    # Ending sessions is the response to a suspected compromise, so it is also
    # the signal that somebody suspects one.
    "user.sessions_revoked": "{actor} signed {username} out on every device.",
    # The most powerful action in the system: it rewrites the whole directory.
    "snapshot.restored": "{actor} restored the directory from a saved copy.",
    # Account recovery by whoever runs the server (`python -m app.admin
    # recover`, docs/locked-out.md). `{admin}` is the plain name its runner
    # gave with --actor; `{action}` is never free text -- see
    # _BREAKGLASS_ACTION_LABELS below, which is what keeps a future action
    # value from reaching a Master account as a raw code. The reason given
    # stays in the audit row (the Logs), not in the alert.
    "user.breakglass": "{admin}, running the server's admin command, {action} for {username}.",
}

ALERTING_EVENT_TYPES = frozenset(ALERT_SUMMARIES)

# Audited actions that deliberately do not alert. Kept as a named constant so
# the exclusions are reviewable next to the inclusions, and so a test can prove
# every admin event type is accounted for one way or the other.
NOT_ALERTED = {
    # A Master opening the PHI review report. It is a routine Master action, and
    # alerting Master accounts that a Master account did a Master thing is noise
    # that would teach people to ignore the whole channel. The audit trail
    # records it.
    "phi_review.viewed",
    # A Master exporting the activity log. Routine, Master-only, and already
    # the subject of the record it produces; alerting on it would be the same
    # kind of noise as the PHI report above. The audit trail records it.
    "logs.exported",
    # Restoring access, not restricting it -- and the disable that preceded it
    # already alerted.
    "user.enabled",
    # Operational, not security. A steward working the queue decides dozens of
    # these a week and none of them changes who can do what.
    "change_request.approved",
    "change_request.rejected",
    # The submitter withdrawing their own pending request. Operational too:
    # it changes nothing about who can do what.
    "change_request.withdrawn",
    # Operational, not security. Support tickets move through their statuses and
    # get flagged for Master review as ordinary work; the submitter is already
    # notified, and the ticket queue is already on Master's screen.
    "ticket.status_changed",
    "ticket.escalated",
    # Directory upkeep: an office field edited or verified, an NPI association
    # confirmed, a document published. Ordinary work on the directory; none of
    # it changes who can do what.
    "office.edited",
    "office.verified",
    "npi.association_verified",
    "docs.published",
    # Nudges. A person answering a nudge is ordinary front-line work, already
    # visible inline where the nudge lives -- not a security event, and not a
    # channel meant to page a Master every time someone confirms an office's
    # ages. The ages seed's opening batch and its reversal are directory
    # maintenance that the seed's own report covers.
    "nudge.answered",
    "ages.seeded",
    "ages.seed_reversed",
}

# Which keys from an audit record's `details` may ride along into a Master
# alert.
#
# An allow-list, not a deny-list, and fail-closed for the same reason
# MASTER_ONLY_CATEGORIES in models.py is derived rather than listed: a detail
# added to an audit call later should stay out of a notification until somebody
# decides it belongs there. Notification payloads are read on screens the
# audited record's own access control does not cover.
#
# Note text, tokens, temporary passwords, setup links and email addresses are
# not on this list and never will be. `username` is the login handle shown in
# the Users tab, not an email address -- accounts sign in with a handle and
# Supabase holds a synthetic address derived from it (see models.py).
#
# `action` and `admin` are `user.breakglass`'s: the fixed label
# (`_BREAKGLASS_ACTION_LABELS`) and the plain name of whoever ran the admin
# command, which `app/admin/recovery.py` checks (letters, spaces and a few
# marks; the patient-information screen) before it writes anything.
SAFE_DETAIL_KEYS = (
    "subject_id",
    "username",
    "previous_username",
    "previous",
    "current",
    "role",
    "method",
    "factors_removed",
    "snapshot_id",
    "safety_snapshot_id",
    "action",
    "admin",
)

# Bounds, so that create_notification can never raise inside an action's own
# transaction and turn a legitimate administrative change into a 500. The same
# reasoning as MAX_NOTIFIED_OFFICE_NAMES in routers/change_requests.py: bound it
# where the size is known rather than discovering it is over the limit after the
# work is done. A username is capped in schemas.py long before it reaches here;
# this is a backstop.
MAX_ALERT_NAME_CHARS = 120
MAX_ALERT_SUMMARY_CHARS = 300

# The admin command's `action` values, each spelled out rather than shown as
# a code. Never free text: a value off this map
# still renders a sentence rather than a `KeyError` or a raw code reaching a
# Master account.
_BREAKGLASS_ACTION_LABELS = {
    "password_reset": "reset the password",
    "mfa_reset": "reset two-step sign-in",
    "enabled": "switched the account back on",
    "disabled": "turned off sign-in",
    "promoted_master": "made Master",
    "setup_link": "issued a new setup link",
}


def _action_label(value) -> str:
    """The admin command's `action`, in plain words. Never the raw code."""
    return _BREAKGLASS_ACTION_LABELS.get(value, "made a change")


def _role_label(value) -> str:
    """A role's interface name, or the raw value if it is not one of the four."""
    if value is None:
        return "an unknown level"
    return ROLE_LABELS.get(str(value), str(value))


def _actor_label(actor: User) -> str:
    """What to call the person who did it.

    Display name first, username second, because the display name is what the
    Users tab shows. Falls back to a description rather than an empty string --
    a sentence beginning " deleted the account" reads as a bug.
    """
    for candidate in (actor.display_name, actor.username):
        text = (candidate or "").strip()
        if text:
            return text[:MAX_ALERT_NAME_CHARS]
    return "A Master account"


def summarize(actor: User, event_type: str, details: dict) -> str:
    """The sentence a Master account reads for `event_type`.

    Built here rather than in the browser on purpose. The set of alerting events
    lives on the server, so keeping the wording here means adding an event to
    that set needs no frontend change and leaves no second copy of the copy to
    drift out of step.
    """
    template = ALERT_SUMMARIES[event_type]
    return template.format(
        actor=_actor_label(actor),
        username=_name(details.get("username")),
        previous_username=_name(details.get("previous_username")),
        role=_role_label(details.get("role")),
        previous=_role_label(details.get("previous")),
        current=_role_label(details.get("current")),
        action=_action_label(details.get("action")),
        admin=_name(details.get("admin")) if details.get("admin") else "An administrator",
    )[:MAX_ALERT_SUMMARY_CHARS]


def _name(value) -> str:
    """An account name for a sentence, bounded, never empty."""
    text = (value or "").strip()
    return text[:MAX_ALERT_NAME_CHARS] if text else "an account"


def _payload(event_type: str, summary: str, details: dict, actor: User | None = None) -> dict:
    """The shape every security alert has, whichever path wrote it.

    Fixed, because the client renders it: `summary` is the whole readable
    message and `event_type` is what a future surface would group or filter on.
    `details` is the small remainder -- present so an alert can be traced back
    to the audit row it came from, not so it can be read instead of one. It is
    already filtered by the time it arrives here; see `_safe_details`.

    `actor` is absent for the middleware signals and for `email_bounced_own_staff`
    (below), which report what happened rather than what a person did. The key
    is then absent rather than null, so a reader never has to decide what an
    actor of `null` was supposed to mean.
    """
    payload = {
        "event_type": event_type,
        "summary": summary,
        "details": dict(details),
    }
    if actor is not None:
        payload["actor_id"] = actor.id
        payload["actor_name"] = _actor_label(actor)
    return payload


def _safe_details(details: dict) -> dict:
    """The part of an audit record's details a Master alert may carry, bounded.

    Applied only to details that came from `audit.record`, which is where the
    free-form keys are.

    Text values are cut to MAX_ALERT_NAME_CHARS as well as allow-listed. The
    audit trail's own bound is MAX_AUDIT_DETAILS_CHARS (2,000), which is the
    same ceiling create_notification enforces -- so a record that is comfortably
    inside its own limit could still be an alert payload that is not, and
    create_notification raises rather than trimming. That exception would fire
    inside the action's transaction and turn a legitimate change into a 500.
    """
    out = {}
    for key in SAFE_DETAIL_KEYS:
        if key not in details:
            continue
        value = details[key]
        out[key] = value[:MAX_ALERT_NAME_CHARS] if isinstance(value, str) else value
    return out


def _org_masters(db, org_id: str) -> list[User]:
    """Enabled Master accounts of one organization, read through
    `clinic_people` (app/clinic_people.py), so never the engine account."""
    from .clinic_people import clinic_people

    return (
        clinic_people(db, org_id)
        .filter(User.role == Role.owner, User.disabled_at.is_(None))
        .order_by(User.id)
        .all()
    )


def _owner_recipients(db, actor: User) -> list[User]:
    """Enabled Master accounts in the actor's organization, minus the actor.

    Filtered twice, in SQL and again in Python, and the second pass is not
    redundant. SessionLocal is built with `autoflush=False` (see db.py), so a
    change made earlier in this same request -- `target.disabled_at = now`, set
    just before the audit call in routers/users.py -- has not reached the
    database when this query runs and cannot affect its WHERE clause. The
    objects the query returns are the live, already-modified ones from the
    session's identity map, so re-checking them catches it. Without this, an
    account being disabled would be sent an alert about its own suspension in
    production and not in the test suite, which runs with autoflush on.
    """
    rows = _org_masters(db, actor.org_id)
    return [
        u for u in rows
        if u.id != actor.id and u.role == Role.owner and u.disabled_at is None
    ]


def _advanced_recipients(db, actor: User) -> list[User]:
    """Enabled Advanced accounts in the actor's organization, minus the actor:
    who hears about a server-side recovery when the clinic has no other
    enabled Master (a sole Master locked out is the usual case)."""
    from .clinic_people import clinic_people

    rows = (clinic_people(db, actor.org_id)
            .filter(User.role == Role.steward, User.disabled_at.is_(None))
            .order_by(User.id)
            .all())
    return [u for u in rows if u.id != actor.id and u.role == Role.steward and u.disabled_at is None]


def recipients(db, actor: User, event_type: str | None = None) -> list[User]:
    """Who `alert_owners` alerts for `actor` and `event_type`: the other
    enabled Masters; for a server-side recovery (`user.breakglass`) with no
    other enabled Master, the clinic's enabled Advanced accounts instead, so
    a recovery is never silent while someone else could hear of it."""
    found = _owner_recipients(db, actor)
    if not found and event_type == "user.breakglass":
        found = _advanced_recipients(db, actor)
    return found


def recipient_count(db, actor: User, event_type: str | None = None) -> int:
    """How many accounts `alert_owners` would alert for `actor` right now: the
    same recipients, counted, nothing written. The admin command says this
    number in its preview and its answer, so neither ever claims an alert that
    went to nobody."""
    return len(recipients(db, actor, event_type))


def alert_owners(db, actor: User, event_type: str, details: dict) -> int:
    """Alert every other Master account that `actor` performed `event_type`.

    Does not commit. The caller's own commit is what makes the alert atomic with
    the action -- and the caller's rollback is what guarantees a refused action
    alerts nobody.

    Returns how many accounts were notified, which is 0 in the ordinary case of
    a sole Master account acting alone.

    `actor` is in the signature because there is nothing else to scope the
    recipients by: an alert is for the organization the action happened in, and
    the actor's row is what says which one that is.

    Raises ValueError for an event type outside ALERTING_EVENT_TYPES, matching
    `audit.record` and `create_notification`. A typo here would silently alert
    nobody, which is the failure this whole module exists to prevent.
    """
    if event_type not in ALERTING_EVENT_TYPES:
        raise ValueError(f"Not an alerting event type: {event_type!r}")

    payload = _payload(
        event_type,
        summarize(actor, event_type, details),
        _safe_details(details),
        actor,
    )
    found = recipients(db, actor, event_type)
    for recipient in found:
        create_notification(db, recipient.id, ALERT_TYPE, payload)
    return len(found)


# ---------------------------------------------------------------------------
# Operational alerts: signals about the installation itself (a client piling up
# refused sign-ins, the request limiter at capacity, a request to add a name to
# the standard lists). They belong to whoever runs the installation, not to a
# clinic's Masters, so they are written to the application log (logger
# `app.alerts`, level WARNING) as one line each: the kind, a fixed sentence and
# the allow-listed details. Nothing here is stored in the database.
# ---------------------------------------------------------------------------

# The fixed sentence for each kind, built here rather than accepted from a
# caller: a caller supplies only `kind` and the allow-listed details below.
OPERATOR_ALERT_SUMMARIES = {
    "probe.auth_failures": (
        "{threshold} or more requests from {client} were refused for missing "
        "or invalid sign-in in the last {window_minutes} minutes."
    ),
    "probe.limiter_saturated": (
        "The request limiter is tracking its maximum of {tracked_clients} "
        "clients and is refusing new ones."
    ),
    "ticket_received": "Ticket {ref} received: {category_label}",
}
OPERATOR_ALERT_KINDS = tuple(OPERATOR_ALERT_SUMMARIES)

# All ticket categories, in plain words: an alert never shows a category code.
# A value off this map reads as "a ticket" rather than raising or leaking the
# raw code.
TICKET_CATEGORY_LABELS = {
    "data_problem": "Wrong or missing directory info",
    "prior_auth": "Prior authorization",
    "question": "How do I…? (using ReferralFinderX)",
    "access": "I can't get in, or need different access",
    "bug": "Something in the app is broken",
    "feature_request": "An idea for the app",
    "addition": "A request to add to the standard lists",
}

# Per-kind allow-listed detail keys. Anything else a caller passes is dropped
# before it is ever formatted or logged -- see `_safe_operator_details`.
OPERATOR_ALERT_DETAIL_KEYS = {
    # `own_network` is only ever sent as true: the client is on the organization's own network.
    "probe.auth_failures": ("client", "window_minutes", "threshold", "own_network"),
    "probe.limiter_saturated": ("tracked_clients",),
    "ticket_received": ("ticket_id", "ref", "category"),
}
assert set(OPERATOR_ALERT_DETAIL_KEYS) == set(OPERATOR_ALERT_KINDS)

# Every key above is one of four shapes: a uuid, an integer, a short code, or a
# reference -- except `client`, handled on its own below.
_UUID_KEYS = frozenset({"ticket_id"})
_INT_KEYS = frozenset({"window_minutes", "threshold", "tracked_clients"})
_CODE_KEYS = frozenset({"category"})
_REF_KEYS = frozenset({"ref"})
# A flag kept only when it is exactly True (absent means false).
_TRUE_KEYS = frozenset({"own_network"})

_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,40}$")
_REF_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_CLIENT_RE = re.compile(r"^[0-9a-fA-F.:]{1,64}$")

MAX_OPERATOR_ALERT_DETAILS_BYTES = 1024


def _is_uuid(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid_module.UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _client_value(value) -> str:
    """An address for `client`: hex digits, `.` and `:` only, at most 64,
    else "other".

    Never dropped, unlike every other key: `_client_key` in app/main.py falls
    back to a header entry the client itself supplied when the forwarding
    header is short, so this value is sometimes untrusted text rather than an
    address, and "other" is what the alert shows for it instead of that text.
    """
    text = str(value or "")[:64]
    return text if _CLIENT_RE.match(text) else "other"


def _shaped_detail(key: str, value):
    """`value` if it matches `key`'s shape, else None (dropped)."""
    if key == "client":
        return _client_value(value)
    if key in _UUID_KEYS:
        return value if _is_uuid(value) else None
    if key in _INT_KEYS:
        return value if _is_int(value) else None
    if key in _CODE_KEYS:
        return value if isinstance(value, str) and _CODE_RE.match(value) else None
    if key in _REF_KEYS:
        return value if isinstance(value, str) and _REF_RE.match(value) else None
    if key in _TRUE_KEYS:
        return True if value is True else None
    return None


def _safe_operator_details(kind: str, details: dict) -> dict:
    """The allow-listed, shape-checked, size-bounded details an alert of `kind`
    may carry. Anything else is dropped."""
    out = {}
    for key in OPERATOR_ALERT_DETAIL_KEYS.get(kind, ()):
        if key not in details:
            continue
        shaped = _shaped_detail(key, details[key])
        if shaped is not None:
            out[key] = shaped
    if len(json.dumps(out)) > MAX_OPERATOR_ALERT_DETAILS_BYTES:
        return {}
    return out


def _operator_alert_summary(kind: str, details: dict) -> str:
    """The fixed sentence for an alert of `kind`, filled only from its own
    allow-listed `details`."""
    if kind == "ticket_received":
        label = TICKET_CATEGORY_LABELS.get(details.get("category"), "a ticket")
        return OPERATOR_ALERT_SUMMARIES[kind].format(ref=details.get("ref", ""), category_label=label)
    return OPERATOR_ALERT_SUMMARIES[kind].format(**details)


def _write_operator_alert_now(kind: str, org_id: str | None, details: dict) -> None:
    """Write one alert line to the log. Never raises: a detail that will not
    format is logged by its class and the alert dropped."""
    try:
        summary = _operator_alert_summary(kind, details)
        logger.warning("alert %s: %s %s", kind, summary,
                       json.dumps({"org_id": org_id, **details}, sort_keys=True))
    except Exception as exc:
        logger.error("Could not write the %r alert: %s", kind, type(exc).__name__)


def write_operator_alert(kind: str, *, org_id: str | None = None,
                         details: dict | None = None,
                         after_commit_of: Session | None = None) -> None:
    """The one writer for every operational alert.

    `kind` must be one of `OPERATOR_ALERT_KINDS` -- raises `ValueError`
    otherwise, matching `alert_owners` and `audit.record`: a typo in a caller
    is a programming error worth failing loudly on.

    `details` keeps only `kind`'s allow-listed keys, each shape-checked and
    the whole dict bounded to 1 KB (`_safe_operator_details`).

    `after_commit_of=<session>` queues the line for after that session's own
    transaction commits -- a rollback drops it, because SQLAlchemy's
    `after_commit` event fires only on a commit that actually happened -- so
    no alert ever names a change that never landed. Without it the line is
    written now.
    """
    if kind not in OPERATOR_ALERT_KINDS:
        raise ValueError(f"Not an operator alert kind: {kind!r}")
    safe_details = _safe_operator_details(kind, details or {})

    if after_commit_of is not None:
        def _write_after_commit(_session):
            _write_operator_alert_now(kind, org_id, safe_details)

        # `once=True`: SQLAlchemy detaches the listener itself, after it runs.
        event.listen(after_commit_of, "after_commit", _write_after_commit, once=True)
        return

    _write_operator_alert_now(kind, org_id, safe_details)


def alert_owners_out_of_band(event_type: str, summary: str, details: dict) -> None:
    """Write an operational alert from outside any request transaction: the
    probe signals in app/main.py, which observe responses and have no session
    of their own. `event_type` is the alert's `kind`; `summary` is accepted and
    discarded -- the line's sentence is always the kind's own fixed template.

    **Never raises.** A request that was going to succeed must not fail
    because an alert could not be written; a request that was going to be
    refused must still be refused with its own status rather than a 500.
    """
    try:
        write_operator_alert(event_type, details=details)
    except Exception:
        logger.exception("Could not send the %s alert", event_type)


# ---------------------------------------------------------------------------
# Tickets on clinic teams: every audit type with its alerting decision. Both
# names are read at call time (`alert_owners`, `audit.record`), so rebinding
# them here is what every caller sees.
#
# A raise of what someone can do, by a ceiling or by a membership, alerts
# the clinic's other Masters exactly as `user.role_changed` does. A lowering
# does not (the same call as `user.enabled` above).
ALERT_SUMMARIES["user.acting_role_raised"] = (
    "{actor} raised what {username} can do from {previous} to {current} through a team change."
)
ALERTING_EVENT_TYPES = frozenset(ALERT_SUMMARIES)
NOT_ALERTED |= {
    # Team set-up and upkeep is a Master's routine work, already on the Teams
    # page where it happened; the per-person acting-role rows carry the one
    # alert that matters (`user.acting_role_raised`).
    "team.created",
    "team.updated",
    "team.archived",
    "team.ceiling_changed",
    "team.member_added",
    "team.member_removed",
    "team.lead_changed",
    "ticket_route.changed",
    "user.acting_role_lowered",
    # Ticket movement is operational, like `ticket.status_changed` above.
    "ticket.taken",
    "ticket.assigned",
    "ticket.released",
    "ticket.moved",
    "ticket.category_changed",
    "ticket.sent_to_vendor",
    "ticket.vendor_withdrawn",
}


# ---------------------------------------------------------------------------
# Contributor badges. Both names are read at call time, as for the tickets
# block above.
#
# Leaving someone out of contributor badges, and including them again, alert
# the clinic's other enabled Masters: they are how one Master sees another
# re-include a sock account or exclude an honest colleague, and they are
# rare. The switch and the clinic's own levels are clinic policy, shown on
# the tab with who set them and when, so they do not alert.
ALERT_SUMMARIES["contributors.account_excluded"] = "{actor} left {username} out of contributor badges."
ALERT_SUMMARIES["contributors.account_included"] = "{actor} included {username} in contributor badges again."
ALERTING_EVENT_TYPES = frozenset(ALERT_SUMMARIES)
NOT_ALERTED |= {
    "contributors.setting_changed",
    "contributors.thresholds_changed",
}

# Bonus credits: every award is on the clinic's Awarded list with who gave it,
# when and why, and in the Logs tab. Not alerted.
NOT_ALERTED |= {
    "contributors.credits_awarded",
}


# Self-service password reset: a person asking for their own
# link, sent only to their own inbox. Not alerted -- a Master can do nothing
# with it, and it would reach them every time someone forgets a password. The
# audit trail records it (actor = the account itself).
NOT_ALERTED |= {
    "user.password_reset_requested",
}

# A person changing their own password, which ends their
# other sessions. Not alerted, for the same reason: it is the person's own
# action on their own account. The audit trail records it.
NOT_ALERTED |= {
    "user.password_changed",
}

# The same route refused, because the
# sign-in service did not confirm a recent password change. Nothing changed; the
# audit trail records it. Not alerted (security automation stays quiet).
NOT_ALERTED |= {
    "user.password_changed_refused",
}

# Scheduled closures: the hourly pass closing an office on its approved day, and a steward cancelling a closing day.
# Operational, like change_request.approved: the closure was already decided and is on the record and the history.
NOT_ALERTED |= {
    "scheduled_closure.applied",
    "scheduled_closure.cancelled",
    "scheduled_closure.dropped",
}

# A person signing their own account out on every device (POST /me/sign-out-everywhere). Not
# alerted, like user.password_changed: it is the person's own action on their own account. The audit trail records
# it. A Master signing someone out is user.sessions_revoked, which still alerts.
NOT_ALERTED |= {
    "user.signed_out_everywhere",
}

# A person linking or unlinking their own Microsoft work account (from a full password and
# code sign-in), and a refused link finish. Not alerted, like user.password_changed: the person's own action on their
# own account; security automation stays quiet. The audit trail records each.
NOT_ALERTED |= {
    "user.sign_in_link_added",
    "user.sign_in_link_removed",
    "user.sign_in_link_refused",
}

# Directory sources (app/sources/): an administrator seeding a clinic's directory from the server's shell, and a
# sync filing a source's suggestions in the review queue. Directory maintenance, not a security event: each added
# office and each suggestion is in the clinic's history and queue, and the audit trail records the counts.
NOT_ALERTED |= {
    "directory.seeded",
    "directory.source_synced",
}

# A Master loading the clinic's own spreadsheet: directory maintenance, like the seed. Each added office is in the
# clinic's history with an Undo point, and the audit trail records the counts. The download of the same list is a
# routine Master action, like the activity log's: the audit trail records it.
NOT_ALERTED |= {"directory.list_loaded", "directory.list_exported"}

# The map's switch and the specialty links switch turned on or off, and the clinic's name changed, from the server's
# shell (`python -m app.admin org map`, `org specialty-links`, `org name`): what the clinic's pages show changes, not who can sign in or what they may do.
# Recorded in the clinic's Logs; not alerted.
NOT_ALERTED |= {
    "organization.map_switched",
    "organization.specialty_links_switched",
    "organization.renamed",
}
