"""`./setup` as the person who runs a clinic's server meets it: the real script on a terminal, the real admin command on a
SQLite file, and a stand-in for Docker (tests/_setup_lab.py, tests/_fake_docker.py)."""
from __future__ import annotations

import shutil
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Organization, Role, SignInSetupLink, UsageEvent, User

from ._setup_lab import LINK, Lab

TENANT = "0d6f3c1e-7b5a-4c2e-9f41-2b8a6e3d9c70"
API_ID = "5a1e9b2c-3d4f-4e6a-8b7c-9d0e1f2a3b4c"
WEB_ID = "6b2f0c3d-4e5a-4f7b-9c8d-0e1f2a3b4c5d"

ADDRESS = [("The web address", "referrals.example.org")]
CLINIC = [("Your clinic's name", "Eastside Community Health")]
PERSON = [("The first person's name", "Pat Rivera"), ("Their work email", "pat@eastside.example.org")]
ENTRA = [("How do people", "1"), ("Your tenant id", TENANT), ("The API's Application", API_ID),
         ("The web app's Application", WEB_ID), ("Conditional Access", "n")]
STATES = [("Which states", "none")]
INSTALL = [*ADDRESS, *CLINIC, *PERSON, *ENTRA, *STATES]
WHY = [("Who asked", "Pat called from the front desk"), ("Your own name", "Jordan Example")]


@pytest.fixture(scope="module")
def _installed_once(tmp_path_factory):
    folder = tmp_path_factory.mktemp("installed")
    code, screen = Lab(folder).run("install", answers=INSTALL)
    assert code == 0, screen
    return folder, screen


@pytest.fixture()
def installed(_installed_once, tmp_path):
    """A clinic's finished installation, a copy for each test."""
    lab = Lab(tmp_path)
    for name in ("site", "docker"):
        shutil.copytree(_installed_once[0] / name, tmp_path / name, dirs_exist_ok=True)
    lab.calls()
    return lab


@pytest.fixture()
def fresh(tmp_path):
    return Lab(tmp_path)


@pytest.fixture()
def db(installed):
    engine = create_engine(installed.database)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def person(db: Session, username: str) -> User:
    db.expire_all()
    return db.scalars(select(User).where(User.username == username)).one()


def add_person(db: Session, username: str, role: Role, **more) -> User:
    org = db.scalars(select(Organization).where(Organization.kind == "tenant")).one()
    added = User(org_id=org.id, username=username, role=role, display_name=more.pop("display_name", username),
                 email=f"{username}@eastside.example.org", auth_email=f"{username}@eastside.example.org", **more)
    db.add(added)
    db.commit()
    return added


def recorded(db: Session) -> list[str]:
    rows = db.scalars(select(UsageEvent).where(UsageEvent.event_type == "user.breakglass").order_by(UsageEvent.id))
    return [row.details["action"] for row in rows]


def live_links(db: Session, who: User) -> list[SignInSetupLink]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    links = db.scalars(select(SignInSetupLink).where(SignInSetupLink.user_id == who.id)).all()
    return [link for link in links if link.used_at is None and link.expires_at.replace(tzinfo=None) > now]


def test_help_lists_every_command(fresh):
    code, screen = fresh.run("help")
    assert code == 0
    for command in ("try", "install", "unlock", "status", "update", "backup", "restore FILE", "restore --undo"):
        assert f"./setup {command} " in screen, command
    assert screen.strip().endswith("the map's streets.")


# --- getting a Master back in -----------------------------------------------------------------------------------


def test_unlock_shows_the_masters_and_makes_one_new_link(installed, db):
    before = live_links(db, person(db, "pat.rivera"))
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "1"), *WHY, ("Their work email", ""), ("Make the link", "")])
    assert code == 0, screen
    assert "The Masters of Eastside Community Health" in screen
    assert "pat@eastside.example.org: has not signed in yet" in screen
    assert len(LINK.findall(screen)) == 1 and screen.strip().endswith(LINK.findall(screen)[0])
    after = live_links(db, person(db, "pat.rivera"))
    assert len(before) == len(after) == 1 and before[0].id != after[0].id  # the link before stopped working
    assert recorded(db) == ["setup_link"]
    for log in (installed.site / "logs").iterdir():
        assert "#code=" not in log.read_text(encoding="utf-8"), log


def test_unlock_corrects_a_wrong_address_and_install_then_names_the_right_one(installed, db):
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "1"), *WHY, ("Their work email", "pat.eastside"),
        ("not an email address", "P.Rivera@eastside.example.org"), ("Make the link", "y")])
    assert code == 0, screen
    assert person(db, "pat.rivera").auth_email == "p.rivera@eastside.example.org"
    assert "for p.rivera@eastside.example.org" in screen
    code, screen = installed.run("install", answers=[("Make a new setup link", "y")])
    assert code == 0 and "It works once, for p.rivera@eastside.example.org" in screen, screen


def test_unlock_turns_a_disabled_master_back_on_only_after_asking(installed, db):
    person(db, "pat.rivera").disabled_at = datetime.now(timezone.utc)
    db.commit()
    code, screen = installed.run("unlock", answers=[("Who needs to get back in", "1"), ("Turn their sign-in", "")])
    assert code == 0 and "pat@eastside.example.org: disabled" in screen and "Nothing was changed." in screen, screen
    assert person(db, "pat.rivera").disabled_at is not None and recorded(db) == []

    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "1"), ("Turn their sign-in", "y"), *WHY, ("Their work email", ""),
        ("Make the link", "")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen
    assert person(db, "pat.rivera").disabled_at is None and recorded(db) == ["enabled", "setup_link"]


def test_unlock_makes_someone_else_a_master_when_the_only_one_has_left(installed, db):
    add_person(db, "sam", Role.steward, display_name="Sam Lee")
    add_person(db, "gone", Role.steward, disabled_at=datetime.now(timezone.utc))
    add_person(db, "kim", Role.lite)
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "0"), ("Who becomes a Master", "1"), *WHY, ("Go on?", "y")])
    assert code == 0 and "1  Sam Lee (sam)" in screen and "Sam Lee is a Master now" in screen, screen
    assert "gone@" not in screen and "kim@" not in screen
    assert person(db, "sam").role == Role.owner and recorded(db) == ["promoted_master"]

    # Anyone else by username, and a name nobody has.
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "0"), ("Who becomes a Master", "kim"), *WHY, ("Go on?", "")])
    assert code == 0 and "Nothing was changed." in screen and person(db, "kim").role == Role.lite, screen
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "0"), ("Who becomes a Master", "nobody"), *WHY])
    assert code == 1 and "There is no account 'nobody'" in screen, screen


def test_unlock_asks_again_after_a_wrong_number_and_changes_nothing_on_a_refusal(installed, db):
    add_person(db, "sam", Role.lite)
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "2"), ("a number from the list", "pat"), ("a number from the list", "1"), *WHY,
        ("Their work email", "sam@eastside.example.org")])
    assert code == 1 and "already used by another account" in screen and not LINK.search(screen), screen
    assert person(db, "pat.rivera").auth_email == "pat@eastside.example.org" and recorded(db) == []


def test_unlock_stopped_part_way_changes_nothing_and_can_start_again(installed, db):
    code, screen = installed.run("unlock", answers=[("Who needs to get back in", "1")], stop_at="Who asked for this")
    assert code == 130 and "Run ./setup unlock again" in screen, screen
    assert recorded(db) == []


def test_unlock_before_an_install_says_what_to_run(fresh):
    code, screen = fresh.run("unlock")
    assert code == 1 and "run ./setup install first" in screen
