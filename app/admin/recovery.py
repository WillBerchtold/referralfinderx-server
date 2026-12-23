"""`python -m app.admin recover`: get a clinic back into an account it cannot
unlock itself (docs/locked-out.md).

Every applied change happens in this order, so nothing changes without a
record and a failure always leaves a trace:

1. **Intent.** An `admin_actions` row (`outcome='started'`: who ran it, the
   reason, the action, the account) is committed on its own. The audit write
   is then tried and rolled back, so a database that cannot take the audit
   row refuses here, before anything else changes (fail closed).
2. **Provider.** The sign-in service call, if the action has one: Supabase's
   own password recovery (it mails the person a one-time link), or clearing
   the second factors.
3. **User change, audit row, alert**, in one transaction: the `users` change;
   a `user.breakglass` row in the clinic's Logs (`usage_events`: the action,
   the administrator's name, the reason, never a secret), which alerts the
   clinic in the app (`app/alerts.py`); and the `admin_actions` row marked
   completed.
4. **Mail.** A notice to everyone the alert reached, by the API's own mailer.

If step 2 fails, the intent row is marked failed and nothing else changed. If
step 3 fails after step 2, the row is marked failed and the command says the
sign-in service change was made but not recorded locally.

Disable and enable suspend and restore the account locally (`disabled_at`),
as the clinic's own Masters do; the sign-in service account is not banned.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .. import alerts, audit, emailer, engine_user, sign_in_links, teams_access, ticket_flow, user_sessions
from ..auth_provider import AuthProvider as Provider
from ..auth_provider import ProviderError
from ..clinic_people import clinic_people
from ..models import AdminAction, Organization, Role, User
from .common import Failed, Refused, check_actor, check_reason, check_slug, db_now, mailable

COMMAND = "recover"
DISABLE = "disable"
SETUP_LINK = "setup-link"
ACTIONS = ("reset-password", "reset-mfa", "enable", DISABLE, "promote-master", SETUP_LINK)
#: The audit row's `action`, which `app/alerts.py` turns into words.
ACTION_ATTR = {"reset-password": "password_reset", "reset-mfa": "mfa_reset",
               "enable": "enabled", DISABLE: "disabled", "promote-master": "promoted_master",
               SETUP_LINK: "setup_link"}
EVENT = "user.breakglass"
AUDIT_SOURCE = "admin_command"

LAST_MASTER = ("A clinic needs at least one enabled Master. Make someone else a Master first, "
               "then change this account.")


@dataclass
class Request:
    org: str
    username: str
    action: str
    reason: str
    actor: str
    apply: bool = False
    show_link_once: bool = False
    redirect_to: str | None = None
    # setup-link only: the person's work address, replacing the account's sign-in address first.
    email: str | None = None


def resolve_org(db: Session, slug: str) -> Organization:
    org = db.query(Organization).filter(Organization.slug == check_slug(slug)).first()
    if org is None or org.kind != "tenant":
        raise Refused(f"There is no clinic {slug!r}.")
    return org


def resolve_target(db: Session, org: Organization, username: str) -> User:
    target = db.query(User).filter(User.org_id == org.id, User.username == (username or "").strip()).first()
    if target is None:
        raise Refused(f"There is no account {username!r} at {org.name}.")
    if engine_user.is_engine_account(target):
        raise Refused("That is the organization's system account; it is never recovered.")
    return target


def _counts_as_master(person: User, now: datetime) -> bool:
    if not teams_access.is_master(person) or person.disabled_at is not None:
        return False
    expires = person.expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            return False
    return True


def check_not_last_master(db: Session, action: str, target: User, *, lock: bool = False) -> None:
    """A disable never leaves a clinic with no enabled Master. Checked before
    anything is written, and again under the Master rows' lock right before
    the change (as PATCH /users does)."""
    if action != DISABLE:
        return
    now = datetime.now(timezone.utc)
    if not _counts_as_master(target, now):
        return
    query = clinic_people(db, target.org_id).filter(teams_access.master_clause(target.org_id)).order_by(User.id)
    if lock:
        db.flush()
        query = query.with_for_update().populate_existing()
    if not [p for p in query.all() if p.id != target.id and _counts_as_master(p, now)]:
        raise Refused(LAST_MASTER)


def check_action_allowed(req: Request, target: User) -> None:
    if req.action not in ACTIONS:
        raise Refused(f"{req.action!r} is not a recover action: one of {', '.join(ACTIONS)}.")
    if req.action in ("reset-password", "reset-mfa", SETUP_LINK) and target.disabled_at is not None:
        raise Refused(f"{target.username!r} is disabled. Enable it first.")
    if req.action == DISABLE and target.disabled_at is not None:
        raise Refused(f"{target.username!r} is already disabled.")
    if req.action == "enable" and target.disabled_at is None:
        raise Refused(f"{target.username!r} is already enabled.")
    if req.action == "promote-master" and teams_access.is_master(target):
        raise Refused(f"{target.username!r} is already a Master.")
    if req.action == "reset-password" and not req.show_link_once and not mailable(target.auth_email):
        raise Refused(f"{target.username!r} has no mailbox the sign-in service can write to. "
                      "Run it again with --show-link-once to see a one-time link to hand over in person.")


def _person(target: User) -> str:
    return (target.display_name or "").strip() or target.username


def alerted_line(org: Organization, alerted: int) -> str:
    if alerted == 0:
        return f"nobody else at {org.name} can be alerted"
    return f"{alerted} {'person' if alerted == 1 else 'people'} at {org.name} will be alerted"


def describe(req: Request, target: User, org: Organization, provider: Provider, alerted: int) -> str:
    """What `--apply` would do, in plain words. Never a credential."""
    who = f"{_person(target)} ({target.username}) at {org.name}"
    if req.action == "reset-password":
        what = (f"Shows a one-time recovery link for {who} here, once"
                if req.show_link_once else
                f"Asks {provider.name} to mail {who} a password recovery link")
        what += ", and signs them out everywhere"
    elif req.action == "reset-mfa":
        what = f"Removes every second factor for {who} and signs them out everywhere"
    elif req.action == "enable":
        what = f"Switches sign-in back on for {who}"
    elif req.action == DISABLE:
        what = f"Turns off sign-in for {who} and signs them out everywhere"
    elif req.action == SETUP_LINK:
        address = req.email.strip().lower() if req.email else target.auth_email
        changed = req.email and address != (target.auth_email or "").lower()
        what = (f"Changes the sign-in address of {who} from {target.auth_email} to {address}, and shows a "
                if changed else "Shows a ")
        what += (f"single-use setup link for {who if not changed else 'them'} here, once, which links the account "
                 f"to whoever opens it signed in with their organization's account at {address}; signs them out "
                 "everywhere")
    else:
        what = f"Makes {who} a Master"
    return f"{what}; {alerted_line(org, alerted)}."


def _details(req: Request, target: User, **extra) -> dict:
    return {"action": ACTION_ATTR[req.action], "subject_id": target.id, "username": target.username,
            "admin": req.actor, "reason": req.reason, "source": AUDIT_SOURCE, **extra}


def _mark(db: Session, row_id: int, outcome: str, failure: str | None = None) -> None:
    row = db.get(AdminAction, row_id)
    row.outcome = outcome
    row.failure = failure
    row.finished_at = datetime.now(timezone.utc)
    db.commit()


def _audit_writable(db: Session, req: Request, target: User) -> None:
    """Write the audit row and roll it back: proof the Logs can take it before
    the sign-in service changes anything (fail closed)."""
    try:
        with db.begin_nested() as savepoint:
            audit.record(db, target, EVENT, **_details(req, target))
            db.flush()
            savepoint.rollback()
    except Exception as exc:  # noqa: BLE001 -- any failure here refuses the change
        db.rollback()
        raise Refused(f"The clinic's audit log cannot be written ({type(exc).__name__}), so nothing was "
                      "changed. Fix the database first.") from None


@dataclass
class Result:
    alerted: int = 0
    mailed: int = 0
    factors_removed: int = 0


def apply(db: Session, req: Request, org: Organization, target: User, provider: Provider,
          show_link: Callable[[str], None] | None = None) -> Result:
    # 1. Intent, committed on its own.
    try:
        intent = AdminAction(org_id=org.id, target_user_id=target.id, target_username=target.username,
                             command=COMMAND, action=req.action, actor=req.actor, reason=req.reason,
                             outcome="started")
        db.add(intent)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise Refused(f"The intent could not be recorded ({type(exc).__name__}); nothing was changed.") from None
    intent_id = intent.id
    _audit_writable(db, req, target)

    # 2. The sign-in service.
    result = Result()
    link = None
    try:
        if req.action == "reset-password":
            if req.show_link_once:
                link = provider.recovery_link(target.auth_email, redirect_to=req.redirect_to)
            else:
                provider.send_recovery(target.auth_email, redirect_to=req.redirect_to)
        elif req.action == "reset-mfa":
            result.factors_removed = provider.clear_factors(target.auth_subject)
    except ProviderError as exc:
        db.rollback()
        _mark(db, intent_id, "failed", f"sign-in service: {exc}"[:500])
        raise Failed(f"{provider.name} refused: {exc}. The intent is recorded as failed; nothing else "
                     "changed.") from None

    # 3. The user change, the audit row and the alert, in one transaction.
    try:
        extra = {}
        if req.action == SETUP_LINK:
            if req.email:
                address, problem = sign_in_links.check_address(db, target, req.email)
                if problem is not None:
                    raise Refused(problem)
                extra["address_changed"] = address != (target.auth_email or "").strip().lower()
                target.auth_email = address
            link = sign_in_links.issue(db, target, issued_by=None, frontend_url=provider.settings.frontend_url,  # type: ignore[attr-defined]
                                       hours=provider.settings.setup_link_hours)  # type: ignore[attr-defined]  # a provider with setup links has settings
            target.sessions_valid_from = db_now(db)
        elif req.action in ("reset-password", "reset-mfa"):
            target.sessions_valid_from = db_now(db)
        elif req.action == DISABLE:
            check_not_last_master(db, req.action, target, lock=True)
            ticket_flow.apply_person_change(db, target, disabled=True, actor=None)
        elif req.action == "enable":
            target.disabled_at = None
        elif req.action == "promote-master":
            target.role = Role.owner
        db.flush()
        recipients = alerts.recipients(db, target, EVENT)
        audit.record(db, target, EVENT, **_details(req, target, **extra))
        row = db.get(AdminAction, intent_id)
        row.outcome, row.finished_at = "completed", datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _mark(db, intent_id, "failed", f"local change: {type(exc).__name__}")
        done = " The sign-in service change was made." if req.action in ("reset-password", "reset-mfa") else ""
        if isinstance(exc, Refused):
            raise Failed(f"{exc}{done} Nothing was changed here; the intent is recorded as failed.") from None
        raise Failed(f"The local change could not be saved ({type(exc).__name__}).{done} The intent is "
                     "recorded as failed.") from None
    result.alerted = len(recipients)

    if req.action in ("reset-password", "reset-mfa", DISABLE, SETUP_LINK):
        user_sessions.sign_out_everywhere(db, target)

    # 4. Mail: the same sentence the alert shows, to everyone it reached.
    summary = alerts.summarize(target, EVENT, _details(req, target))
    for person in recipients:
        if person.email and emailer.send_admin_notice(person.email, summary, org_name=org.name):
            result.mailed += 1

    if link is not None and show_link is not None:
        show_link(link)
    return result


@dataclass
class MasterLine:
    username: str
    enabled: bool
    factors: str
    signed_in: str
    address: str
    name: str


def masters_status(db: Session, org: Organization, provider: Provider, *,
                   advanced: bool = False) -> list[MasterLine]:
    """Every Master of the clinic, enabled or not, with its second-factor
    count from the sign-in service and its first sign-in here; with
    `advanced`, its enabled Advanced people instead. Reads only."""
    role = Role.steward if advanced else Role.owner
    people = clinic_people(db, org.id).filter(User.role == role).order_by(User.username).all()
    return [MasterLine(username=m.username, enabled=m.disabled_at is None,
                       factors=provider.factor_count(m.auth_subject),
                       signed_in="yes" if m.first_signed_in_at else "not yet",
                       address=m.auth_email or "none", name=_person(m))
            for m in people if not (advanced and m.disabled_at is not None)]


def prepare(db: Session, req: Request) -> tuple[Organization, User]:
    """Every check that needs no change: the names, the reason, the account and the action."""
    req.actor = check_actor(req.actor)
    req.reason = check_reason(req.reason)
    org = resolve_org(db, req.org)
    target = resolve_target(db, org, req.username)
    check_action_allowed(req, target)
    check_not_last_master(db, req.action, target)
    return org, target


def preview(db: Session, req: Request, org: Organization, target: User, provider: Provider) -> str:
    """What `--apply` would do; refused up front when the provider cannot do it at all."""
    setup_links = getattr(provider, "uses_setup_links", False)
    if req.action == SETUP_LINK and not setup_links:
        raise Refused("setup-link is for an installation that signs in with its own identity system "
                      "(AUTH_PROVIDER=oidc). Use reset-password or reset-mfa.")
    if req.email and req.action != SETUP_LINK:
        raise Refused("--email goes with setup-link only.")
    if req.action == SETUP_LINK and req.email:
        _address, problem = sign_in_links.check_address(db, target, req.email)
        if problem is not None:
            raise Refused(problem)
    elif req.action == SETUP_LINK and not target.auth_email:
        raise Refused(f"{target.username!r} has no work address to link. Run it again with --email and the "
                      "person's work address.")
    elif req.action == SETUP_LINK and sign_in_links.is_made_up(target.auth_email):
        raise Refused(f"{target.username!r} signs in under a made-up address ({target.auth_email}), from when "
                      "this installation signed in with usernames; nobody can sign in with it. Run it again with "
                      "--email and the person's work address.")
    if setup_links and req.action in ("reset-password", "reset-mfa"):
        raise Refused("This installation signs in with its own identity system: there is no password or second "
                      "factor here to reset. Use setup-link to give the person a new setup link; the second step "
                      "is reset at your organization's identity system.")
    if req.action == "reset-password" and not provider.has_passwords:
        raise Refused(f"{provider.name[:1].upper()}{provider.name[1:]} keeps no passwords, so there is no "
                      "password to reset. Use reset-password with a sign-in service.")
    return describe(req, target, org, provider, alerts.recipient_count(db, target, EVENT))
