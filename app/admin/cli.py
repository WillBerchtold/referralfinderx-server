"""The argument parsing and output of `python -m app.admin` (see __init__.py)."""
from __future__ import annotations

import argparse
import os
import sys
from typing import TextIO

from sqlalchemy.orm import Session

from .common import FAILED, OK, REFUSED, Failed, Refused, database_url, open_engine


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.admin",
                                description="The server's admin command. Never reachable over HTTP.")
    sub = p.add_subparsers(dest="command", required=True)

    db = sub.add_parser("db", help="the database schema and reference data")
    dbsub = db.add_subparsers(dest="db_command", required=True)
    dbsub.add_parser("status", help="where the schema stands; changes nothing")
    up = dbsub.add_parser("upgrade", help="apply every pending schema revision")
    up.add_argument("--dry-run", action="store_true", help="list what would be applied; change nothing")
    ref = dbsub.add_parser("load-reference", help="load the vendored insurance tree and geography")
    ref.add_argument("--dry-run", action="store_true", help="say what would be loaded; change nothing")
    ref.add_argument("--insurance", choices=("sample", "us"), default="us",
                     help="the insurance list: us (U.S. insurers, for a real clinic; the default) or sample (the "
                          "invented one the sample directory uses)")
    ref.add_argument("--without-centers", action="store_true",
                     help="leave out the town centers the map measures from (load them later with "
                          "load-town-centers --reference)")
    upr = dbsub.add_parser("upgrade-reference",
                           help="move a database holding an older insurance tree or geography to this version")
    upr.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")
    upr.add_argument("--insurance", choices=("sample", "us"),
                     help="the list to load when the database holds none (it never switches a held list)")
    tc = dbsub.add_parser("load-town-centers", help="load where the map measures each town from (docs/map.md)")
    tc_from = tc.add_mutually_exclusive_group(required=True)
    tc_from.add_argument("--file", help="a town centers JSON file or a Census Gazetteer places file (docs/map.md)")
    tc_from.add_argument("--reference", action="store_true",
                         help="every town's center, from the vendored geography reference")
    tc.add_argument("--states", help="only these states, e.g. OH,WI (default: every state in the file)")
    tc.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")

    boot = sub.add_parser("bootstrap", help="the first clinic and its first Master")
    boot.add_argument("--org", required=True, help="the clinic's short name, e.g. eastside-health")
    boot.add_argument("--org-name", required=True, help="the clinic's full name")
    boot.add_argument("--username", required=True, help="the Master's username")
    boot.add_argument("--name", help="the Master's name, as the app shows it (without it: the username)")
    boot.add_argument("--email", required=True, help="the Master's own mailbox; the invite goes there")
    boot.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")

    rec = sub.add_parser("recover", help="get a clinic back into an account it cannot unlock")
    rec.add_argument("action", choices=("status", "reset-password", "reset-mfa", "enable", "disable",
                                        "promote-master", "setup-link"))
    rec.add_argument("--org", required=True, help="the clinic's short name")
    rec.add_argument("--username", help="the account to recover (not needed for status)")
    rec.add_argument("--advanced", action="store_true",
                     help="status: list the enabled Advanced people instead, who can be made a Master")
    rec.add_argument("--reason", help="who asked, and why, in a few words (kept in the clinic's Logs)")
    rec.add_argument("--actor", help="your plain name (kept in the clinic's Logs)")
    rec.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")
    rec.add_argument("--show-link-once", action="store_true",
                     help="reset-password: print a one-time recovery link here instead of having it mailed")
    rec.add_argument("--email", help="setup-link: the person's work address, replacing the account's sign-in "
                                     "address (for an account with a made-up one, or a changed address)")

    seed = sub.add_parser("seed", help="add a directory source's offices to a clinic's own directory")
    seed.add_argument("--org", required=True, help="the clinic's short name")
    seed.add_argument("--source", required=True, help="the folder holding offices.json (docs/directory-source.md)")
    seed.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")

    org = sub.add_parser("org", help="a clinic's settings that no route changes")
    orgsub = org.add_subparsers(dest="org_command", required=True)
    oname = orgsub.add_parser("name", help="change a clinic's name (its short name stays)")
    oname.add_argument("--org", required=True, help="the clinic's short name")
    oname.add_argument("--name", required=True, help="the clinic's new full name")
    oname.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")
    omap = orgsub.add_parser("map", help="turn a clinic's map on or off (docs/map.md)")
    omap.add_argument("--org", required=True, help="the clinic's short name")
    omap.add_argument("state", choices=("on", "off"))
    omap.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")
    olinks = orgsub.add_parser("specialty-links", help="turn a clinic's specialty links on or off (docs/first-run.md)")
    olinks.add_argument("--org", required=True, help="the clinic's short name")
    olinks.add_argument("state", choices=("on", "off"))
    olinks.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")

    src = sub.add_parser("source", help="the directory source the server's settings name")
    srcsub = src.add_subparsers(dest="source_command", required=True)
    sync = srcsub.add_parser("sync", help="file the source's suggested changes and closures in a clinic's queue")
    sync.add_argument("--org", required=True, help="the clinic's short name")
    sync.add_argument("--source", help="a folder to read instead of the DIRECTORY_SOURCE setting")
    sync.add_argument("--apply", action="store_true", help="make the change (without it: a dry run)")
    return p


def _say(stream: TextIO, text: str) -> None:
    stream.write(text + "\n")
    stream.flush()


def main(argv: list[str] | None = None, *, environ=None, stdout: TextIO | None = None,
         stderr: TextIO | None = None, link_to_non_terminal: bool = False) -> int:
    """Run one command; return the exit code. `link_to_non_terminal` is the
    tests' seam for `--show-link-once`, which otherwise refuses unless
    standard output is a terminal."""
    environ = os.environ if environ is None else environ
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = _parser().parse_args(argv)
    try:
        return _run(args, environ, out, err, link_to_non_terminal)
    except Refused as exc:
        _say(err, f"Refused: {exc}")
        return REFUSED
    except Failed as exc:
        _say(err, f"Failed: {exc}")
        return FAILED


def select_admin_provider(environ):
    """The sign-in provider this command uses (app/auth_provider/, the same
    `AUTH_PROVIDER` setting as the API); refused when the settings name none
    it can use. The development sign-in is chosen only where the API itself
    would accept it: AUTH_DEV_MODE=1 and APP_ENV=development with a SQLite
    DATABASE_URL."""
    from ..auth_provider import ProviderConfigError, select_provider

    try:
        return select_provider(environ, for_admin=True)
    except ProviderConfigError as exc:
        raise Refused(str(exc)) from None


def _run(args, environ, out: TextIO, err: TextIO, link_to_non_terminal: bool) -> int:
    from .. import migrations

    engine = open_engine(database_url(environ))
    try:
        if args.command == "db":
            return _db(args, engine, out)
        try:
            migrations.check_at_head(engine)
        except migrations.SchemaNotAtHead as exc:
            raise Refused(str(exc).replace("Refusing to start: ", "")) from None
        if args.command in ("seed", "source"):
            with Session(engine) as db:
                return _directory_source(args, db, environ, out)
        if args.command == "org":
            with Session(engine) as db:
                return _org(args, db, out)
        provider = select_admin_provider(environ)
        redirect_to = (environ.get("FRONTEND_URL") or "").rstrip("/") or None
        with Session(engine) as db:
            if args.command == "bootstrap":
                return _bootstrap(args, db, provider, redirect_to, out, link_to_non_terminal)
            return _recover(args, db, provider, redirect_to, out, link_to_non_terminal)
    finally:
        engine.dispose()


def _db(args, engine, out: TextIO) -> int:
    from .. import migrations

    if args.db_command == "status":
        current = migrations.status(engine)
        _say(out, current.describe())
        return OK if current.at_head else FAILED
    if args.db_command == "upgrade":
        try:
            done = migrations.upgrade(engine, dry_run=args.dry_run)
        except migrations.MigrationError as exc:
            raise Refused(str(exc)) from None
        if not done:
            _say(out, f"Nothing to do: the database is at {migrations.HEAD}.")
        elif args.dry_run:
            _say(out, "Dry run. Would apply: " + ", ".join(done) + ". Run without --dry-run to apply.")
        else:
            _say(out, "Applied: " + ", ".join(done) + f". The database is at {migrations.HEAD}.")
        return OK
    from . import reference

    try:
        migrations.check_at_head(engine)
    except migrations.SchemaNotAtHead as exc:
        raise Refused(str(exc).replace("Refusing to start: ", "")) from None
    if args.db_command == "load-town-centers":
        return _town_centers(args, engine, out)
    if args.db_command == "upgrade-reference":
        for line in reference.upgrade(engine, apply=args.apply, insurance=args.insurance):
            _say(out, line)
        if not args.apply:
            _say(out, "Dry run: nothing changed. Add --apply to make this change.")
        return OK
    for line in reference.load(engine, dry_run=args.dry_run, insurance=args.insurance):
        _say(out, line)
    if not args.without_centers:
        # The geography's town centers come with it: every town's point, from the same vendored file.
        from .. import geo_reference, town_centers

        with Session(engine) as db:
            report = town_centers.load(db, town_centers.from_reference(geo_reference.reference()),
                                       apply=not args.dry_run)
        _say(out, report.sentence())
    if args.dry_run:
        _say(out, "Dry run: nothing changed. Run without --dry-run to load.")
    return OK


def _town_centers(args, engine, out: TextIO) -> int:
    from .. import town_centers

    states = args.states.split(",") if args.states else None
    try:
        if args.reference:
            from .. import geo_reference

            centers = town_centers.from_reference(geo_reference.reference())
            if states is not None:
                wanted = {s.strip().upper() for s in states}
                centers = [c for c in centers if c.state in wanted]
        else:
            centers = town_centers.read_file(args.file, states=states)
    except town_centers.TownCentersError as exc:
        raise Refused(str(exc)) from None
    with Session(engine) as db:
        report = town_centers.load(db, centers, apply=args.apply)
    _say(out, report.sentence())
    if not args.apply:
        _say(out, "Dry run: nothing changed. Add --apply to make this change.")
    return OK


def _org(args, db: Session, out: TextIO) -> int:
    from . import org_map, org_name, org_specialty_links

    if args.org_command == "name":
        result = org_name.rename(db, args.org, args.name, apply=args.apply)
    else:
        command = org_specialty_links if args.org_command == "specialty-links" else org_map
        result = command.switch(db, args.org, args.state == "on", apply=args.apply)
    _say(out, result.sentence())
    if result.was != result.now:
        _say(out, "Recorded in the clinic's Logs." if result.applied
             else "Dry run: nothing changed. Add --apply to make this change.")
    return OK


def _link_to_terminal_only(out: TextIO, link_to_non_terminal: bool) -> None:
    if not (out.isatty() or link_to_non_terminal):
        raise Refused("This prints a live setup link, so it runs only with the output on a terminal (not a file, "
                      "a pipe or a log).")


def _show_setup_link(out: TextIO):
    def show(link: str) -> None:
        _say(out, "Single-use setup link (shown once, kept nowhere; hand it over in person):")
        _say(out, link)
    return show


def _bootstrap(args, db: Session, provider, redirect_to, out: TextIO, link_to_non_terminal: bool = False) -> int:
    from . import bootstrap

    req = bootstrap.Request(org=args.org, org_name=args.org_name, username=args.username, email=args.email,
                            name=args.name, apply=args.apply, redirect_to=redirect_to)
    org = bootstrap.prepare(db, req)
    _say(out, bootstrap.describe(req, org, provider))
    if not req.apply:
        _say(out, "Dry run: nothing changed. Add --apply to make this change.")
        return OK
    setup_links = getattr(provider, "uses_setup_links", False)
    if setup_links:
        _link_to_terminal_only(out, link_to_non_terminal)
    master = bootstrap.apply(db, req, org, provider, show_link=_show_setup_link(out) if setup_links else None)
    _say(out, f"Done. {master.username} is the Master of {req.org_name if org is None else org.name}.")
    if provider.sends_mail:
        _say(out, "The invite is in their mailbox; the link in it sets their password.")
    return OK


def _recover(args, db: Session, provider, redirect_to, out: TextIO, link_to_non_terminal: bool) -> int:
    from . import recovery

    if args.action == "status":
        org = recovery.resolve_org(db, args.org)
        lines = recovery.masters_status(db, org, provider, advanced=args.advanced)
        if not lines:
            _say(out, f"{org.name} has no {'enabled Advanced person' if args.advanced else 'Master'}.")
        for line in lines:
            # ./setup reads these lines (person_line): the name comes last, since only it can hold a semicolon.
            _say(out, f"{line.username}: {'enabled' if line.enabled else 'disabled'}; second factors: "
                      f"{line.factors}; signed in here: {line.signed_in}; address: {line.address}; "
                      f"name: {line.name}")
        return OK
    if args.advanced:
        raise Refused("--advanced goes with status only.")
    if not args.username:
        raise Refused("--username is required.")
    if args.action == "setup-link" and args.apply:
        _link_to_terminal_only(out, link_to_non_terminal)
    if args.show_link_once:
        if args.action != "reset-password":
            raise Refused("--show-link-once goes with reset-password only.")
        if not (out.isatty() or link_to_non_terminal):
            raise Refused("--show-link-once prints a live sign-in link, so it runs only with the output on a "
                          "terminal (not a file, a pipe or a log).")
        if not redirect_to:
            raise Refused("--show-link-once needs FRONTEND_URL: the link opens the app at that address.")
    req = recovery.Request(org=args.org, username=args.username, action=args.action, reason=args.reason,
                           actor=args.actor, apply=args.apply, show_link_once=args.show_link_once,
                           redirect_to=redirect_to, email=args.email)
    org, target = recovery.prepare(db, req)
    _say(out, recovery.preview(db, req, org, target, provider))
    if not req.apply:
        _say(out, "Dry run: nothing changed. Add --apply to make this change.")
        return OK

    def show(link: str) -> None:
        _say(out, "One-time recovery link (shown once, kept nowhere; hand it over in person):")
        _say(out, link)

    result = recovery.apply(db, req, org, target, provider,
                            show_link=_show_setup_link(out) if req.action == "setup-link" else show)
    words = {"reset-password": ("The link is shown above." if req.show_link_once
                                else f"{provider.name} is mailing the recovery link."),
             "reset-mfa": f"{result.factors_removed} second factor(s) removed.",
             "enable": "Sign-in is back on.", "disable": "Sign-in is off.", "promote-master": "They are a Master.",
             "setup-link": "The setup link is shown above; they are signed out everywhere."}
    _say(out, f"Done. {words[req.action]} Recorded in the clinic's Logs; {result.alerted} alerted, "
              f"{result.mailed} mailed.")
    return OK


def _directory_source(args, db: Session, environ, out: TextIO) -> int:
    from ..sources import FileSource, FileSourceError, SourceConfigError, configured_source, source_from_settings
    from ..sources import seed as seeding
    from ..sources import sync as syncing
    from .recovery import resolve_org

    org = resolve_org(db, args.org)
    try:
        if args.command == "seed":
            source = source_from_settings("file", args.source)
        elif args.source:
            source = source_from_settings("file", args.source)
        else:
            source = configured_source(environ)
        if isinstance(source, FileSource):
            source.load()
    except (SourceConfigError, FileSourceError) as exc:
        raise Refused(str(exc)) from None
    try:
        if args.command == "seed":
            report = seeding.seed(db, org, source, apply=args.apply)
        else:
            report = syncing.sync(db, org, source, apply=args.apply)
    except (seeding.SeedRefused, syncing.SyncRefused) as exc:
        raise Refused(str(exc)) from None
    _say(out, f"{org.name}: {report.sentence()}")
    if not args.apply:
        _say(out, "Dry run: nothing changed. Add --apply to make this change.")
    elif args.command == "seed" and report.snapshot_id:  # type: ignore[union-attr]  # a seed report
        _say(out, f"Recorded in the clinic's Logs. Restoring snapshot {report.snapshot_id} undoes this seed.")  # type: ignore[union-attr]
    else:
        _say(out, "Recorded in the clinic's Logs.")
    return OK


__all__ = ["main"]
