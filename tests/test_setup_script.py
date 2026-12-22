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
    assert code == 0 and installed.setting("RFX_MAP_STATES") == "RI,MA" and builds(installed) == 0, screen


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


# --- the checks on the answers ----------------------------------------------------------------------------------


@pytest.mark.parametrize("version, enough", [
    ("2.23.3", False), ("v1.29.2", False), ("v2.24.0-desktop.1", True), ("5.5.0", True), ("dev", True)])
def test_an_old_docker_compose_is_refused_before_any_question(fresh, version, enough):
    fresh.tell("compose-version", version)
    code, screen = fresh.run("install", stop_at="The web address people will open")
    assert code == (130 if enough else 1), screen
    assert enough or f"Docker Compose 2.24 or later is needed, and this server has {version.lstrip('v')}." in screen
    assert not (fresh.site / "settings.env").exists()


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
