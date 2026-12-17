"""The per-clinic typed-tags switch.

Switch off: a held clinic's `/me` carries no `tag_types` key (not even
null), an org with specialty links on carries none, statement counts do not
move, and held and links-on `scope=search` options are byte-equal to the
capture taken before the switch existed. A switched-on clinic beside the
golden clinic changes none of its 47 reads. Switch on (hand-made tags + links
on a held fixture clinic): `/me` `tag_types: true`, `links_apply` true,
`release1_search_applies` still false, and the options fold.
Fictional fixture data only.
"""
import ast
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import clinic_tags, tag_search
from app.db import get_db
from app.main import app
from app.models import Office, OfficeTag, Organization, Role, Subspecialty, Tag, User

from ._specialty_links import turn_on_specialty_links

from .conftest import auth_headers
from . import clinic_golden

# The golden capture was made when Family Medicine and Pediatrics were hidden categories. The proof here is that
# other features leave the clinic's reads unchanged, so it runs with that list filled
# (tests/fixtures/reserved-categories.json); the shipped list is empty (tests/test_hidden_categories_default.py).
pytestmark = pytest.mark.usefixtures("filled_reserved_list")

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "clinic_golden.json"


def _user(db_session, org, name):
    email = f"{name}@tagswitch.example.org"
    db_session.add(User(
        org_id=org.id, username=name, email=email,
        auth_email=email, role=Role.staff,
    ))
    db_session.flush()
    return email


@pytest.fixture()
def held(db_session):
    """A held clinic with hand-made library-like tags + links (no catch-up
    tool: the tool owns the switch, not the writer)."""
    org = Organization(name="Tags Switch Fixture Clinic", slug="tags-switch-fixture-clinic")
    db_session.add(org)
    db_session.flush()
    staff = _user(db_session, org, "tsstaff")

    def office(name, sub, closed=False):
        o = Office(org_id=org.id, provider_name=name, subspecialty=sub,
                   is_closed=closed)
        db_session.add(o)
        return o

    offices = {
        "pedi": office("Fixture Pedi Therapy Office", "Pedi Therapy"),
        "pedi_closed": office("Fixture Pedi Closed Office", "Pedi Therapy", closed=True),
        "sleep": office("Fixture Sleep Office", "Sleep"),
        "study": office("Fixture Sleep Study Office", "Sleep Study"),
        "dental": office("Fixture Dental Sleep Office", "Dental Sleep Med"),
        "zebra": office("Fixture Zebra Office", "Zebra Therapy"),
    }
    db_session.add(Subspecialty(org_id=org.id, name="Quill Catalog Only"))
    db_session.flush()

    def tag(name, tag_type, vocab_key):
        t = Tag(org_id=org.id, name=name, tag_type=tag_type, vocab_key=vocab_key)
        db_session.add(t)
        return t

    tags = {
        "pedi": tag("Pediatric Counseling and Therapy", "service",
                    "service:pediatric-counseling-and-therapy"),
        "sleep": tag("Sleep Medicine", "subspecialty", "subspecialty:sleep-medicine"),
        "study": tag("Sleep Study", "test", "test:sleep-study"),
    }
    db_session.flush()
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["pedi"].id,
                             tag_id=tags["pedi"].id))
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["pedi_closed"].id,
                             tag_id=tags["pedi"].id))
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["sleep"].id,
                             tag_id=tags["sleep"].id))
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["study"].id,
                             tag_id=tags["study"].id))
    db_session.commit()
    return {"org": org, "staff": staff, "offices": offices, "tags": tags}


@pytest.fixture()
def api(db_session, held):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def r1(api, db_session):
    """An org with specialty links on (access granted) beside the held clinic."""
    org = Organization(name="Tags Switch R1 Clinic", slug="tags-switch-r1-clinic")
    turn_on_specialty_links(org)
    db_session.add(org)
    db_session.flush()
    staff = _user(db_session, org, "tsr1staff")
    db_session.add(Office(org_id=org.id, provider_name="Fixture R1 Office",
                          subspecialty="Echocardiography, Zebra Therapy"))
    db_session.commit()
    return {"org": org, "staff": staff}


def _count(db_session, fn):
    statements = []
    listener = lambda *a, **k: statements.append(1)  # noqa: E731
    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return result, len(statements)


# --- the switch itself ----------------------------------------------------------


def test_typed_tags_on_needs_an_opted_in_non_core_org(db_session, held):
    org_id = held["org"].id
    assert clinic_tags.typed_tags_on(db_session, org_id) is False
    assert clinic_tags.tags_only(db_session, org_id) is False
    held["org"].typed_tags = True
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, org_id) is True
    assert clinic_tags.tags_only(db_session, org_id) is True


def test_typed_tags_on_refuses_the_core_and_the_missing(db_session, held):
    held["org"].typed_tags = True
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, "no-such-org") is False
    core = Organization(name="Tags Switch Core", slug="tags-switch-core", kind="core",
                        typed_tags=True)
    db_session.add(core)
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, core.id) is False


def test_tags_only_is_false_for_a_links_on_org(db_session, r1):
    r1["org"].typed_tags = True
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, r1["org"].id) is True
    assert clinic_tags.tags_only(db_session, r1["org"].id) is False


def test_links_apply_follows_the_switch(db_session, held, r1):
    assert tag_search.links_apply(db_session, held["org"].id) is False
    assert tag_search.links_apply(db_session, r1["org"].id) is True
    held["org"].typed_tags = True
    db_session.commit()
    assert tag_search.links_apply(db_session, held["org"].id) is True
    from app.specialty_links import release1_search_applies
    assert release1_search_applies(db_session, held["org"].id) is False


# --- switch off: nothing changes --------------------------------------------------


def test_switch_off_me_has_no_tag_types_key(api, held, r1):
    body = api.get("/me", headers=auth_headers(held["staff"])).json()
    assert "tag_types" not in body
    assert "release1" not in body
    body = api.get("/me", headers=auth_headers(r1["staff"])).json()
    assert "tag_types" not in body
    assert body["release1"] is True


def test_switch_off_search_options_are_todays_bytes(api, held, r1, db_session):
    """The held half is today's bytes (captured before the switch existed):
    held `scope=search` options byte-equal with the switch off, even with tag
    rows present but the flag down. The links-on half carries the additive
    `abbreviation` key; every other byte is unchanged."""
    default = api.get("/subspecialties",
                      headers=auth_headers(held["staff"])).json()
    assert default == [
        {"value": "Dental Sleep Med", "count": 1},
        {"value": "Pedi Therapy", "count": 2},
        {"value": "Quill Catalog Only", "count": 0},
        {"value": "Sleep", "count": 1},
        {"value": "Sleep Study", "count": 1},
        {"value": "Zebra Therapy", "count": 1},
    ]
    search = api.get("/subspecialties", params={"scope": "search"},
                     headers=auth_headers(held["staff"])).json()
    assert [(o["value"], o["count"]) for o in search] == [
        (o["value"], o["count"]) for o in default]
    assert {o["value"]: o.get("type") for o in search} == {
        "Dental Sleep Med": "subspecialty",
        "Pedi Therapy": "service",
        "Quill Catalog Only": "subspecialty",
        "Sleep": "subspecialty",
        "Sleep Study": "test",
        "Zebra Therapy": None,
    }
    search = api.get("/subspecialties", params={"scope": "search"},
                     headers=auth_headers(r1["staff"])).json()
    # Echocardiography carries the vocabulary's short form; options
    # without one (Zebra Therapy) stay exactly as before.
    assert search == [
        {"value": "Echocardiography", "count": 1, "type": "test",
         "abbreviation": "Echo"},
        {"value": "Zebra Therapy", "count": 1},
    ]


def test_switch_off_subspecialties_pick_is_todays(api, held):
    assert {o["provider_name"] for o in api.get(
        "/offices", params={"subspecialties": "Sleep"},
        headers=auth_headers(held["staff"])).json()} == {
        "Fixture Sleep Office", "Fixture Sleep Study Office",
        "Fixture Dental Sleep Office"}


def test_no_new_statements(db_session, held):
    """The switch reads the org row the access checks already load: switching on
    costs no statement in the option build or the `/me` payload."""
    from app.main import _me_payload

    org_id = held["org"].id
    user = db_session.query(User).filter(
        User.email == held["staff"]).one()
    db_session.expire_all()
    _, off_options = _count(
        db_session, lambda: tag_search.search_tag_options(
            db_session, org_id, widen=True))
    db_session.expire_all()
    _, off_me = _count(db_session, lambda: _me_payload(user, db_session))
    held["org"].typed_tags = True
    db_session.commit()
    db_session.expire_all()
    _, on_options = _count(
        db_session, lambda: tag_search.search_tag_options(
            db_session, org_id, widen=True))
    db_session.expire_all()
    _, on_me = _count(db_session, lambda: _me_payload(user, db_session))
    assert off_options <= 6
    assert on_options <= 6
    assert on_me == off_me


def test_route_level_gate_reads_stay_within_six_without_held_references(
        db_session, held):
    """Production-like: no strong reference to the org row anywhere (the
    session's identity map is weak, so each check's `db.get` would re-read
    it). The route calls `links_apply` then `search_tag_options`, and the
    whole widened read — checks included — stays within 6 statements."""
    org_id = held["org"].id
    held["org"].typed_tags = True
    db_session.commit()
    db_session.expunge_all()
    statements = []
    listener = lambda *a, **k: statements.append(1)  # noqa: E731
    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert tag_search.links_apply(db_session, org_id) is True
        options = tag_search.search_tag_options(
            db_session, org_id, widen=True)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert options
    assert len(statements) <= 6, len(statements)


def test_options_route_statement_budget_without_held_references(db_session, held, r1):
    """Coordinators surface offices mainly through the search FILTERS, so the
    filter path's statement budget is the critical one. With no held references
    anywhere (`expunge_all`, so the session's weak identity map holds nothing),
    a links-on org's `links_apply` + `search_tag_options` route costs exactly 5
    statements, and a switched-on held clinic costs at most 5."""
    r1_id = r1["org"].id
    held["org"].typed_tags = True
    db_session.commit()
    held_id = held["org"].id
    db_session.expunge_all()
    statements = []
    listener = lambda *a, **k: statements.append(1)  # noqa: E731
    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert tag_search.links_apply(db_session, r1_id) is True
        options = tag_search.search_tag_options(
            db_session, r1_id, widen=True)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert options
    assert len(statements) == 5, len(statements)

    db_session.expunge_all()
    statements = []
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert tag_search.links_apply(db_session, held_id) is True
        options = tag_search.search_tag_options(
            db_session, held_id, widen=True)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert options
    assert len(statements) <= 5, len(statements)


def test_a_switched_on_clinic_beside_the_golden_clinic_changes_nothing(tmp_path):
    """Flag-off pin: the golden clinic beside a second
    clinic with `typed_tags` true and tags + links — all 47 reads byte-equal."""
    db = clinic_golden.make_session(str(tmp_path / "clinic.db"))
    try:
        data = clinic_golden.build_clinic(db)
        other = Organization(name="Switched Neighbour Clinic",
                             slug="switched-neighbour-clinic", typed_tags=True)
        db.add(other)
        db.flush()
        # A negative id, as the existing beside-clinic tests do: the office
        # the edit section creates keeps the id it got on the old code.
        office = Office(id=-1, org_id=other.id, provider_name="Neighbour Sleep Office",
                        subspecialty="Sleep")
        db.add(office)
        db.flush()
        mark = Tag(org_id=other.id, name="Neighbour Mark", tag_type="subspecialty")
        db.add(mark)
        db.flush()
        db.add(OfficeTag(org_id=other.id, office_id=office.id, tag_id=mark.id))
        db.commit()
        now = clinic_golden.capture(db, data)
        before = json.loads(GOLDEN.read_text(encoding="utf-8"))
        assert sorted(now) == sorted(before)
        for key in sorted(before):
            assert now[key] == before[key], key
    finally:
        db.close()


# --- switch on: /me and the fold --------------------------------------------------


def test_switch_on_me_reports_tag_types(api, held, db_session):
    held["org"].typed_tags = True
    db_session.commit()
    body = api.get("/me", headers=auth_headers(held["staff"])).json()
    assert body["tag_types"] is True


def test_switch_on_options_fold(api, held, db_session):
    """No catalog-only options; a text spelling folds
    into its linked tag only when every whole-token holder is in the tag's
    pick result."""
    held["org"].typed_tags = True
    db_session.commit()
    options = api.get("/subspecialties", params={"scope": "search"},
                      headers=auth_headers(held["staff"])).json()
    by_value = {o["value"]: o for o in options}
    # Library tags are typed options.
    assert by_value["Pediatric Counseling and Therapy"]["type"] == "service"
    assert by_value["Pediatric Counseling and Therapy"]["count"] == 2
    assert by_value["Sleep Medicine"]["type"] == "subspecialty"
    assert by_value["Sleep Study"]["type"] == "test"
    # No catalog-only option: nothing carries "Quill Catalog Only".
    assert "Quill Catalog Only" not in by_value
    # "Pedi Therapy" folds: every holder (open + closed) is linked to its tag.
    assert "Pedi Therapy" not in by_value
    # "Sleep" folds: the Sleep Study / Dental Sleep Med offices hold it as a
    # substring only, never as a whole token, so they are not holders.
    assert "Sleep" not in by_value
    # A spelling with an unlinked holder stays: nothing links Zebra Therapy.
    assert by_value["Zebra Therapy"]["count"] == 1
    assert "type" not in by_value["Zebra Therapy"]
    # Every option's count is its pick's result, closed included.
    for option in options:
        wire = f"{option.get('type', 'any')}:{option['value']}"
        got = api.get("/offices", params={"tags": wire, "include_closed": "true"},
                      headers=auth_headers(held["staff"]))
        assert got.status_code == 200, wire
        assert len(got.json()) == option["count"], wire


def test_switch_on_tag_type_filter_and_default_subspecialties(api, held, db_session):
    """With the switch on, `scope=search&tag_type=subspecialty`
    lists neither `Sleep` nor `Pedi Therapy`, every listed option's count
    equals its pick's result, and the default `/subspecialties` is the
    switch-off capture (`test_switch_off_search_options_are_todays_bytes`)."""
    held["org"].typed_tags = True
    db_session.commit()
    headers = auth_headers(held["staff"])
    options = api.get("/subspecialties", params={"scope": "search", "tag_type": "subspecialty"},
                      headers=headers).json()
    by_value = {o["value"]: o for o in options}
    assert "Sleep" not in by_value
    assert "Pedi Therapy" not in by_value
    for option in options:
        assert option.get("type") == "subspecialty", option
        got = api.get("/offices", params={"tags": f"subspecialty:{option['value']}",
                                          "include_closed": "true"}, headers=headers)
        assert got.status_code == 200, option
        assert len(got.json()) == option["count"], option
    assert api.get("/subspecialties", headers=headers).json() == [
        {"value": "Dental Sleep Med", "count": 1},
        {"value": "Pedi Therapy", "count": 2},
        {"value": "Quill Catalog Only", "count": 0},
        {"value": "Sleep", "count": 1},
        {"value": "Sleep Study", "count": 1},
        {"value": "Zebra Therapy", "count": 1},
    ]


def test_switch_on_sleep_pick_excludes_substring_only_offices(api, held, db_session):
    """The Sleep Medicine pick returns no office whose only
    sleep token is `Sleep Study` or `Dental Sleep Med`."""
    held["org"].typed_tags = True
    db_session.commit()
    headers = auth_headers(held["staff"])
    for wire in ("subspecialty:Sleep Medicine", "any:Sleep Medicine"):
        names = {o["provider_name"] for o in api.get(
            "/offices", params={"tags": wire, "include_closed": "true"},
            headers=headers).json()}
        assert names == {"Fixture Sleep Office"}, wire


def test_sleep_stays_when_a_holder_is_unlinked(api, held, db_session):
    """The fold's holder rule both ways: one more office holding `Sleep` as
    a whole token, without a link, keeps the spelling as an option."""
    held["org"].typed_tags = True
    db_session.commit()
    headers = auth_headers(held["staff"])
    db_session.add(Office(org_id=held["org"].id,
                          provider_name="Fixture Unlinked Sleep Office",
                          subspecialty="Sleep"))
    db_session.commit()
    options = api.get("/subspecialties", params={"scope": "search"},
                      headers=headers).json()
    by_value = {o["value"]: o for o in options}
    assert by_value["Sleep"]["type"] == "subspecialty"
    # The count is the pick's result (ILIKE `%Sleep%` over the text, plus the
    # tag's links): the substring offices count here, even though only whole
    # tokens count as holders for the fold.
    assert by_value["Sleep"]["count"] == 4
    got = api.get("/offices", params={"tags": "subspecialty:Sleep",
                                      "include_closed": "true"}, headers=headers)
    assert len(got.json()) == by_value["Sleep"]["count"]


def test_switch_on_subspecialties_filter_unchanged(api, held, db_session):
    """`subspecialties=` is byte-identical with the
    switch on."""
    headers = auth_headers(held["staff"])
    before = {o["provider_name"] for o in api.get(
        "/offices", params={"subspecialties": "Sleep"}, headers=headers).json()}
    held["org"].typed_tags = True
    db_session.commit()
    after = {o["provider_name"] for o in api.get(
        "/offices", params={"subspecialties": "Sleep"}, headers=headers).json()}
    assert after == before == {
        "Fixture Sleep Office", "Fixture Sleep Study Office",
        "Fixture Dental Sleep Office"}


# --- resolve_name / resolve_token --------------------------------------------------


def test_resolve_name_reads_the_vocabulary_first():
    assert clinic_tags.resolve_name("Sleep") == (
        "Sleep Medicine", "subspecialty", "subspecialty:sleep-medicine")
    assert clinic_tags.resolve_name("Pedi Therapy") == (
        "Pediatric Counseling and Therapy", "service",
        "service:pediatric-counseling-and-therapy")


def test_resolve_name_never_returns_specialty(monkeypatch):
    """A fictional specialty-like pair: the name IS a specialty, but the
    token rule only walks the tag kinds, so it resolves to the fallback tag
    kind, never `specialty`."""
    from app import vocabulary as _vocabulary

    custom = _vocabulary.Vocabulary([
        {"key": "specialty:quill-cardiology", "kind": "specialty",
         "canonical": "Quill Cardiology"},
        {"key": "subspecialty:quill-cardiology", "kind": "subspecialty",
         "canonical": "Quill Cardiology"},
    ])
    monkeypatch.setattr(_vocabulary, "load", lambda path=None: custom)
    assert custom.lookup("specialty", "Quill Cardiology") != []
    resolved = clinic_tags.resolve_name("Quill Cardiology")
    assert resolved == ("Quill Cardiology", "subspecialty", "subspecialty:quill-cardiology")
    assert resolved[1] != "specialty"


def test_resolve_name_skips_reserved_and_misses_to_none(monkeypatch):
    from app import vocabulary as _vocabulary

    entries = [
        _vocabulary.Entry(key="service:quill-kept", kind="service",
                          canonical="Quill Kept", reserved=True),
        _vocabulary.Entry(key="test:quill-kept", kind="test",
                          canonical="Quill Kept"),
    ]
    monkeypatch.setattr(_vocabulary, "lookup_token", lambda text: entries)
    assert clinic_tags.resolve_name("Quill Kept") == (
        "Quill Kept", "test", "test:quill-kept")
    monkeypatch.setattr(_vocabulary, "lookup_token", lambda text: [])
    assert clinic_tags.resolve_name("Zebra Therapy") is None


def test_resolve_token_finds_by_vocab_key_then_creates(db_session, held):
    org_id = held["org"].id
    found = clinic_tags.resolve_token(db_session, org_id, "Pedi Therapy", create=False)
    assert found.id == held["tags"]["pedi"].id
    made = clinic_tags.resolve_token(db_session, org_id, "Dental Sleep Med", create=True)
    assert (made.name, made.tag_type, made.vocab_key) == (
        "Dental Sleep Medicine", "subspecialty", "subspecialty:dental-sleep-medicine")
    assert made.abbreviation == "" and made.subspecialty_id is None
    assert made.id is not None  # flushed, so the id is assigned
    db_session.rollback()  # never commits: the created row goes away
    assert db_session.query(Tag).filter(
        Tag.org_id == org_id,
        Tag.vocab_key == "subspecialty:dental-sleep-medicine").count() == 0


def test_resolve_token_reads_do_not_write(db_session, held):
    org_id = held["org"].id
    clinic_tags.resolve_token(db_session, org_id, "Pedi Therapy", create=False)
    clinic_tags.resolve_token(db_session, org_id, "Zebra Therapy", create=False)
    assert not db_session.new


def test_resolve_token_falls_back_to_the_same_named_active_tag(db_session, held):
    """A clinic mark (no vocabulary hit) resolves to the org's active tag of
    the same normalized name, else None."""
    org_id = held["org"].id
    assert clinic_tags.resolve_name("Quill Mark Kept") is None
    mark = Tag(org_id=org_id, name="Quill Mark Kept", tag_type="subspecialty")
    db_session.add(mark)
    db_session.commit()
    found = clinic_tags.resolve_token(db_session, org_id, "quill  mark kept", create=False)
    assert found.id == mark.id
    assert clinic_tags.resolve_token(
        db_session, org_id, "Quill Never Kept", create=False) is None


# --- the org-row cache follows the session ----------------------


def test_org_row_survives_expunge_all_after_commit(db_session, held):
    """Commit, `expunge_all()`, then an access check: the cached object is detached,
    so the check re-reads instead of raising DetachedInstanceError."""
    org_id = held["org"].id
    assert clinic_tags.typed_tags_on(db_session, org_id) is False
    held["org"].typed_tags = True
    db_session.commit()
    db_session.expunge_all()
    assert clinic_tags.typed_tags_on(db_session, org_id) is True
    assert clinic_tags.tags_only(db_session, org_id) is True


def test_org_row_reads_current_value_after_close_and_reuse(db_session, held):
    """`close()` then reuse of the session: a raw flip made in between is
    read, not the stale cached value."""
    org_id = held["org"].id
    assert clinic_tags.typed_tags_on(db_session, org_id) is False
    db_session.close()
    db_session.execute(
        Organization.__table__.update()
        .where(Organization.__table__.c.id == org_id)
        .values(typed_tags=True))
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, org_id) is True
    db_session.close()
    db_session.execute(
        Organization.__table__.update()
        .where(Organization.__table__.c.id == org_id)
        .values(typed_tags=False))
    db_session.commit()
    assert clinic_tags.typed_tags_on(db_session, org_id) is False


def test_org_row_does_not_keep_a_rolled_back_org(db_session):
    """An org created then rolled back is gone: `typed_tags_on` is False,
    no stale True, and a missing org is never cached as None."""
    org = Organization(name="Rolled Back Switch Clinic", slug="rolled-back-switch-clinic")
    db_session.add(org)
    db_session.flush()
    org_id = org.id
    org.typed_tags = True
    assert clinic_tags.typed_tags_on(db_session, org_id) is True
    db_session.rollback()
    assert clinic_tags.typed_tags_on(db_session, org_id) is False
    assert clinic_tags.org_row(db_session, org_id) is None
    assert org_id not in db_session.info.get("rfx_org_rows", {})


# --- model default and the assignment ban -------------------------------------------


def test_fresh_org_defaults_typed_tags_to_false(db_session):
    org = Organization(name="Fresh Switch Clinic", slug="fresh-switch-clinic")
    db_session.add(org)
    db_session.flush()
    assert org.typed_tags is False
    db_session.expire(org)
    assert org.typed_tags is False


def test_no_app_module_assigns_typed_tags():
    """Only the catch-up tool may write the
    switch — no module under `app/` assigns it."""
    root = Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        # utf-8-sig: one pre-existing module carries a BOM; the parse must
        # still see every file.
        source = path.read_text(encoding="utf-8-sig")
        offenders.extend(
            f"{path.name}:{lineno}"
            for lineno in _scan_source(source, path.name))
    # Only the model's own column declaration may write-shape the name: the
    # switch is stored there, never written by a route or hook.
    assert offenders == []


def _scan_source(source: str, path_name: str) -> list[int]:
    """Line numbers in `source` that write-shape `typed_tags`: an attribute
    or bare-name store, a `setattr`, a call keyword (`Organization(
    typed_tags=True)`, `.values(typed_tags=…)`), or a string constant
    holding it (a dict key like `update({"typed_tags": …})`, or raw SQL
    text). A bare string statement (a docstring) is prose, not a write."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    lines: set[int] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr == "typed_tags"
                and isinstance(node.ctx, ast.Store)):
            lines.add(node.lineno)
        elif (isinstance(node, ast.Name) and node.id == "typed_tags"
                and isinstance(node.ctx, ast.Store)
                and not _is_column_declaration(path_name, parents, node)):
            lines.add(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "setattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "typed_tags"):
            lines.add(node.lineno)
        elif isinstance(node, ast.keyword) and node.arg == "typed_tags":
            lines.add(node.lineno)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and "typed_tags" in node.value
                and not isinstance(parents.get(node), ast.Expr)):
            lines.add(node.lineno)
    return sorted(lines)


def _is_column_declaration(path_name, parents, node) -> bool:
    """`typed_tags = Column(...)` in `app/models.py` — the storage itself."""
    if path_name != "models.py":
        return False
    parent = parents.get(node)
    return (isinstance(parent, ast.Assign) and isinstance(parent.value, ast.Call)
            and isinstance(parent.value.func, ast.Name)
            and parent.value.func.id == "Column")


def test_assignment_scanner_flags_every_write_shape():
    """Self-test: the scanner flags each way of writing the
    switch, and stays quiet for prose and the column's own declaration."""
    cases = [
        ("org.typed_tags = True", True),
        ("typed_tags = True", True),
        ('setattr(org, "typed_tags", True)', True),
        ("Organization(typed_tags=True)", True),
        ("query.values(typed_tags=True)", True),
        ('update({"typed_tags": True})', True),
        ('text("ALTER TABLE organizations DROP COLUMN typed_tags")', True),
        ('"""prose: organizations.typed_tags, read by two gates."""', False),
        ("typed_tags = Column(Boolean)", False),  # models.py storage itself
    ]
    for snippet, flagged in cases:
        path_name = "models.py" if "Column(" in snippet else "probe.py"
        got = _scan_source(snippet, path_name)
        assert (got != []) is flagged, snippet
    assert _scan_source('REQUIRED_COLUMNS = ("org_id", "typed_tags")', "probe.py") != []
