"""Creating notifications.

The one rule that makes this worth having: **a notification is written in the
same transaction as the thing it announces.** `create_notification` adds a row
to the caller's session and does not commit, exactly like `audit.record` -- so a
decision and the message telling the submitter about it either both land or
neither does. A separate commit would allow a change request to be approved
while the notification announcing it was lost, which is the failure mode that
makes a notification system worse than no notification system: the user learns
to distrust an inbox that is sometimes silent about things that happened.

Two validations, both of which raise rather than write a degraded row:

1. `type` is checked against NOTIFY_TYPES. A typo would write a notification the
   client has no rendering for, which reaches the user as a blank toast or as
   nothing at all -- the action looks announced and is not. Same reasoning as
   ADMIN_EVENT_TYPES in audit.py.
2. `payload` is bounded after serialization, because serialization is what
   reaches the column and what every later read loads back. Measured the same
   way as MAX_PAYLOAD_CHARS and MAX_SAVED_FILTER_CHARS in schemas.py.

Both raise ValueError, not HTTPException. These are programming errors in a
caller, not bad input from a client -- by the time this is reached the request
body has already been through pydantic. A caller that can build an unbounded
payload (a bulk change across fifty offices, say) is responsible for trimming it
before it gets here; see `_notify_submitter` in routers/change_requests.py.
"""
import json

from .models import Notification

# What the client knows how to render. Adding a type here is half the change --
# the other half is the frontend learning to display it, so the two move
# together and this list is what they agree on.
#
# `change_request_approved` / `change_request_rejected` are live (see
# routers/change_requests.py). `ticket_reply` / `ticket_status_changed` are
# allowed here so the ticket code can call `create_notification` directly
# without editing this set.
#
# `security_alert` is the one type addressed to Master accounts rather than to
# whoever's work it concerns. Written by app/alerts.py; its payload carries the
# whole readable sentence, so adding an event to the alerting set never needs a
# second edit here or in the client.
NOTIFY_TYPES = frozenset({
    "change_request_approved",
    "change_request_rejected",
    "ticket_reply",
    "ticket_status_changed",
    "security_alert",
    # The daily sweep (app/phi_sweep.py) clearing a field that looked like
    # patient information. Payload carries the field, the office and the
    # matched rule/label names -- never the removed text. See phi_sweep.py.
    "phi_removed",
    # A batch nudge producer (the ages seed, say) raising open nudges
    # across the clinic in one run. Payload carries only the count and the
    # worklist deep link (`worklistLink("ages_to_confirm")`) -- never a note
    # or an office name. The app renders it with an "Open the list" action.
    "nudges_waiting",
    # Tickets on clinic teams: five types. Each payload carries ids and codes only
    # (TICKET_PAYLOAD_KEYS below); the client builds every sentence, and
    # GET /notifications resolves `team_name` and `actor_name` when read.
    "ticket_new",
    "ticket_moved_in",
    "ticket_escalated",
    "ticket_assigned",
    "team_access_changed",
    # Contributor badges: one pop-up when someone reaches a new level. Payload is
    # `{"tier": n}` only -- the client builds the words.
    "contributor_tier_reached",
    # Training: a Master's nudge
    # to take the guided tour, one per person per day, never automatic.
    # Payload is ids only (TICKET_PAYLOAD_KEYS below): `actor_id`, the Master
    # (or, from a maintenance session, the clinic's support
    # identity). The client renders one fixed sentence, shown as from that
    # Master; GET /notifications resolves `actor_name` when read.
    "training_nudge",
    # The data hygiene engine checked a request. One per returned job, to the
    # submitter and the clinic's Advanced users. Payload `{request_id, change_type, offices,
    # office_count, author_name: "Data hygiene engine", text}`; the client prints `text` as
    # written and the signature from `author_name`.
    "request_checked",
})

# For the seven ticket and team types (and the training nudge), the keys a
# payload may carry -- ids and codes, never `subject`, `body`, a note, a team's name, a
# person's name or a mark. Other types keep the size bound only.
_TICKET_KEYS = frozenset({
    "ticket_id", "number", "category", "team_id", "actor_id", "reason", "status",
    "previous", "current", "quiet",
})
TICKET_PAYLOAD_KEYS: dict[str, frozenset] = {
    "ticket_new": _TICKET_KEYS,
    "ticket_moved_in": _TICKET_KEYS,
    "ticket_escalated": _TICKET_KEYS,
    "ticket_assigned": _TICKET_KEYS,
    "ticket_reply": _TICKET_KEYS,
    "ticket_status_changed": _TICKET_KEYS,
    "team_access_changed": _TICKET_KEYS,
    # Ids only -- who nudged. Registered here, beside the
    # ticket types, so the key check refuses anything else before write and
    # GET /notifications resolves the actor's name.
    "training_nudge": frozenset({"actor_id"}),
}

# Matches MAX_AUDIT_DETAILS_CHARS in audit.py, and for the same reason: these
# payloads are small and server-built, so this is a backstop against a future
# caller passing something unbounded rather than a limit real content will meet.
MAX_NOTIFICATION_PAYLOAD_CHARS = 2_000


def create_notification(db, user_id: str, type: str, payload: dict) -> Notification:
    """Queue a notification for `user_id`. Does not commit.

    The caller's own commit is what makes this atomic with the action being
    announced. Returns the row so a caller that needs its id after a flush has
    it, though nothing does today.

    `type` shadows the builtin. That is deliberate and load-bearing: this
    signature is called by keyword elsewhere, so renaming the parameter to
    `type_` or `kind` would break it. The builtin is not used in this module.

    NOTE ON `user_id`: annotated `str`, not `int`. `User.id` is a UUID string
    (see models.py) -- every foreign key to it in this codebase is a
    `Column(String, ForeignKey("users.id"))`. Annotating `int` here would invite
    a caller to coerce a UUID with `int()` and crash.
    """
    if type not in NOTIFY_TYPES:
        raise ValueError(f"Unknown notification type {type!r}")
    allowed = TICKET_PAYLOAD_KEYS.get(type)
    if allowed is not None and set(payload) - allowed:
        # A key off the allow-list is a programming error (a subject or a
        # name about to be copied into someone's bell), refused before write.
        raise ValueError(f"Notification payload for {type!r} carries keys off its allow-list")

    # `default=str` so a datetime in a payload is measured rather than raising
    # here -- the JSON column serializes it the same way.
    if len(json.dumps(payload, default=str)) > MAX_NOTIFICATION_PAYLOAD_CHARS:
        raise ValueError(
            f"Notification payload exceeds {MAX_NOTIFICATION_PAYLOAD_CHARS} characters"
        )

    notification = Notification(user_id=user_id, type=type, payload=payload)
    db.add(notification)
    return notification
