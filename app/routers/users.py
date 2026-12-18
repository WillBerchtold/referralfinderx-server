"""User management, for the Master role only. Creating a user here both pre-provisions
their `users` row AND creates their sign-in account through the configured
sign-in provider (app/auth_provider/; for Supabase, its Admin API), in one
step -- no separate trip to the provider's dashboard to grant them access.

Accounts are identified by a `username`, not a real email address -- the app
never needs to actually deliver mail to onboard someone. Supabase Auth still
requires an email-shaped identity internally, so locally-provisioned accounts
get a synthetic one derived from the username (see AUTH_EMAIL_DOMAIN below);
a real `email` field is optional and purely for future contact-info use, not
used as their login identity.

Two provisioning modes for the Supabase Auth side, controlled by
SUPABASE_EMAIL_PROVISIONING:
- Off (default): create the auth account locally -- either revealing a
  generated temporary password, or a one-time setup link, per the caller's
  choice (see UserCreate.provisioning) -- with no outbound email at all. A
  new sending domain's mail can be dropped silently by a clinic's mail
  gateway, and this mode does not depend on delivery.
- On (SUPABASE_EMAIL_PROVISIONING=1): the real-email invite flow. Requires a
  real `email` on the user being created.
"""
import logging
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import (
    audit,
    auth_provider,
    emailer,
    engine_user,
    markup_guard,
    sign_in_links,
    teams_access,
    ticket_flow,
    user_sessions,
)
from ..auth import require_role
from ..auth_provider.supabase import IDENTITY_HELD, SIGN_IN_SERVICE_FAILED  # noqa: F401 -- the routes' fixed words
from ..clinic_people import clinic_people
from ..db import get_db
from ..mail_address import checked_address
from ..models import (
    Organization,
    Role,
    SupportTicket,
    Team,
    TeamMember,
    User,
)
from ..schemas import (
    ResetPasswordIn,
    ResetPasswordOut,
    UserCreate,
    UserCreateOut,
    UserOut,
    UserUpdate,
    UserUpdateOut,
)
from ..unique_clash import is_unique_violation

logger = logging.getLogger(__name__)

# The account's unique keys, by the migrations' names and create_all's:
# username, email, the sign-in address and the sign-in subject.
ACCOUNT_KEYS = ("uq_users_username", "users_username_key", "users_email_key", "uq_users_auth_email",
                "users_auth_email_key", "users_auth_subject_key")

router = APIRouter(prefix="/users", tags=["users"])

SUPABASE_EMAIL_PROVISIONING = os.environ.get("SUPABASE_EMAIL_PROVISIONING") == "1"
# Where a generated setup/recovery link should redirect back to (the frontend
# app) -- must also be added to the project's Auth "Additional Redirect URLs"
# in the Supabase dashboard, or Supabase will reject/ignore it.
FRONTEND_URL = os.environ.get("FRONTEND_URL", "").rstrip("/")
# Never a real deliverable domain -- just a stable namespace for the
# synthetic identity Supabase Auth needs behind a username-only account.
AUTH_EMAIL_DOMAIN = "users.referralfinderx.internal"

def _synthetic_auth_email(username: str) -> str:
    return f"{username}@{AUTH_EMAIL_DOMAIN}"


DUPLICATE_EMAIL = "That email is already used by another account."


def _email_in_use(db: Session, email: str | None, *, except_user_id: str | None = None) -> bool:
    """Whether any account already has `email` as its contact email or its
    sign-in email, ignoring case. `users.email` and `users.auth_email` are
    both unique, so a second account with the address would only fail later,
    at the insert -- after Supabase already holds a new sign-in account.

    `except_user_id` leaves one account out: `PATCH /me` asks
    whether any OTHER row holds the address, so a person may always set their
    contact email to their own sign-in address."""
    if not email:
        return False
    email = email.strip().lower()
    q = db.query(User.id).filter(
        or_(func.lower(User.email) == email, func.lower(User.auth_email) == email),
    )
    if except_user_id is not None:
        q = q.filter(User.id != except_user_id)
    return q.first() is not None


# The one answer for a contact email that cannot be used -- not one plain address, or already some account's
# contact or sign-in address -- so POST /users does not say which (a distinct "already used by another account"
# answer would reveal addresses across clinics). The same words PATCH /me uses.
EMAIL_NOT_USABLE = "That email address cannot be used for this account"


def _is_synthetic_auth_email(auth_email: str | None) -> bool:
    """Whether this account signs in under its username rather than a mailbox.

    The distinction decides what a rename means. Accounts provisioned locally
    hold {username}@AUTH_EMAIL_DOMAIN as their Supabase identity, so the
    username *is* their sign-in name and moving one has to move the other.
    Accounts on the legacy email-invite flow hold a real address instead.
    """
    return bool(auth_email) and auth_email.endswith(f"@{AUTH_EMAIL_DOMAIN}")


def _mail_sender(db: Session, actor: User, username: str) -> dict:
    """What a setup or recovery mail prints about who sent it and which
    username it is for. The Master's own display name (or username) and
    their organization's name; the mailer folds, length-limits and
    identifier-checks both, and drops either one that fails rather than
    blocking the mail."""
    org = db.get(Organization, actor.org_id) if actor.org_id else None
    return {
        "username": username or "",
        "invited_by": (actor.display_name or "").strip() or actor.username or "",
        "org_name": (org.name if org is not None else "") or "",
    }


# --- the last Master -----------------------------------------------------------

LAST_MASTER = ("A clinic needs at least one enabled Master. Make someone else a Master first, "
               "then change this account.")


def _counts_as_master(person: User, now: datetime) -> bool:
    """An enabled, signing-in Master: granted `Role.owner`, not disabled, not
    past an expiry."""
    if not teams_access.is_master(person) or person.disabled_at is not None:
        return False
    expires = person.expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            return False
    return True


def _refuse_if_last_master(db: Session, target: User, *, lock: bool) -> None:
    """Refuse (409) a demotion, disable or delete of `target` that would leave
    its clinic with no enabled Master.

    The self-checks on these routes never covered two Masters changing each
    other at the same moment: each saw the other still a Master, and both
    committed. With `lock`, the clinic's Master rows are taken `FOR UPDATE`, in
    id order (so two such requests cannot deadlock) and re-read, before the
    count: the second request waits for the first to commit and then counts
    what it wrote. On SQLite (one writer) the lock clause is left out by the
    dialect and the count alone decides. Called once without the lock before
    anything moves (the plain answer, and no sign-in service call is made for
    a change that would be refused), and once with it right before the
    change is applied."""
    now = datetime.now(timezone.utc)
    if not _counts_as_master(target, now):
        return
    query = clinic_people(db, target.org_id).filter(teams_access.master_clause(target.org_id)).order_by(User.id)
    if lock:
        db.flush()  # the caller's own edits must survive the re-read under the lock
        query = query.with_for_update().populate_existing()
    others = [p for p in query.all() if p.id != target.id and _counts_as_master(p, now)]
    if not others:
        raise HTTPException(409, LAST_MASTER)


# --- teams ---------------------------------------------------------------------

MAX_TEAMS_PER_PERSON = 10
MAX_MEMBERS_PER_TEAM = 200


def _team_ids_for(db: Session, org_id: str, team_ids, *, new_person: bool) -> list[str]:
    """Validates a request's `team_ids`: each an active team of kind `team`
    or `all_staff` in the caller's clinic, else the identical 400; All staff
    takes no new members. Returns them deduplicated, in order."""
    out: list[str] = []
    for tid in team_ids or []:
        team = db.query(Team).filter(Team.org_id == org_id, Team.id == str(tid)).first()
        if team is None or team.archived_at is not None or team.kind not in teams_access.WORKING_KINDS:
            raise HTTPException(400, "That team was not found")
        if team.kind == "all_staff" and new_person:
            raise HTTPException(409, "All staff takes no new members. Place people on a team.")
        if team.id not in out:
            out.append(team.id)
    if len(out) > MAX_TEAMS_PER_PERSON:
        raise HTTPException(409, f"A person can be on at most {MAX_TEAMS_PER_PERSON} teams.")
    for tid in out:
        count = db.query(func.count(TeamMember.user_id)).filter(TeamMember.team_id == tid).scalar()
        if db.get(Team, tid).kind == "team" and count >= MAX_MEMBERS_PER_TEAM:
            raise HTTPException(409, f"A team can have at most {MAX_MEMBERS_PER_TEAM} members.")
    return out


def _team_change_records(db: Session, actor: User, target: User, change: dict) -> None:
    """The membership audit rows and the one `team_access_changed` note of a
    `team_ids` change (sections 6.2, 11.3). A granted-role change keeps
    `user.role_changed` and writes no `user.acting_role_*` row of its own."""
    from ..notifications import create_notification

    before = change["before"].get(target.id)
    after = change["after"].get(target.id)
    joined, left = change.get("joined", []), change.get("left", [])
    for tid in joined:
        audit.record(db, actor, "team.member_added", team_id=tid, subject_id=target.id)
    for tid in left:
        audit.record(db, actor, "team.member_removed", team_id=tid, subject_id=target.id)
    if (joined or left or before != after) and target.id != actor.id and target.disabled_at is None:
        payload = {"actor_id": actor.id, "reason": "membership" if (joined or left) else "role_changed"}
        if before is not None:
            payload["previous"] = before.value
        if after is not None:
            payload["current"] = after.value
        create_notification(db, target.id, ticket_flow.NOTIFY_TEAM_ACCESS, payload)


@router.get("", response_model=list[UserOut])
def list_users(db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner))):
    # `clinic_people` is the one query every roster uses.
    people = clinic_people(db, user.org_id).order_by(User.created_at).all()
    return [UserOut.model_validate(person) for person in people]


@router.post("", response_model=UserCreateOut, status_code=201)
def create_user(
    body: UserCreate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner)),
):

    # Usernames are the sign-in name, unique across every clinic, so a taken one has to be said (an accepted
    # trade: the username is not secret the way a person's mailbox is).
    if db.query(User).filter(User.username == body.username).first() is not None:
        raise HTTPException(409, f"A user with username {body.username!r} already exists")
    # Before Supabase is touched, so a duplicate never leaves a sign-in
    # account behind with no local row.
    # One neutral answer, the same 422 for an address that is not one plain address and
    # for one any account already holds, so the route no longer names another clinic's address as registered.
    if body.email is not None and (checked_address(body.email) is None or _email_in_use(db, body.email)):
        raise HTTPException(422, EMAIL_NOT_USABLE)

    auth_subject: str | None = None
    temp_password: str | None = None
    setup_link: str | None = None
    auth_email: str | None = None

    if body.provisioning == "email" and not body.email:
        raise HTTPException(400, "An email address is required to email the invite")

    # Below Master, `team_ids` is required once
    # the clinic is on teams. Checked before Supabase is touched.
    wanted_teams = _team_ids_for(db, user.org_id, body.team_ids, new_person=True)
    if not teams_access.rank_at_least(body.role, Role.owner) and not wanted_teams             and teams_access.clinic_uses_teams(db, user.org_id):
        raise HTTPException(422, "Choose at least one team. Everyone below Master is on a team.")

    provider = auth_provider.current()
    if provider.uses_setup_links:
        # The clinic's own identity system (AUTH_PROVIDER=oidc): the account is kept with no identity linked,
        # and a single-use setup link (issued below, once the row exists) links the person who opens it --
        # signed in with this very address -- to it. No password, no account at the identity system to create.
        if body.provisioning not in ("link", "email"):
            raise HTTPException(422, auth_provider.oidc.PASSWORDS_OFF)
        if not body.email:
            raise HTTPException(422, "Add the person's work address: they sign in with their organization's "
                                     "account at that address.")
        auth_email = body.email.strip().lower()
        if sign_in_links.is_made_up(auth_email):
            raise HTTPException(422, sign_in_links.MADE_UP_MESSAGE)
    elif SUPABASE_EMAIL_PROVISIONING:
        if not body.email:
            raise HTTPException(400, "A real email address is required while SUPABASE_EMAIL_PROVISIONING is enabled")
        auth_email = body.email
        auth_subject = auth_provider.current().invite_account(auth_email, db=db)
    else:
        auth_email = _synthetic_auth_email(body.username)
        # "email" is the link flow plus delivery: the account, its synthetic
        # sign-in identity, and the one-time setup link are all identical --
        # the only difference is that the application emails the link (below,
        # after the commit) instead of handing it to the Master to paste.
        link_style = "link" if body.provisioning == "email" else body.provisioning
        auth_subject, temp_password, setup_link = auth_provider.current().provision(
            auth_email, link_style, db=db, frontend_url=FRONTEND_URL)

    new_user = User(
        org_id=user.org_id, username=body.username, email=body.email, auth_email=auth_email,
        display_name=body.display_name, role=body.role, auth_subject=auth_subject,
    )
    # The flush sits inside the try: it is where a unique column that raced
    # the checks above first trips, and that must answer 409, not 500.
    try:
        db.add(new_user)
        db.flush()  # so the audit record can name the account it created
        if provider.uses_setup_links:
            setup_link = sign_in_links.issue(db, new_user, issued_by=user, frontend_url=provider.settings.frontend_url,  # type: ignore[attr-defined]
                                             hours=provider.settings.setup_link_hours)  # type: ignore[attr-defined]  # a provider with setup links has settings
        audit.record(db, user, "user.created",
                     subject_id=new_user.id, username=new_user.username, role=new_user.role.value)
        if wanted_teams:
            # The memberships go through the flow like every
            # other team write (it locks, flushes and reconciles).
            ticket_flow.apply_person_change(db, new_user, team_ids=wanted_teams, actor=user)
            for tid in wanted_teams:
                audit.record(db, user, "team.member_added", team_id=tid, subject_id=new_user.id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # Only a race gets here. The sign-in account this request provisioned
        # is removed again, unless another row already claims it.
        auth_provider.current().release_unclaimed(db, auth_subject)
        # Only the account's own unique
        # keys are a 409; anything else (a foreign key in the team writes, a
        # NOT NULL) is a fault and still raises.
        if not is_unique_violation(exc, ACCOUNT_KEYS):
            raise
        if _email_in_use(db, body.email):
            raise HTTPException(422, EMAIL_NOT_USABLE)  # the same neutral answer as the check above
        raise HTTPException(409, f"A user with username {body.username!r} already exists")
    db.refresh(new_user)

    # After the commit, on purpose: the account and its link exist regardless
    # of whether the mail goes out, and a send failure degrades to the
    # copy/paste flow (email_sent=False, setup_link still in the response)
    # rather than unwinding an account Supabase already holds.
    email_sent: bool | None = None
    if body.provisioning == "email" and setup_link:
        email_sent = emailer.send_setup_email(
            body.email, setup_link, kind="invite", **_mail_sender(db, user, new_user.username),
        )

    return UserCreateOut(
        id=new_user.id, username=new_user.username, email=new_user.email, display_name=new_user.display_name,
        role=new_user.role, created_at=new_user.created_at, temporary_password=temp_password, setup_link=setup_link,
        email_sent=email_sent,
    )


@router.patch("/{user_id}", response_model=UserUpdateOut)
def update_user(
    user_id: str, body: UserUpdate, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner)),
):
    target = db.query(User).filter(User.id == user_id, User.org_id == user.org_id).first()
    if target is None:
        raise HTTPException(404, "User not found")

    if engine_user.is_engine_account(target):
        raise HTTPException(403, "engine_identity")

    # Whether this call would actually change the role, not merely whether
    # the field was sent: a body that repeats the current value is not a change.
    role_changing = body.role is not None and body.role != target.role

    if body.role is not None and target.id == user.id and body.role != Role.owner:
        raise HTTPException(400, "You can't change your own role -- have another owner do it")

    # Demoting a Master needs `team_ids` in the
    # same request, and a non-Master is never left on no team, once the clinic
    # is on teams. Validated before anything moves.
    on_teams = teams_access.clinic_uses_teams(db, user.org_id)
    new_role = body.role if body.role is not None else target.role
    wanted_teams = None
    if body.team_ids is not None:
        wanted_teams = _team_ids_for(db, user.org_id, body.team_ids, new_person=False)
        current = {m.team_id for m in db.query(TeamMember).filter(TeamMember.user_id == target.id).all()}
        for tid in wanted_teams:
            if tid not in current and db.get(Team, tid).kind == "all_staff":
                raise HTTPException(409, "All staff takes no new members. Place people on a team.")
    demoting_master = role_changing and teams_access.is_master(target)
    if on_teams and not teams_access.rank_at_least(new_role, Role.owner):
        if demoting_master and not wanted_teams:
            raise HTTPException(422, "Choose the teams this person joins. Everyone below Master is on a team.")
        if wanted_teams is not None and not wanted_teams:
            raise HTTPException(409, f"{target.display_name or target.username} would be on no team. "
                                     "Everyone below Master is on at least one team.")
    # Never the clinic's last enabled Master -- checked here, before anything moves
    # (the sign-in service included), and again under the Master rows' lock just before the change.
    # (A change to one's own account is refused by its own rules first: no self-demotion, no self-disable.)
    takes_a_master_away = target.id != user.id and (
        demoting_master or (body.disabled is True and target.disabled_at is None))
    if takes_a_master_away:
        _refuse_if_last_master(db, target, lock=False)

    # A changed display name is held to the name rule before anything moves
    # (Supabase included); the same name resent unchanged -- an older one too
    # -- still saves. The engine's signature is reserved too.
    if body.display_name is not None and body.display_name != target.display_name:
        markup_guard.check_person_name("display_name", body.display_name)

    # Renaming is settled first and in full, before any other field is touched.
    # It is the only change on this route that can fail against Supabase, and if
    # it does, nothing local may have moved -- so it goes first, where every exit
    # is still a clean one.
    previous_username = target.username
    previous_display_name = target.display_name
    renamed = body.username is not None and body.username != target.username
    sign_in_name_changed = False
    if renamed:
        # Globally, not per-org: users.username carries a plain unique
        # constraint (see models.py), and create_user checks it the same way.
        if db.query(User).filter(User.username == body.username, User.id != target.id).first() is not None:
            raise HTTPException(409, f"A user with username {body.username!r} already exists")

        if _is_synthetic_auth_email(target.auth_email):
            # This person signs in with their username, so their Supabase
            # identity has to move with it. Doing the remote call before any
            # local assignment means a failure leaves the account exactly as it
            # was, under a name they can still sign in with.
            sign_in_name_changed = True
            new_auth_email = _synthetic_auth_email(body.username)
            auth_subject = auth_provider.current().move_sign_in_name(target, new_auth_email)
            if auth_subject:
                target.auth_subject = auth_subject
            target.auth_email = new_auth_email
        # An account whose auth_email is a real mailbox keeps that identity
        # untouched. It signs in with the address, not the username: the web app
        # only derives the synthetic address for an identifier
        # with no "@" in it, so a real-mailbox account never reached Supabase by
        # username in the first place. For those accounts the username is a
        # display and lookup label only, and renaming one moves nothing about how
        # they sign in -- which is why sign_in_name_changed stays false here.
        target.username = body.username
        # Written now, so a concurrent
        # rename to the same name meets the 409 below even when a role, team
        # or disable in this body flushes (ticket_flow) before the commit's try.
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            if not is_unique_violation(exc, ("uq_users_username", "users_username_key")):
                raise
            raise HTTPException(409, f"A user with username {body.username!r} already exists")

    if body.display_name is not None:
        target.display_name = body.display_name
    if takes_a_master_away:
        _refuse_if_last_master(db, target, lock=True)  # the race of two Masters, under the lock
    team_change = None
    if body.role is not None:
        # Recorded with the level it moved *from* -- "someone is now a Master"
        # is half a story, and the half that matters for a privilege review is
        # whether that was a promotion.
        if body.role != target.role:
            audit.record(db, user, "user.role_changed", subject_id=target.id,
                         username=target.username,
                         previous=target.role.value, current=body.role.value)
        # The role, and any `team_ids` sent
        # with it, go through the flow, which locks, flushes and reconciles
        # (a lower granted role or a Master demotion can take a worker away).
        team_change = ticket_flow.apply_person_change(db, target, role=body.role, team_ids=wanted_teams,
                                                      actor=user)
    elif wanted_teams is not None:
        team_change = ticket_flow.apply_person_change(db, target, team_ids=wanted_teams, actor=user)
    if team_change is not None:
        _team_change_records(db, user, target, team_change)
    if body.analytics_excluded is not None:
        # Self-exclusion is allowed on purpose: a Master's own traffic while
        # building and testing the directory is exactly the noise this exists to
        # remove. There is no lockout risk -- this grants nothing and blocks
        # nothing, it only hides rows from one page.
        target.analytics_excluded = body.analytics_excluded
    if body.disabled is not None:
        # Same anti-lockout rule as deleting and demoting: a Master cannot shut
        # themselves out, because there may be no other Master to undo it.
        if target.id == user.id:
            raise HTTPException(400, "You can't disable your own account -- have another owner do it")
        if body.disabled:
            # Through the flow: it sets
            # disabled_at and, with it, sessions_valid_from (revoking with the
            # disable makes re-enabling a clean start rather than something
            # that quietly resurrects whatever sessions were open), then
            # flushes and reconciles the person's queues -- before the audit
            # row, so a disabled Master is never alerted about their own
            # suspension (alerts._owner_recipients re-checks disabled_at).
            ticket_flow.apply_person_change(db, target, disabled=True, actor=user)
            audit.record(db, user, "user.disabled",
                         subject_id=target.id, username=target.username)
        else:
            ticket_flow.apply_person_change(db, target, disabled=False, actor=user)
            audit.record(db, user, "user.enabled",
                         subject_id=target.id, username=target.username)

    if renamed:
        # Recorded with the name it moved *from*: after this the old username is
        # gone from the row, and "who used to be called that" is exactly the
        # question a later investigation asks of a renamed account.
        #
        # A display-name change on its own is not audited and never has been --
        # it is an ordinary profile edit anyone can make of themselves via
        # /me. But a rename that also changed the display name would otherwise
        # record half of what moved, so when they move together they ride the
        # one event.
        details = {"previous_username": previous_username, "username": target.username}
        if target.display_name != previous_display_name:
            details["previous_display_name"] = previous_display_name
            details["display_name"] = target.display_name
        audit.record(db, user, "user.renamed", subject_id=target.id, **details)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if not renamed:
            # Nothing on this route but the username has a uniqueness
            # constraint to trip, so anything else is a fault worth surfacing
            # as one rather than blaming on a name.
            raise
        # The check above catches every ordinary collision; this is the race
        # where two renames claim the same name at once. The loser is refused,
        # which for a synthetic account leaves its Supabase identity already
        # moved -- rare enough, and recoverable by renaming again, which is
        # better than a local row the person cannot sign in against.
        raise HTTPException(409, f"A user with username {body.username!r} already exists")
    db.refresh(target)
    result = UserUpdateOut.model_validate(target)
    result.sign_in_name_changed = sign_in_name_changed
    return result


@router.post("/{user_id}/sign-out-everywhere", response_model=UserOut)
def sign_out_everywhere(
    user_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner)),
):
    """End every session this account currently has open.

    The reason this endpoint exists: the access token is a stateless JWT with an
    hour's life, so the client-side sign-out breaks the refresh chain but leaves
    the token already in the browser working until it expires. On a shared clinic
    workstation, a session left open or captured could not be ended for up to an
    hour after anyone noticed. Marking the account here refuses any token issued
    before this moment on its very next request.

    Deliberately allowed against your own account -- "I left myself signed in on
    the front desk machine" is the most likely reason anyone reaches for this,
    and it costs the account holder nothing worse than signing in again.
    """
    target = db.query(User).filter(User.id == user_id, User.org_id == user.org_id).first()
    if target is None:
        raise HTTPException(404, "User not found")
    if engine_user.is_engine_account(target):
        raise HTTPException(403, "engine_identity")
    target.sessions_valid_from = datetime.now(timezone.utc)
    audit.record(db, user, "user.sessions_revoked",
                 subject_id=target.id, username=target.username)
    db.commit()
    # End the recorded sessions too, so one inside the cut-off's 60-second leeway is refused as well.
    user_sessions.sign_out_everywhere(db, target)
    db.refresh(target)
    return target


@router.post("/{user_id}/mfa/reset", response_model=UserOut)
def reset_user_mfa(
    user_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner)),
):
    """Clear someone's enrolled second factor so they can set up a new one.

    For the lost or replaced phone. Supabase TOTP has no recovery codes, so
    without this the person is locked out for good.

    Their sessions are revoked at the same time, deliberately. Removing the
    factor lowers what it takes to hold that account, and any session still open
    was established under the stronger requirement -- leaving those alive would
    mean a reset quietly widened access rather than restoring it. They enrol
    again on their next sign-in.
    """
    target = db.query(User).filter(User.id == user_id, User.org_id == user.org_id).first()
    if target is None:
        raise HTTPException(404, "User not found")
    if engine_user.is_engine_account(target):
        raise HTTPException(403, "engine_identity")
    if auth_provider.current().second_step_at_provider:
        raise HTTPException(409, auth_provider.oidc.SECOND_STEP_AT_ORGANIZATION)
    if not target.auth_subject:
        raise HTTPException(400, "This account has no linked Supabase identity yet.")

    removed = auth_provider.current().reset_factors(target.auth_subject)

    target.sessions_valid_from = datetime.now(timezone.utc)
    audit.record(db, user, "user.mfa_reset",
                 subject_id=target.id, username=target.username, factors_removed=removed)
    db.commit()
    # End the recorded sessions too, so one inside the cut-off's 60-second leeway is refused as well.
    user_sessions.sign_out_everywhere(db, target)
    db.refresh(target)
    return target


@router.post("/{user_id}/reset-password", response_model=ResetPasswordOut)
def reset_user_password(
    user_id: str, body: ResetPasswordIn = ResetPasswordIn(), db: Session = Depends(get_db),  # noqa: B008  (an empty body's default; read, never changed)
    user: User = Depends(require_role(Role.owner)),
):
    """Issue a fresh temporary password or setup link for someone who's
    locked out. Only works for accounts already linked to a Supabase auth
    account (auth_subject set) -- for the local provisioning modes that's
    true from the moment the account is created."""
    target = db.query(User).filter(User.id == user_id, User.org_id == user.org_id).first()
    if target is None:
        raise HTTPException(404, "User not found")
    # Anti-lockout, same rule as disabling: a reset ends every session the
    # account has (below), so resetting your own password would sign you out
    # on the spot -- the app's 401 handling goes to the sign-in page and the
    # screen showing the new temporary password goes with it. For a clinic's
    # only Master that is a lockout. Checked before anything is issued, so a
    # refused self-reset changes nothing and records nothing.
    if target.id == user.id:
        raise HTTPException(
            400,
            "You can't reset your own password here -- use \"Forgot password\" on the sign-in page, "
            "or ask another Master to do it",
        )
    if engine_user.is_engine_account(target):
        raise HTTPException(403, "engine_identity")
    provider = auth_provider.current()
    if provider.uses_setup_links:
        return _new_setup_link(db, user, target, body, provider)
    if body.email is not None:
        raise HTTPException(422, "A new sign-in address goes with a setup link only (AUTH_PROVIDER=oidc).")
    if not target.auth_subject:
        raise HTTPException(
            400,
            "This user has no linked Supabase account yet (they may still be on the old email-invite "
            "flow and haven't signed in). Remove and re-add them instead.",
        )

    # Emailing a reset needs somewhere to send it. The contact email is
    # optional on an account, so this is a 400 the Master can fix, not a
    # server fault.
    if body.provisioning == "email" and not target.email:
        raise HTTPException(
            400,
            "This user has no email on record. Add one on their row first, or use "
            "a setup link or temporary password instead.",
        )

    # "email" mints the same link as "link"; delivery happens after the audit
    # commit, same rationale as create_user.
    wants_link = body.provisioning in ("link", "email")
    setup_link, temporary_password = auth_provider.current().issue_reset(
        target, auth_email=target.auth_email or _synthetic_auth_email(target.username), wants_link=wants_link,
        frontend_url=FRONTEND_URL)
    result = (ResetPasswordOut(setup_link=setup_link) if wants_link
              else ResetPasswordOut(temporary_password=temporary_password))

    # A reset is what a Master reaches for when an account may be in the wrong
    # hands, so it ends every session the account already has, in the same
    # commit as the audit row (the admin command's recover
    # does the same). The bearer already in a thief's browser, and anything
    # refreshed from it, is refused from the next request (auth._usable_account
    # compares both `iat` and the session's sign-in time). At Supabase, the
    # temporary-password path also deletes the account's sessions, refresh
    # tokens included (GoTrue's admin password update logs the user out
    # everywhere); a recovery link changes nothing there until it is used.
    #
    # Only after the credential was actually issued: a failed reset leaves no
    # record claiming one happened, and signs nobody out.
    target.sessions_valid_from = datetime.now(timezone.utc)
    # The credential itself is never recorded -- only that a reset occurred, by
    # whom, and for whom. These rows are exported to CSV by /logs/export.
    audit.record(db, user, "user.password_reset",
                 subject_id=target.id, username=target.username, method=body.provisioning)
    db.commit()
    # End the recorded sessions too, so one inside the cut-off's 60-second leeway is refused as well.
    user_sessions.sign_out_everywhere(db, target)

    if body.provisioning == "email" and result.setup_link:
        result.email_sent = emailer.send_setup_email(
            target.email, result.setup_link, kind="recovery", **_mail_sender(db, user, target.username),
        )
    return result


def _new_setup_link(db: Session, user: User, target: User, body: ResetPasswordIn, provider) -> ResetPasswordOut:
    """AUTH_PROVIDER=oidc: a new single-use setup link in place of a password
    reset. Whoever opens it, signed in at the identity system with the
    account's address, becomes the account's link (a different identity than
    before replaces the old one). Every session the account has ends now,
    every older link with it, in the same commit as the audit row.

    `body.email`, when sent, is the person's work address: it replaces the
    account's sign-in address first (an account from a Supabase installation
    may hold a made-up one, which no link can be used with). The audit row
    says the address changed, never the address."""
    if body.provisioning not in ("link", "email"):
        raise HTTPException(422, auth_provider.oidc.PASSWORDS_OFF)
    if body.provisioning == "email" and not target.email:
        raise HTTPException(400, "This user has no email on record. Add one on their row first, or use a setup "
                                 "link instead.")
    address_changed = False
    if body.email is not None and body.email.strip():
        address, problem = sign_in_links.check_address(db, target, body.email)
        if problem is not None:
            raise HTTPException(409 if problem == sign_in_links.ADDRESS_IN_USE else 422, problem)
        if address != (target.auth_email or "").strip().lower():
            target.auth_email = address
            address_changed = True
    link = sign_in_links.issue(db, target, issued_by=user, frontend_url=provider.settings.frontend_url,
                               hours=provider.settings.setup_link_hours)
    target.sessions_valid_from = datetime.now(timezone.utc)
    audit.record(db, user, "user.password_reset", subject_id=target.id, username=target.username,
                 method="setup_link" if body.provisioning == "link" else "setup_link_email",
                 address_changed=address_changed)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if is_unique_violation(exc, ACCOUNT_KEYS):
            raise HTTPException(409, sign_in_links.ADDRESS_IN_USE) from None
        raise
    user_sessions.sign_out_everywhere(db, target)
    result = ResetPasswordOut(setup_link=link)
    if body.provisioning == "email":
        result.email_sent = emailer.send_setup_email(
            target.email, link, kind="invite", **_mail_sender(db, user, target.username))
    return result


# A ticket in another clinic's records may still name this account as its
# holder. before_person_delete releases only the clinic's own tickets, so the
# delete would hit the foreign key and answer 500. A composite key
# (org_id, assignee_id) cannot hold such a row; a database built from the
# models can. Refused before anything changes; the words name no other clinic.
HELD_ELSEWHERE_DELETE = ("This person is still named on a ticket this clinic cannot see. "
                         "Disable them instead, and contact ReferralFinderX support.")


@router.delete("/{user_id}", status_code=204)
def delete_user(
    user_id: str, db: Session = Depends(get_db), user: User = Depends(require_role(Role.owner)),
):
    if user_id == user.id:
        raise HTTPException(400, "You can't delete your own account -- have another owner do it")
    target = db.query(User).filter(User.id == user_id, User.org_id == user.org_id).first()
    if target is None:
        raise HTTPException(404, "User not found")
    if engine_user.is_engine_account(target):
        raise HTTPException(403, "engine_identity")
    # Every other foreign key onto users that could refuse the delete is either
    # refused above or cleared by before_person_delete below; this is the one
    # that step cannot clear (tests/test_user_delete_blockers.py lists them all).
    # The only read here that crosses a clinic, and it returns no row.
    if db.query(SupportTicket.id).filter(
            SupportTicket.assignee_id == target.id, SupportTicket.org_id != target.org_id).first():
        raise HTTPException(409, HELD_ELSEWHERE_DELETE)
    # Never the clinic's last enabled Master (two Masters deleting each other at once).
    _refuse_if_last_master(db, target, lock=False)

    # Best-effort: also remove the linked Supabase Auth account so re-adding
    # this person later starts clean, rather than tripping the "already
    # exists" path again. Resolved here but removed only after the local
    # commit below: a local delete that fails must not leave a row whose
    # sign-in account is already gone. Never blocks the local
    # removal -- if the Supabase call fails, the local row is still gone.
    auth_subject: str | None = None
    auth_subject = auth_provider.current().subject_for_delete(
        target, auth_email=target.auth_email or _synthetic_auth_email(target.username))

    # What the account owned or authored is settled by the database, not here --
    # every foreign key onto users.id declares its ON DELETE action in models.py.
    # Private rows
    # (personal notes, saved filters, notifications) cascade away; org records
    # (tickets, change requests, the activity/audit log, snapshots, office
    # attributions) survive with the reference nulled.
    #
    # Ticket threads are the one place a nulled reference would erase something
    # readers still need -- who said what.
    # `ticket_flow.before_person_delete` takes over the two name freezes (the
    # submitter's tickets and messages; live rows still resolve names live),
    # freezes the name onto their ticket events too, releases every ticket
    # they hold, moves their waiting tickets on, and clears the references
    # the database would refuse. Then the delete, the flush, and `reconcile`
    # for the teams they were on.
    org_id, target_id = target.org_id, target.id
    _refuse_if_last_master(db, target, lock=True)  # again, under the Master rows' lock
    team_ids = ticket_flow.before_person_delete(db, target, actor=user)

    # Recorded before the row goes, since after it the username is gone with it.
    # This row is also what maps the nulled references above back to a person:
    # it survives with subject_id and username intact.
    audit.record(db, user, "user.deleted",
                 subject_id=target.id, username=target.username, role=target.role.value)
    db.delete(target)
    db.flush()
    ticket_flow.after_person_delete(db, org_id, target_id, team_ids, actor=user)
    db.commit()
    if auth_subject:
        # A failed delete is logged as an error, naming the subject, so it can be retried; a later
        # POST /users for the same name clears such a leftover rather than adopting it.
        auth_provider.current().delete_account(auth_subject)
