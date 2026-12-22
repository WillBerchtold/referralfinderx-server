"""`python -m app.admin bootstrap`: the first clinic and its first Master on a
new installation (docs/first-run.md).

Refuses when the clinic already has a Master: from then on, people are added
in the app, and a lost Master is recovered with `recover`.

Applied, in order: an `admin_actions` row records the intent (committed on
its own); the sign-in provider invites the person (Supabase mails the invite
link; the development sign-in needs nothing); then, in one transaction, the
clinic (when new), its Master triage team, the Master's account, a
`user.created` row in the clinic's Logs, and the `admin_actions` row marked
completed. With the clinic's own identity system (`AUTH_PROVIDER=oidc`) the
same transaction issues a single-use setup link (app/sign_in_links.py), which
the command prints once, on a terminal, to hand to the Master.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from .. import audit, markup_guard, sign_in_links, ticket_flow
from ..auth_provider import AuthProvider as Provider
from ..auth_provider import ProviderError
from ..models import AdminAction, Organization, Role, User
from .common import EMAIL_RE, USERNAME_RE, Failed, Refused, _screen, check_org_name, check_slug, mailable

COMMAND = "bootstrap"
MAX_NAME = 120


@dataclass
class Request:
    org: str
    org_name: str
    username: str
    email: str
    name: str | None = None  # the person's name as the app shows it; without one, their username
    apply: bool = False
    redirect_to: str | None = None


def _check(req: Request) -> None:
    req.org = check_slug(req.org)
    req.org_name = check_org_name(req.org_name, "--org-name")
    _screen("admin.slug", req.org, "clinic slug")
    req.username = (req.username or "").strip()
    if not USERNAME_RE.match(req.username):
        raise Refused("--username must be lowercase letters, digits, '.', '_' or '-' (up to 64).")
    _screen("admin.username", req.username, "username")
    req.name = " ".join((req.name or "").split()) or req.username
    if len(req.name) > MAX_NAME:
        raise Refused(f"--name is longer than {MAX_NAME} characters.")
    try:
        markup_guard.check_person_name("admin.name", req.name)
    except markup_guard.MarkupRefused as exc:
        raise Refused(f"--name was refused. {exc.message}") from None
    _screen("admin.name", req.name, "person's name")
    req.email = (req.email or "").strip().lower()
    _screen("admin.email", req.email, "email")
    if not EMAIL_RE.match(req.email) or not mailable(req.email):
        raise Refused("--email must be the person's own mailbox; the invite is sent there.")


def prepare(db: Session, req: Request) -> Organization | None:
    """Every check that needs no change. Returns the clinic when it exists."""
    _check(req)
    org = db.query(Organization).filter(Organization.slug == req.org).first()
    if org is not None:
        if org.kind != "tenant":
            raise Refused(f"{req.org!r} is not a clinic.")
        if db.query(User).filter(User.org_id == org.id, User.role == Role.owner).first() is not None:
            raise Refused(f"{org.name} already has a Master. Add people in the app; a Master who is "
                          "locked out is recovered with `python -m app.admin recover`.")
    if db.query(User).filter(User.username == req.username).first() is not None:
        raise Refused(f"The username {req.username!r} is taken.")
    if db.query(User).filter(User.email == req.email).first() is not None:
        raise Refused("That email address already belongs to an account.")
    return org


def describe(req: Request, org: Organization | None, provider: Provider) -> str:
    clinic = f"the existing clinic {org.name}" if org is not None else f"a new clinic {req.org_name} ({req.org})"
    if getattr(provider, "uses_setup_links", False):
        invite = ("prints a single-use setup link here, once, for the Master to open and sign in with "
                  "their organization's account at that address")
    elif provider.sends_mail:
        invite = "asks Supabase to mail the invite to that address"
    else:
        invite = "signs in locally with that address (development sign-in)"
    named = "" if req.name == req.username else f"{req.name}, "
    return f"Creates {clinic} with the Master {named}{req.username} <{req.email}>, and {invite}."


def apply(db: Session, req: Request, org: Organization | None, provider: Provider, show_link=None) -> User:
    try:
        intent = AdminAction(org_id=org.id if org is not None else None, target_username=req.username,
                             command=COMMAND, action=COMMAND, actor="", reason=f"first Master of {req.org}",
                             outcome="started")
        db.add(intent)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise Refused(f"The intent could not be recorded ({type(exc).__name__}); nothing was changed.") from None
    intent_id = intent.id

    try:
        subject = provider.invite(req.email, redirect_to=req.redirect_to)
    except ProviderError as exc:
        row = db.get(AdminAction, intent_id)
        row.outcome, row.failure = "failed", f"sign-in service: {exc}"[:500]
        db.commit()
        raise Failed(f"{provider.name} refused the invite: {exc}. Nothing else changed.") from None

    try:
        if org is None:
            org = Organization(name=req.org_name, slug=req.org, kind="tenant")
            db.add(org)
            db.flush()
        ticket_flow.ensure_clinic_structure(db, org.id)
        master = User(org_id=org.id, username=req.username, email=req.email, auth_email=req.email,
                      auth_subject=subject, display_name=req.name, role=Role.owner)
        db.add(master)
        db.flush()
        audit.record(db, master, "user.created", subject_id=master.id, username=master.username,
                     role=master.role.value, source="admin_command")
        link = None
        if getattr(provider, "uses_setup_links", False):
            link = sign_in_links.issue(db, master, issued_by=None, frontend_url=provider.settings.frontend_url,  # type: ignore[attr-defined]
                                       hours=provider.settings.setup_link_hours)  # type: ignore[attr-defined]  # a provider with setup links has settings
        row = db.get(AdminAction, intent_id)
        row.org_id, row.target_user_id, row.outcome = org.id, master.id, "completed"
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        row = db.get(AdminAction, intent_id)
        row.outcome, row.failure = "failed", f"local change: {type(exc).__name__}"
        db.commit()
        sent = " The invite was already sent; it signs in to nothing until this succeeds." if subject else ""
        raise Failed(f"The clinic and its Master could not be saved ({type(exc).__name__}).{sent}") from None
    if link is not None and show_link is not None:
        show_link(link)
    return master
