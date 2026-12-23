"""`./setup` as the person who runs a clinic's server meets it: the real script on a terminal, the real admin command on a
SQLite file, and a stand-in for Docker (tests/_setup_lab.py, tests/_fake_docker.py)."""
from __future__ import annotations

import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Organization, Role, SignInSetupLink, UsageEvent, User

from ._setup_lab import LINK, ROOT, Lab

TENANT = "0d6f3c1e-7b5a-4c2e-9f41-2b8a6e3d9c70"
API_ID = "5a1e9b2c-3d4f-4e6a-8b7c-9d0e1f2a3b4c"
WEB_ID = "6b2f0c3d-4e5a-4f7b-9c8d-0e1f2a3b4c5d"

ADDRESS = [("The web address", "referrals.example.org")]
CLINIC = [("Your clinic's name", "Eastside Community Health")]
PERSON = [("The first person's name", "Pat Rivera"), ("Their work email", "pat@eastside.example.org")]
CONTACT = [("cannot open the app", "help@eastside.example.org")]
ENTRA = [("How do people", "1"), ("Your tenant id", TENANT), ("The API's Application", API_ID),
         ("The web app's Application", WEB_ID), ("holds the person's work address", ""), ("Conditional Access", "n")]
STATES = [("Which states", "none")]
INSTALL = [*ADDRESS, *CLINIC, *PERSON, *CONTACT, *ENTRA, *STATES]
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
    for command in ("try", "install", "change", "unlock", "status", "update", "backup", "restore FILE", "restore --undo"):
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
        ("Who needs to get back in", "0"), ("Who becomes a Master", "nobody"), ("There is no account 'nobody'", "")])
    assert code == 0 and "Nothing was changed." in screen and "Who asked for this" not in screen, screen
    assert recorded(db) == ["promoted_master"]


def test_unlock_says_how_the_only_account_is_handed_to_someone_else(installed, db):
    code, screen = installed.run("unlock", answers=[("Who needs to get back in", "0"), ("Who becomes a Master", "")])
    assert code == 0 and "Nobody has Advanced access" in screen and "Nothing was changed." in screen, screen
    assert "choose them, and type the new person's work address" in screen, screen
    assert "The Master who left can still sign in until that link is opened." in screen, screen
    assert recorded(db) == []

    # What it says to do instead: choose the one who left, and type the new person's address.
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "1"), *WHY, ("Their work email", "sam@eastside.example.org"), ("Make the link", "y")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen
    assert person(db, "pat.rivera").auth_email == "sam@eastside.example.org"
    assert len(live_links(db, person(db, "pat.rivera"))) == 1


@pytest.mark.parametrize("answer, on", [("y", True), ("", False)])
def test_a_disabled_account_that_becomes_a_master_is_turned_on_only_after_asking(installed, db, answer, on):
    add_person(db, "sam", Role.steward, disabled_at=datetime.now(timezone.utc))
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "0"), ("Who becomes a Master", "sam"), *WHY, ("Go on?", "y"),
        ("Turn their sign-in on?", answer)])
    assert code == 0 and "sam is a Master now" in screen, screen
    assert person(db, "sam").role == Role.owner and (person(db, "sam").disabled_at is None) == on
    assert ("Until it is turned on, they cannot sign in." in screen) != on, screen
    assert recorded(db) == ["promoted_master"] + ["enabled"] * on


def test_unlock_asks_again_after_a_wrong_number_and_changes_nothing_on_a_refusal(installed, db):
    add_person(db, "sam", Role.lite)
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "2"), ("a number from the list", "pat"), ("a number from the list", "1"), *WHY,
        ("Their work email", "sam@eastside.example.org")])
    assert code == 1 and "already used by another account" in screen and not LINK.search(screen), screen
    assert person(db, "pat.rivera").auth_email == "pat@eastside.example.org" and recorded(db) == []


def test_unlock_asks_again_for_a_name_that_is_not_plain(installed, db):
    code, screen = installed.run("unlock", answers=[
        ("Who needs to get back in", "1"), WHY[0], ("Your own name", "Jordan Example (IT)"),
        ("no numbers, brackets or addresses", "Jordan Example"), ("Their work email", ""), ("Make the link", "")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen
    assert recorded(db) == ["setup_link"]


def test_unlock_stopped_part_way_changes_nothing_and_can_start_again(installed, db):
    code, screen = installed.run("unlock", answers=[("Who needs to get back in", "1")], stop_at="Who asked for this")
    assert code == 130 and "Run ./setup unlock again" in screen, screen
    assert recorded(db) == []


def test_unlock_before_an_install_says_what_to_run(fresh):
    code, screen = fresh.run("unlock")
    assert code == 1 and "run ./setup install first" in screen


# --- changing an answer -----------------------------------------------------------------------------------------

THAT_IS_ALL = ("want to change", "")
NO_LINK = ("Make a new setup link", "")


def builds(lab: Lab) -> int:
    return sum(call.startswith("build ") for call in lab.calls())


def test_the_loading_screen_shows_the_contact_address_not_the_first_persons(installed):
    assert installed.built()["VITE_CONTACT_EMAIL"] == "help@eastside.example.org"


def test_install_again_changes_nothing_and_builds_nothing(installed):
    before = (installed.site / "settings.env").read_text(encoding="utf-8")
    code, screen = installed.run("install", answers=[NO_LINK])
    assert code == 0, screen
    assert (installed.site / "settings.env").read_text(encoding="utf-8") == before and builds(installed) == 0


def test_a_new_web_address_builds_the_web_app_again_and_says_what_is_left(installed):
    installed.tell("dns", "directory.example.org 192.0.2.10")
    code, screen = installed.run("change", answers=[
        ("want to change", "1"), ("The web address", "https://directry.example.org"),
        ("is not in DNS yet", "https://directory.example.org"), THAT_IS_ALL, ("Make a new setup link", "y")])
    assert code == 0, screen
    new = "https://directory.example.org/"
    assert installed.built()["VITE_API_URL"] == f"{new}api" and builds(installed) == 1
    assert f"change the redirect addresses to {new}sign-in/callback and {new}" in screen
    assert LINK.findall(screen)[0].startswith(new) and "Your first day" not in screen
    assert "1. The web address people will open" not in screen  # a question on its own has no number


def test_a_new_clinic_name_keeps_the_way_back_in(installed, db):
    code, screen = installed.run("change", answers=[
        ("want to change", "2"), ("Your clinic's name", "Harbor Community Health"), THAT_IS_ALL, NO_LINK])
    assert code == 0 and "the clinic's name is now Harbor Community Health" in screen, screen
    assert builds(installed) == 0  # the name is in the database only
    org = db.scalars(select(Organization).where(Organization.kind == "tenant")).one()
    assert (org.name, org.slug) == ("Harbor Community Health", "eastside-community-health")
    renamed = db.scalars(select(UsageEvent).where(UsageEvent.event_type == "organization.renamed")).one()
    assert renamed.details == {"previous": "Eastside Community Health", "current": "Harbor Community Health",
                               "source": "admin_command"}
    code, screen = installed.run("unlock", answers=[
        ("The Masters of Harbor Community Health", "1"), *WHY, ("Their work email", ""), ("Make the link", "")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen
    installed.calls()
    assert installed.run("install", answers=[NO_LINK])[0] == 0
    assert not any("org name" in call for call in installed.calls())


def test_the_sign_in_values_keep_what_is_not_typed_again(installed):
    new_web_id = "7c3f1d4e-5f6b-4a8c-8d9e-1f2a3b4c5d6e"
    code, screen = installed.run("change", answers=[
        ("want to change", "4"), ("How do people", ""), ("Your tenant id", ""), ("The API's Application", ""),
        ("The web app's Application", new_web_id), ("holds the person's work address", ""), ("Conditional Access", "y"), THAT_IS_ALL, NO_LINK])
    assert code == 0 and "nobody can sign in yet" not in screen, screen
    assert installed.built()["VITE_OIDC_CLIENT_ID"] == new_web_id and builds(installed) == 1
    assert installed.setting("RFX_OIDC_AUDIENCE") == API_ID and TENANT in installed.setting("RFX_OIDC_ISSUER")
    assert installed.setting("RFX_OIDC_SECOND_STEP") == "provider"


def test_a_new_tenant_says_how_people_get_back_in(installed):
    tenant = "1e7a4d2f-8c6b-4d3f-8a52-3c9b7f4e0d81"
    installed.tell("sign-in-rc", "1")
    code, screen = installed.run("change", stop_at="no such tenant", answers=[
        ("want to change", "4"), ("How do people", ""), ("Your tenant id", tenant), ("The API's Application", ""),
        ("The web app's Application", ""), ("holds the person's work address", ""), ("Conditional Access", "")])
    assert code == 130 and TENANT in installed.setting("RFX_OIDC_ISSUER"), screen  # values that fail are not kept
    installed.tell("sign-in-rc", "0")
    # Stopped between the answer and the work it asks for: the next run does the work and still says what is left.
    code, screen = installed.run("change", stop_at="Which one do you want to change?", answers=[
        ("want to change", "4"), ("How do people", ""), ("Your tenant id", tenant), ("The API's Application", ""),
        ("The web app's Application", ""), ("holds the person's work address", ""), ("Conditional Access", "")])
    assert code == 130 and tenant in installed.setting("RFX_OIDC_ISSUER"), screen
    code, screen = installed.run("install", answers=[NO_LINK])
    assert code == 0 and "nobody can sign in yet. Run ./setup unlock" in screen, screen
    assert tenant in installed.built()["VITE_OIDC_ISSUER"]
    code, screen = installed.run("install", answers=[NO_LINK])
    assert code == 0 and "nobody can sign in yet" not in screen, screen  # said once


def test_a_change_that_stopped_is_finished_by_the_next_run(installed):
    installed.tell("fail-build", "")
    contact = [("want to change", "3"), ("cannot open the app", "o'brien@eastside.example.org"),
               ("not a plain email address", "desk@eastside.example.org"), THAT_IS_ALL]
    code, screen = installed.run("change", answers=contact)
    assert code == 1 and "The build failed" in screen, screen
    (installed.docker / "fail-build").unlink()
    installed.calls()
    code, screen = installed.run("install", answers=[NO_LINK])
    assert code == 0 and builds(installed) == 1, screen
    assert installed.built()["VITE_CONTACT_EMAIL"] == "desk@eastside.example.org"


def test_other_states_do_not_build_the_web_app_again(installed):
    code, screen = installed.run("change", answers=[
        ("want to change", "5"), ("Which states", "ri, xx"), ("Not a state: XX", "ri, ma"), THAT_IS_ALL, NO_LINK])
    assert "The map" in screen and code == 0 and installed.setting("RFX_MAP_STATES") == "RI,MA" and builds(installed) == 0, screen


MAP_NO = ("Download it now?", "n")


def test_a_no_to_the_maps_download_is_not_a_download_that_stopped(installed):
    installed.tell("map-build", "20261222")
    code, screen = installed.run("install", answers=[NO_LINK, MAP_NO])
    assert code == 0 and "about 21 MB to download" in screen, screen
    code, screen = installed.run("change", answers=[
        ("want to change", "3"), ("cannot open the app", "desk@eastside.example.org"), THAT_IS_ALL, NO_LINK])
    assert code == 0 and "The map" not in screen and "Download it now?" not in screen, screen  # nobody came for the map
    code, screen = installed.run("install", answers=[NO_LINK, MAP_NO])
    assert code == 0 and "the download that stopped" not in screen, screen


def test_a_map_download_that_stopped_goes_on_with_its_build(installed):
    installed.tell("map-build", "20261222")
    installed.tell("map-stops", "")
    code, screen = installed.run("install", answers=[NO_LINK, ("Download it now?", "")])
    assert code == 0 and "The download stopped" in screen, screen
    (installed.docker / "map-stops").unlink()
    installed.tell("map-build", "20261223")
    code, screen = installed.run("install", answers=[NO_LINK, ("Download it now?", "")])
    assert code == 0 and "Going on with the download that stopped (build 20261222)" in screen, screen
    assert "The map's streets are in place" in screen and list((installed.site / "map" / "parts").iterdir()) == []
    code, screen = installed.run("install", answers=[NO_LINK])
    assert code == 0 and "The map" not in screen, screen


def test_an_installation_from_before_is_asked_for_its_contact_address(installed):
    settings = installed.site / "settings.env"
    kept = [line for line in settings.read_text(encoding="utf-8").splitlines(keepends=True)
            if not line.startswith(("RFX_CONTACT_EMAIL", "RFX_BUILT_FROM"))]
    settings.write_text("".join(kept), encoding="utf-8")
    code, screen = installed.run("update", "--continue", "-", "a-backup.dump", answers=CONTACT)
    assert code == 0 and "Updated to" in screen, screen
    assert installed.built()["VITE_CONTACT_EMAIL"] == "help@eastside.example.org"
    installed.calls()
    assert installed.run("install", answers=[NO_LINK])[0] == 0 and builds(installed) == 0


def test_a_wrong_answer_is_corrected_before_the_first_account_is_made(fresh):
    code, screen = fresh.run("install", stop_at="cannot open the app", answers=[
        *ADDRESS, ("Your clinic's name", "Test"), ("The first person's name", "Pet Rivera"),
        ("Their work email", "pat@users.referralfinderx.internal")])
    assert code == 130 and "run ./setup install again" in screen, screen
    # The rest is asked too, and the account's address turns out to be one that cannot be used.
    code, screen = fresh.run("change", answers=[
        ("want to change", "2"), ("Your clinic's name", "Eastside Community Health"), THAT_IS_ALL,
        *CONTACT, *ENTRA, *STATES])
    assert code == 1 and "The first account could not be made" in screen, screen
    code, screen = fresh.run("change", answers=[
        ("6  The first person: Pet Rivera", "6"), ("The first person's name", "Pat Rivera"),
        ("Their work email", "pat@eastside.example.org"), THAT_IS_ALL])
    assert code == 0 and "for pat@eastside.example.org" in screen and len(LINK.findall(screen)) == 1, screen
    assert fresh.setting("RFX_CLINIC_SLUG") == "eastside-community-health"
    assert fresh.setting("RFX_USERNAME") == "pat.rivera"
    # From now on the first person is no answer to change here.
    code, screen = fresh.run("change", answers=[("want to change", "6"), THAT_IS_ALL, NO_LINK])
    assert code == 0 and "The first person:" not in screen and "a number from the list" in screen, screen


def test_a_restore_takes_the_clinics_names_from_the_data(installed):
    # A new server, set up under the name the clinic has now, gets the data that was made under the old one.
    settings = installed.site / "settings.env"
    settings.write_text(settings.read_text(encoding="utf-8").replace("eastside-community-health", "harbor-health")
                        .replace("Eastside Community Health", "Harbor Health"), encoding="utf-8")
    backup = next((installed.site / "backups").iterdir())
    code, screen = installed.run("restore", str(backup), answers=[("Go on?", "y")])
    assert code == 0 and "Restored from" in screen, screen
    assert installed.setting("RFX_CLINIC_SLUG") == "eastside-community-health"
    assert installed.setting("RFX_CLINIC_NAME") == "Eastside Community Health"
    code, screen = installed.run("unlock", answers=[
        ("The Masters of Eastside", "1"), *WHY, ("Their work email", ""), ("Make the link", "")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen


def test_a_restore_and_unlock_wait_for_a_finished_install(fresh, tmp_path):
    code, screen = fresh.run("install", answers=ADDRESS, stop_at="Your clinic's name")
    assert code == 130, screen
    backup = tmp_path / "from-the-old-server.dump"
    backup.write_text("a backup", encoding="utf-8")
    for command in (["restore", str(backup)], ["unlock"]):
        code, screen = fresh.run(*command)
        assert code == 1 and "The install has not finished here: run ./setup install" in screen, screen


# --- an update --------------------------------------------------------------------------------------------------


def git(folder: Path, *args: str) -> str:
    who = ["-c", "user.name=A Test", "-c", "user.email=test@example.org", "-c", "advice.detachedHead=false"]
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(folder), *who, *args], env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


APP = "https://github.com/WillBerchtold/referralfinderx-app.git#"
APP_OF = {"v1.0.1": "1" * 40, "v1.0.2": "2" * 40}


@pytest.fixture()
def clinic(installed, tmp_path):
    """The installation as v1.0.1 left it, run from a clone of its own, with v1.0.2 out."""
    source = tmp_path / "source"
    (source / "app").mkdir(parents=True)
    shutil.copy(ROOT / "setup", source)
    shutil.copytree(ROOT / "deploy", source / "deploy")
    git(source, "init", "--quiet")
    for version in ("v1.0.1", "v1.0.2"):
        (source / "app" / "version.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
        pins = (ROOT / "deploy" / "versions.env").read_text(encoding="utf-8")
        pins = re.sub(r"^RFX_APP_REF=.*$", f"RFX_APP_REF={APP_OF[version]}", pins, flags=re.M)
        (source / "deploy" / "versions.env").write_text(pins, encoding="utf-8")
        git(source, "add", ".")
        git(source, "commit", "--quiet", "-m", version)
        git(source, "tag", version)
    git(tmp_path, "clone", "--quiet", str(source), "clinic")
    git(tmp_path / "clinic", "checkout", "--quiet", "v1.0.1")
    installed.setup = tmp_path / "clinic" / "setup"
    change_settings(installed, RFX_BUILT_VERSION="v1.0.1", RFX_CONTACT_EMAIL="")
    return installed


def change_settings(lab: Lab, **values: str) -> None:
    path = lab.site / "settings.env"
    text = path.read_text(encoding="utf-8")
    for name, value in values.items():
        text = re.sub(rf'^{name}=".*"$', f'{name}="{value}"', text, flags=re.M)
    path.write_text(text, encoding="utf-8")


def update(lab: Lab, **more) -> tuple[int, str, str]:
    """`./setup update`: its exit code, its screen, and the backup it took."""
    time.sleep(1.05 - time.time() % 1)  # a backup is named by the second: never the same name twice
    code, screen = lab.run("update", **more)
    return code, screen, re.findall(r"Backup: (\S+\.dump)", screen)[0]


def way_back(lab: Lab, screen: str) -> str:
    """Type the way back exactly as the screen gives it; return the backup it named, if it named one."""
    checkout = re.findall(r"^.*(git -C .* checkout \S+)$", screen, re.M)
    assert len(checkout) == 1, screen
    subprocess.run(["/bin/sh", "-c", checkout[0]], check=True, capture_output=True, env=lab.env)
    restore = re.findall(r'^ +\./setup restore "(.+)"$', screen, re.M)
    if not restore:
        return ""
    code, after = lab.run("restore", restore[0], answers=[("Go on?", "y")])
    assert code == 0 and "Restored from" in after, after
    return restore[0]


def test_an_update_that_stopped_and_then_failed_names_the_version_that_ran(clinic):
    folder = clinic.setup.parent
    code, screen, _ = update(clinic, stop_at="cannot open the app")
    assert code == 130 and git(folder, "describe", "--tags") == "v1.0.2", screen  # the folder is ahead of what runs

    # Before the database is touched, there is nothing to restore.
    clinic.tell("fail-build", "")
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 1 and "The database was not changed" in screen and "restore" not in screen, screen
    assert screen.strip().endswith("checkout v1.0.1")
    _, said = clinic.run("status")
    assert "Version: v1.0.1" in said and "This folder holds v1.0.2, which does not run yet" in said, said
    assert said.count("checkout v1.0.1") == 1, said

    # From the first change on, every failure names the backup from before it, not its own.
    (clinic.docker / "fail-build").unlink()
    clinic.tell("fail-admin", "db upgrade")
    code, screen, before = update(clinic)
    assert code == 1 and "checkout v1.0.1\n" in screen and f'./setup restore "{before}"' in screen, screen
    assert "What was entered after that backup was taken is not in it" in screen, screen
    for part in ("the database could not be upgraded", "the build failed"):
        if "build" in part:
            clinic.tell("fail-build", "")
        code, screen, later = update(clinic)
        assert code == 1 and part in screen and later != before, screen
        assert f'./setup restore "{before}"' in screen and f'restore "{later}"' not in screen, screen
    # The screen may be closed by now: both commands say the way back again, and it works as they say it.
    code, said = clinic.run("unlock")
    assert code == 1 and "The last update did not finish" in said and f'./setup restore "{before}"' in said, said
    code, said = clinic.run("status")
    assert code == 1 and "The last update did not finish" in said and "All is well" not in said, said
    assert way_back(clinic, said) == before
    assert git(folder, "describe", "--tags") == "v1.0.1"
    _, said = clinic.run("status")
    assert "did not finish" not in said, said


def test_a_stop_before_the_old_version_is_stopped_only_says_to_go_on(clinic):
    clinic.tell("ctrl-c-at", "build --pull api web")
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 130 and "Stopped. Nothing is lost: run ./setup update again and it goes on from where it stopped." in screen, screen
    assert "nobody can sign in" not in screen, screen
    # The folder is ahead of the version that runs. Once that is built, one more run finds nothing newer.
    (clinic.docker / "ctrl-c-at").unlink()
    going_on = "The update to v1.0.2 did not finish, so it is being finished now."
    code, screen, _ = update(clinic)
    assert code == 0 and "This folder already holds v1.0.2, so it is being built now." in screen, screen
    assert going_on not in screen and "no newer release" not in screen, screen
    code, screen, _ = update(clinic)
    assert code == 0 and "There is no newer release. Building the version you have again." in screen, screen
    assert going_on not in screen, screen
    # Stopped after its backup was written down, an update did not finish.
    clinic.tell("ctrl-c-at", "admin db upgrade")
    assert update(clinic)[0] == 130
    (clinic.docker / "ctrl-c-at").unlink()
    code, screen, _ = update(clinic)
    assert code == 0 and going_on in screen and "no newer release" not in screen, screen


@pytest.mark.parametrize("at", ["admin db upgrade", "up -d --wait --remove-orphans"])
def test_a_stop_after_the_old_version_is_stopped_says_that_nobody_can_sign_in(clinic, at):
    said_so = ("Stopped. Nothing is lost, but nobody can sign in until the update has finished: run ./setup update again.\n"
               "To go back to how it was before instead, ./setup status shows how.\n")
    clinic.tell("ctrl-c-at", at)
    code, screen, before = update(clinic, answers=CONTACT)
    assert code == 130 and said_so in screen, screen
    # The old version stays stopped while the update is run again, also before its own first change.
    clinic.tell("ctrl-c-at", "build --pull api web")
    code, screen, _ = update(clinic)
    assert code == 130 and said_so in screen, screen
    code, said = clinic.run("status")
    assert code == 1 and f'./setup restore "{before}"' in said, said
    (clinic.docker / "ctrl-c-at").unlink()
    code, screen, _ = update(clinic)
    assert code == 0 and "Updated to v1.0.2." in screen, screen


def test_an_update_that_does_not_start_shows_the_log_of_the_part_that_failed_and_nothing_secret(clinic):
    password = re.findall(r"^POSTGRES_PASSWORD=(.+)$", (clinic.site / "secrets.env").read_text(encoding="utf-8"), re.M)[0]
    (clinic.site / "api.env").write_text('SMTP_HOST=mail.example.org\nSMTP_PASSWORD="quay lamp (7)"\n', encoding="utf-8")
    clinic.tell("fail-up", "container rfx-test-api-1 is unhealthy")
    for part, state in (("db", "running healthy"), ("api", "running unhealthy"), ("web", "created "), ("sweep", "exited ")):
        clinic.tell(f"containers-{part}", state)
        clinic.tell(f"log-{part}", f"a line of {part}")
    clinic.tell("log-api", "\n".join([
        *(f"line {n}" for n in range(1, 16)), "Authorization: Bearer ferry-22", "GET /sign-in/back?code=ferry-23&state=1",
        "password='ferry 24 slip'", "id eyJhbGciOi.eyJzdWIi.c2ln", f"connecting to postgresql://rfx:{password}@db:5432/rfx",
        f"tried {password} twice", "mail.example.org did not take quay lamp (7) for clinic", "{'password': 'harbor9', 'port': 5432}",
        "AUTHORIZATION: BEARER ferry-25", "authorization: basic ferry26==",
        "RuntimeError: Refusing to start: SMTP_PORT must be a number."]))
    code, screen, before = update(clinic, answers=CONTACT)
    assert code == 1, screen
    shown = screen[screen.index("is unhealthy"):screen.index("The update stopped: the new version did not start (above).")]
    assert "\n  API: the last lines of its own log\n" in shown and "a line of" not in shown, screen
    assert re.findall(r"^  \| (.*)$", shown, re.M) == [
        *(f"line {n}" for n in range(12, 16)), "Authorization: (hidden)", "GET /sign-in/back?code=(hidden)&state=1",
        "(hidden)", "id (hidden)", "connecting to postgresql://(hidden)@db:5432/rfx", "tried (hidden) twice",
        "mail.example.org did not take (hidden) for clinic", "{'(hidden), 'port': 5432}", "AUTHORIZATION: (hidden)", "(hidden)",
        "RuntimeError: Refusing to start: SMTP_PORT must be a number."], screen
    assert "(more of it: docker compose --project-name rfx-test logs api)" in shown, screen
    for secret in (password, "quay lamp", "harbor9", "ferry", "eyJ"):
        assert secret not in screen
    assert f'./setup restore "{before}"' in screen, screen


def test_an_api_that_stops_at_once_and_starts_again_is_named(clinic):
    # Between two tries Docker calls it "running" and says nothing of its health.
    clinic.tell("fail-up", "container rfx-test-api-1 is unhealthy")
    clinic.tell("containers", "running healthy")
    clinic.tell("containers-api", "running ")
    clinic.tell("log-api", "ValueError: the reason")
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 1 and "API: the last lines of its own log\n  | ValueError: the reason\n" in screen, screen
    code, said = clinic.run("status")
    assert "API: starting" in said and "API: running" not in said, said


def test_an_update_that_does_not_start_names_the_web_server_where_the_api_runs(clinic):
    clinic.tell("fail-up", "container rfx-test-web-1 is unhealthy")
    clinic.tell("containers", "running healthy")
    clinic.tell("containers-web", "restarting ")
    clinic.tell("log-web", "Error: adapting config: no such directive")
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 1 and "Web server: the last lines of its own log\n  | Error: adapting config: no such directive\n" in screen, screen


def test_status_says_how_to_start_what_was_stopped_on_purpose(installed):
    installed.tell("containers", "exited ")
    code, said = installed.run("status")
    assert code == 1 and "Web server: stopped" in said, said
    assert said.strip().endswith("To start it again: docker compose --project-name rfx-test start"), said


def test_status_says_how_to_start_the_one_part_that_stopped(installed):
    installed.tell("containers", "running healthy")
    installed.tell("containers-web", "exited ")
    code, said = installed.run("status")
    assert code == 1 and "Web server: stopped" in said and "Everything is stopped" not in said, said
    assert "To start what is stopped: docker compose --project-name rfx-test start" in said, said


def test_the_backup_from_before_a_failed_update_outlives_the_nightly_ones(clinic):
    clinic.env["RFX_KEEP_BACKUPS"] = "2"
    clinic.tell("fail-admin", "db upgrade")
    code, screen, before = update(clinic, answers=CONTACT)
    assert code == 1 and f'./setup restore "{before}"' in screen, screen
    (clinic.docker / "fail-admin").unlink()
    nightly = []
    for _ in range(4):
        time.sleep(1.05 - time.time() % 1)
        code, screen = clinic.run("backup")
        assert code == 0, screen
        nightly += re.findall(r"Backup: (\S+\.dump)", screen)
    kept = {str(path) for path in (clinic.site / "backups").glob("*.dump")}
    assert kept == {before, *nightly[-2:]}
    _, said = clinic.run("status")
    assert way_back(clinic, said) == before
    # Once that is behind it, the old backup goes like any other.
    time.sleep(1.05 - time.time() % 1)
    code, screen = clinic.run("backup")
    assert code == 0 and not Path(before).exists(), screen


@pytest.mark.parametrize("route", ["install", "restore"])
def test_an_old_backup_is_not_the_way_back_once_the_new_version_runs(clinic, route):
    clinic.tell("fail-admin", "db upgrade")
    code, screen, first = update(clinic, answers=CONTACT)
    assert code == 1 and clinic.setting("RFX_UPDATE_BACKUP") == Path(first).name, screen
    (clinic.docker / "fail-admin").unlink()
    # It is brought up another way than it said, and used from then on.
    if route == "install":
        code, screen = clinic.run("install", answers=[("Make a new setup link", "")])
    else:
        code, screen = clinic.run("restore", first, answers=[("Go on?", "y")])
    assert code == 0, screen
    assert clinic.setting("RFX_BUILT_VERSION") == "v1.0.2" and clinic.setting("RFX_UPDATE_BACKUP") == ""
    clinic.tell("fail-build", "")
    code, screen, _ = update(clinic)
    assert code == 1 and "The database was not changed" in screen and "restore" not in screen, screen


def test_after_going_back_a_new_update_starts_from_there(clinic):
    clinic.tell("fail-admin", "db upgrade")
    _, screen, first = update(clinic, answers=CONTACT)
    assert way_back(clinic, screen) == first
    code, screen, second = update(clinic)
    assert code == 1 and second != first and way_back(clinic, screen) == second, screen

    (clinic.docker / "fail-admin").unlink()
    code, screen, _ = update(clinic)
    assert code == 0 and "Updated to v1.0.2." in screen, screen
    assert clinic.setting("RFX_BUILT_VERSION") == "v1.0.2" and clinic.setting("RFX_UPDATE_BACKUP") == ""


def test_an_update_builds_the_web_app_of_the_version_it_goes_to(clinic):
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 0 and clinic.web_from() == APP + APP_OF["v1.0.2"], screen
    code, screen = clinic.run("update", "v1.0.1")
    assert code == 0 and clinic.web_from() == APP + APP_OF["v1.0.1"], screen


def test_the_web_app_that_1_0_1_hands_on_is_not_built_again(clinic):
    folder = clinic.setup.parent
    old = git(folder, "rev-parse", "HEAD")
    git(folder, "checkout", "--quiet", "v1.0.2")
    clinic.env["RFX_APP_SOURCE"] = APP + APP_OF["v1.0.1"]  # as its compose_env left it
    code, screen = clinic.run("update", "--continue", old, "a-backup.dump", answers=CONTACT)
    assert code == 0 and clinic.web_from() == APP + APP_OF["v1.0.2"], screen


def test_a_web_app_set_on_purpose_is_built_by_every_version(clinic):
    clinic.env["RFX_APP_SOURCE"] = "https://git.example.org/our-app.git#main"
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 0 and clinic.web_from() == "https://git.example.org/our-app.git#main", screen


def private(folder: Path) -> None:
    """Every file for its owner only, as a checkout under `umask 077` leaves it (the update of v1.0.1 makes one)."""
    for path in [folder, *folder.rglob("*")]:
        path.chmod(path.stat().st_mode & 0o700)


def closed(paths) -> list[str]:
    """Those that another user cannot read, or cannot enter."""
    return [str(p) for p in paths if p.stat().st_mode & (0o005 if p.is_dir() else 0o004) != (0o005 if p.is_dir() else 0o004)]


def test_an_update_opens_the_published_files_and_nothing_else(clinic):
    folder = clinic.setup.parent
    private(folder)
    notes = folder / "our-notes.txt"
    notes.write_text("the clinic's own", encoding="utf-8")
    notes.chmod(0o600)
    deploy = folder / "deploy"
    own = [notes, deploy / "our_backup.py", deploy / ".env"]
    for path in own[1:]:
        path.write_text("the clinic's own", encoding="utf-8")
        path.chmod(0o600)
    code, screen, _ = update(clinic, answers=CONTACT)
    assert code == 0, screen
    assert closed([deploy, deploy / "Caddyfile", *(set(deploy.glob("*.py")) - set(own)), deploy / "map", deploy / "map" / "states.json"]) == []
    assert closed([folder / "app" / "version.py"]) == []  # what the update itself checked out
    assert [str(p) for p in own if p.stat().st_mode & 0o077] == []
    ours = [clinic.site, *clinic.site.rglob("*")]
    assert {"settings.env", "secrets.env", "backups", "logs"} <= {p.name for p in ours}
    assert [str(p) for p in ours if p.stat().st_mode & 0o077 and p.relative_to(clinic.site).parts[:1] != ("map",)] == []


def test_the_image_can_read_its_own_files_whatever_modes_they_had(tmp_path):
    built_as_root = (ROOT / "Dockerfile").read_text(encoding="utf-8").split("\nUSER ")[0].splitlines()
    copied = [line.split()[1:] for line in built_as_root if line.startswith("COPY ") and "requirements" not in line]
    assert ["app", "./app"] in copied
    for source, target in copied:
        if (ROOT / source).is_dir():
            shutil.copytree(ROOT / source, tmp_path / target)
        else:
            (tmp_path / target).mkdir(exist_ok=True)
            shutil.copy(ROOT / source, tmp_path / target)
    private(tmp_path)
    assert closed(tmp_path.rglob("*"))
    for line in built_as_root:
        if line.startswith("RUN chmod "):
            subprocess.run(["/bin/sh", "-c", line.removeprefix("RUN ")], cwd=tmp_path, check=True)
    assert closed(tmp_path.rglob("*")) == []


# --- the checks on the answers ----------------------------------------------------------------------------------


@pytest.mark.parametrize("version, enough", [
    ("2.23.3", False), ("v1.29.2", False), ("v2.24.0-desktop.1", True), ("5.5.0", True), ("dev", True)])
def test_an_old_docker_compose_is_refused_before_any_question(fresh, version, enough):
    fresh.tell("compose-version", version)
    code, screen = fresh.run("install", stop_at="The web address people will open")
    assert code == (130 if enough else 1), screen
    assert enough or f"Docker Compose 2.24 or later is needed, and this server has {version.lstrip('v')}." in screen
    assert not (fresh.site / "settings.env").exists()


@pytest.mark.parametrize("containers, said", [
    ("/srv/referralfinderx-server/deploy", "installed from /srv/referralfinderx-server. Nothing was changed."),
    ("", "The database of an earlier install is still on this server"),
])
def test_a_second_folder_does_not_install_over_the_first(fresh, containers, said):
    fresh.tell("volume-list", "rfx-test_db")
    fresh.tell("ps-list", containers)
    code, screen = fresh.run("install", stop_at="The web address people will open")
    assert code == 1, screen
    assert said in " ".join(screen.split())
    assert not (fresh.site / "secrets.env").exists() and not any(c.startswith("build") for c in fresh.calls())


def test_the_folder_that_was_installed_goes_on_beside_its_own_database(installed):
    installed.tell("volume-list", "rfx-test_db")
    code, screen = installed.run("install", answers=[("Make a new setup link", "n")])
    assert code == 0, screen


def test_an_address_that_leads_elsewhere_is_said_with_both_addresses(fresh):
    fresh.tell("dns", "referrals.example.org 203.0.113.9\nright.example.org 192.0.2.10 2001:db8::10")
    fresh.tell("own-addresses", "192.0.2.10\n2001:db8::10")
    code, screen = fresh.run("install", stop_at="Your clinic's name", answers=[
        ("The web address", "referrals.example.org"), ("how this server is reached", ""),
        ("wait a few minutes, and answer again", "right.example.org")])
    assert code == 130, screen
    assert ("referrals.example.org points to 203.0.113.9, but this server's own address is 192.0.2.10 and 2001:db8::10."
            in screen)
    assert "right.example.org points to this server" in screen
    assert fresh.setting("RFX_WEB_ADDRESS") == "https://right.example.org"


def test_an_address_behind_a_router_is_accepted_when_the_person_says_so(fresh):
    fresh.tell("own-addresses", "10.0.0.4")
    code, screen = fresh.run("install", stop_at="Your clinic's name", answers=[
        ("The web address", "referrals.example.org"), ("how this server is reached", "y")])
    assert code == 130 and fresh.setting("RFX_WEB_ADDRESS") == "https://referrals.example.org", screen


def test_accented_names_are_kept_as_typed_and_shown_in_the_app(fresh):
    code, screen = fresh.run("install", answers=[
        *ADDRESS, ("Your clinic's name", "Clínica Señora de la Paz"),
        ("The first person's name", "José <Muñoz>"), ("Use 2 to 80 letters", "José Muñoz"),
        ("Their work email", "jose@eastside.example.org"), *CONTACT, *ENTRA, *STATES])
    assert code == 0 and "The setup link for José Muñoz." in screen, screen
    assert (fresh.setting("RFX_CLINIC_SLUG"), fresh.setting("RFX_USERNAME")) == ("clinica-senora-de-la-paz", "jose.munoz")
    engine = create_engine(fresh.database)
    with Session(engine) as db:
        master = db.scalars(select(User).where(User.role == Role.owner)).one()
        assert (master.display_name, master.username) == ("José Muñoz", "jose.munoz")
        assert db.scalars(select(Organization.name).where(Organization.kind == "tenant")).one() == "Clínica Señora de la Paz"
    engine.dispose()
    code, screen = fresh.run("unlock", answers=[
        ("José Muñoz", "1"), ("Who asked", "José called"), ("Your own name", "Zoë Núñez"), ("Their work email", ""),
        ("Make the link", "")])
    assert code == 0 and len(LINK.findall(screen)) == 1, screen


def test_the_claim_with_the_work_address_is_asked_for_entra_too(installed):
    assert installed.setting("RFX_OIDC_EMAIL_CLAIM") == "preferred_username"
    code, screen = installed.run("change", answers=[
        ("want to change", "4"), ("How do people", ""), ("Your tenant id", ""), ("The API's Application", ""),
        ("The web app's Application", ""), ("holds the person's work address", "mail"),
        ("It can be email, preferred_username or upn", "email"), ("Conditional Access", ""), THAT_IS_ALL, NO_LINK])
    assert code == 0 and installed.setting("RFX_OIDC_EMAIL_CLAIM") == "email", screen
    assert builds(installed) == 0  # the server reads it; the web app was not built from it
