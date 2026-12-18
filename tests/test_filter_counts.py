"""GET /directory/filter-counts (app/filter_counts.py).

- Parity: every count equals the search with only that one criterion,
  through `OfficeQuery` and the directory's own `apply_office_filters` --
  under every combination of the page's three
  toggles, in a clinic without specialty links and in an organization with them beside it. The
  default toggles are also checked against the live `GET /offices` route.
- Include closed counts the closed offices the chip would add:
  `OfficeQuery(include_closed=True)` minus `OfficeQuery(include_closed=False)`.
- No N+1: three statements for the plans, places and chips and a fixed
  handful for the specialties, whatever the size of the catalog.
- Specialties every option `GET /specialties`
  lists, each counted as the one-specialty search under the same toggles,
  closed-office rule as the other facets (the tiers: own text,
  the practice's specialty when blank, office and person labels, subspecialty
  tokens, links).
- Lite and up and an invited guest (Lite with an expiry), in either organization
  read it; counts only; a second
  organization's offices, plans and places never appear.

Fictional fixture data only. SQLite (the suite's `db_session`, foreign keys on).
"""
from __future__ import annotations

import itertools
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app import filter_counts as fc
from app.models import (
    DirectoryGroup,
    Facility,
    InsurancePlan,
    LocationMapping,
    Office,
    OfficeInsuranceStatus,
    OfficeProvider,
    OfficeTag,
    Organization,
    Practice,
    Provider,
    ProviderTag,
    Role,
    Specialty,
    Status,
    Tag,
    Town,
    User,
)
from app.routers.specialties import _specialty_option_counts

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

# These worlds hold one office in a hidden category, to prove a count is the search with the hidden-categories
# list filled (tests/fixtures/reserved-categories.json). The shipped list is empty: the last test here counts the
# same office in, as every deployment does by default.
pytestmark = pytest.mark.usefixtures("filled_reserved_list")

PATH = "/directory/filter-counts"
TOUCHED = {"location": "2026-10-01T12:00:00+00:00"}
TOGGLES = list(itertools.product((False, True), (True, False), (False, True)))  # np, su, ic
# The answer includes `places`, the typed location ids' counts.
KEYS = {"insurances", "towns", "counties", "places", "specialties", "new_patients", "new_patients_taking", "spanish",
        "include_closed"}


# ─── The fixture: one clinic shaped to exercise every rule ───────────────────


def build_world(db, org: Organization, prefix: str) -> dict:
    """Plans, mappings and offices covering each count rule. Names carry
    `prefix` so two organizations never share a value."""
    p = prefix
    plans = {n: InsurancePlan(org_id=org.id, name=f"{p} {n}", sort_order=i)
             for i, n in enumerate(("Zeta Health", "Alpha Care", "Unused Plan"))}
    db.add_all(plans.values())
    towns = {n: f"{p}{n}" for n in ("Harbor", "Mill", "Ridge")}
    counties = {"east": f"{p} East County", "west": f"{p} West County"}
    db.add_all([
        LocationMapping(org_id=org.id, town=towns["Harbor"], region=counties["east"]),
        LocationMapping(org_id=org.id, town=towns["Mill"], region=counties["east"]),
        LocationMapping(org_id=org.id, town=towns["Ridge"], region=counties["west"]),
    ])
    town_row = Town(org_id=org.id, name=towns["Ridge"])
    db.add(town_row)
    group = DirectoryGroup(org_id=org.id, name=f"{p} Fixture Group")
    db.add(group)
    db.flush()
    facility = Facility(org_id=org.id, group_id=group.id, name=f"{p} Fixture Site")
    db.add(facility)
    db.flush()

    def office(name, **kw):
        row = Office(org_id=org.id, provider_name=f"{p} {name}", specialty=kw.pop("specialty", "Cardiology"),
                     touched_fields=kw.pop("touched_fields", {}), **kw)
        db.add(row)
        return row

    o = {
        # Open, the old location rule, Spanish, taking new patients.
        "harbor": office("Harbor Heart", location=towns["Harbor"], region=counties["east"],
                         spanish=Status.accepted, new_patients=Status.accepted),
        # Open, declines new patients; mixed-case place text.
        "mill": office("Mill Cardio", location=towns["Mill"].upper(), region=counties["east"].lower(),
                       spanish=Status.declined, new_patients=Status.declined),
        # Open, linked, touched location, no region: the region from its text's mapping.
        "ridge_text": office("Ridge Text Clinic", location=towns["Ridge"], region="", facility_id=facility.id,
                             group_id=group.id, touched_fields=dict(TOUCHED), new_patients=Status.unknown),
        # Open, linked, untouched, no text at all: the town from its link,
        # the region through the town's mapping; never recorded new patients.
        "ridge_link": office("Ridge Linked Clinic", location="", region="", facility_id=facility.id,
                             group_id=group.id, town_id=town_row.id, new_patients=None),
        # Open, a reserved-category specialty: hidden at read time,
        # so counted nowhere -- the search
        # does not find it either.
        "reserved": office("Harbor Primary", specialty="Primary Care", location=towns["Harbor"],
                           region=counties["east"], new_patients=Status.accepted, spanish=Status.accepted),
        # Closed ones: one Spanish and Alpha Care, one declining new patients.
        "closed_harbor": office("Closed Harbor", location=towns["Harbor"], region=counties["east"],
                                is_closed=True, spanish=Status.accepted, new_patients=Status.accepted),
        "closed_ridge": office("Closed Ridge", location=towns["Ridge"], region=counties["west"],
                               is_closed=True, new_patients=Status.declined),
    }
    db.flush()
    zeta, alpha = plans["Zeta Health"], plans["Alpha Care"]
    for key, plan, status in (
        ("harbor", zeta, Status.accepted), ("harbor", alpha, Status.declined),
        ("mill", alpha, Status.accepted), ("mill", zeta, Status.unknown),
        ("ridge_text", zeta, Status.declined),
        ("reserved", alpha, Status.accepted),
        ("closed_harbor", alpha, Status.accepted), ("closed_ridge", zeta, Status.declined),
    ):
        db.add(OfficeInsuranceStatus(office_id=o[key].id, plan_id=plan.id, status=status))
    db.commit()
    return {"org": org, "plans": plans, "towns": towns, "counties": counties, "offices": o}


def _org(db, name, slug, purpose=None) -> Organization:
    org = Organization(name=name, slug=slug)
    if purpose in ("demo", "scan"):  # these searched the widened names, as a clinic with specialty links does
        turn_on_specialty_links(org)
    db.add(org)
    db.flush()
    return org


def _user(db, org, username, role=Role.lite, **kw) -> User:
    email = f"{username}@example.org"
    u = User(org_id=org.id, username=username, email=email, auth_email=email, role=role, **kw)
    db.add(u)
    db.commit()
    return u


def _guest(db, org, username) -> User:
    """An invited guest: a Lite account with an expiry."""
    return _user(db, org, username, analytics_excluded=True, display_name="Demo visitor",
                 expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))


@pytest.fixture()
def worlds(db_session, seeded):
    """The seeded clinic (held), a held fixture clinic and an organization
    with specialty links on (demo purpose), each with its own world."""
    held = _org(db_session, "Fixture Counts Clinic", "fixture-counts-clinic")
    wide = _org(db_session, "Fixture Counts Preview", "fixture-counts-preview", purpose="demo")
    out = {"held": build_world(db_session, held, "Kestrel"), "wide": build_world(db_session, wide, "Osprey")}
    _user(db_session, held, "fc-held-lite")
    _user(db_session, wide, "fc-wide-lite")
    return out


# ─── Parity ──────────────────────────────────────────────────────────────────


def _reference(db, org_id, **kw) -> set[int]:
    """The ids the one-criterion search finds: OfficeQuery through the
    directory's own filter."""
    return {oid for (oid,) in fc.matching_offices(db, org_id, fc.empty_query(**kw), Office.id).all()}


@pytest.mark.parametrize("which", ["held", "wide"])
@pytest.mark.parametrize("np,su,ic", TOGGLES)
def test_every_count_equals_its_one_criterion_search(db_session, worlds, which, np, su, ic):
    w = worlds[which]
    org_id = w["org"].id
    mods = {"new_patients": np, "show_unknown": su, "include_closed": ic}
    got = fc.filter_counts(db_session, org_id, **mods)
    assert set(got) == KEYS

    plans = [p.name for p in sorted(w["plans"].values(), key=lambda p: (p.sort_order, p.name))]
    assert [r["value"] for r in got["insurances"]] == plans  # every plan, the catalog's order
    for row in got["insurances"]:
        assert row["count"] == len(_reference(db_session, org_id, **mods, insurances=[row["value"]])), row
    assert {r["value"] for r in got["towns"]} == set(w["towns"].values())
    assert {r["value"] for r in got["counties"]} == set(w["counties"].values())
    for row in got["towns"] + got["counties"]:
        assert row["count"] == len(_reference(db_session, org_id, **mods, locations=[row["value"]])), row
    assert got["spanish"] == len(_reference(db_session, org_id, **mods, spanish=True))
    for row in got["specialties"]:
        assert row["count"] == len(_reference(db_session, org_id, **mods, specialty=row["value"])), row
    assert got["new_patients"] == len(_reference(db_session, org_id, **{**mods, "new_patients": True}))
    # Include closed: the closed offices the chip adds, never the open list with them mixed in.
    with_closed = _reference(db_session, org_id, **{**mods, "include_closed": True})
    without = _reference(db_session, org_id, **{**mods, "include_closed": False})
    assert got["include_closed"] == len(with_closed - without) == len(with_closed) - len(without)


def test_the_numbers_themselves(db_session, worlds):
    """The default toggles, by hand, so a parity bug shared by both sides
    cannot hide: what each rule should find in the held clinic."""
    w = worlds["held"]
    got = fc.filter_counts(db_session, w["org"].id)
    plans = {r["value"]: r["count"] for r in got["insurances"]}
    towns = {r["value"]: r["count"] for r in got["towns"]}
    counties = {r["value"]: r["count"] for r in got["counties"]}
    # Four open, shown offices (the reserved-category one is
    # hidden). Show unknown on: a plan finds every one without a declined row
    # (an unknown row and no row both count).
    assert plans == {"Kestrel Zeta Health": 3, "Kestrel Alpha Care": 3, "Kestrel Unused Plan": 4}
    assert towns == {"KestrelHarbor": 1, "KestrelMill": 1, "KestrelRidge": 2}
    assert counties == {"Kestrel East County": 1 + 1, "Kestrel West County": 2}
    assert got["spanish"] == 1
    # Four open Cardiology offices; the hidden Primary Care one is no option
    # and no count, and the closed ones (also Cardiology) are
    # never counted.
    assert {r["value"]: r["count"] for r in got["specialties"]} == {"Cardiology": 4}
    assert got["new_patients"] == 3  # accepted, unknown and never recorded; not the declined one
    assert got["include_closed"] == 2
    strict = fc.filter_counts(db_session, w["org"].id, show_unknown=False)
    assert {r["value"]: r["count"] for r in strict["insurances"]} == {
        "Kestrel Zeta Health": 1, "Kestrel Alpha Care": 1, "Kestrel Unused Plan": 0}
    assert strict["new_patients"] == 1
    # Include closed adds the two closed Cardiology offices.
    wide_open = fc.filter_counts(db_session, w["org"].id, include_closed=True)
    assert {r["value"]: r["count"] for r in wide_open["specialties"]} == {"Cardiology": 6}


def test_the_app_default_toggles_match_the_live_office_list(client, db_session, worlds):
    """The same numbers from the route the app searches with (`GET /offices`,
    X-Total-Count's own query)."""
    h = auth_headers("fc-held-lite@example.org")
    for mods in ({}, {"new_patients": "true", "show_unknown": "true"},
                 {"new_patients": "true", "show_unknown": "false", "include_closed": "true"}):
        got = client.get(PATH, params=mods, headers=h)
        assert got.status_code == 200, got.text
        body = got.json()

        def listed(**criterion):
            resp = client.get("/offices", params={**mods, **criterion, "limit": 500}, headers=h)  # noqa: B023  (called within this iteration)
            assert resp.status_code == 200, resp.text
            return {o["id"] for o in resp.json()}

        for row in body["insurances"]:
            assert row["count"] == len(listed(insurances=row["value"])), (mods, row)
        for row in body["towns"] + body["counties"]:
            assert row["count"] == len(listed(locations=row["value"])), (mods, row)
        assert body["spanish"] == len(listed(spanish="true"))
        assert body["new_patients"] == len(listed(new_patients="true"))
        closed = len(listed(include_closed="true")) - len(listed(include_closed="false"))
        assert body["include_closed"] == closed, mods


# ─── Specialties ───────────────────────────────────────────────────


def add_specialty_cases(db, world: dict) -> dict:
    """Offices for each name rule `GET /specialties` resolves, on top of the
    base world: a second specialty, a blank-text office under a practice with
    a specialty, an office label, a person label, a subspecialty token, a
    closed one, and a catalog-only specialty nobody has."""
    org, p = world["org"], world["towns"]["Harbor"][:-6]
    derm = Specialty(org_id=org.id, name="Dermatology")
    ortho = Specialty(org_id=org.id, name="Orthopedics")  # in the catalog only
    db.add_all([derm, ortho])
    db.flush()
    group = db.query(DirectoryGroup).filter(DirectoryGroup.org_id == org.id).one()
    practice = Practice(org_id=org.id, group_id=group.id, name=f"{p} Skin Practice", specialty_id=derm.id)
    db.add(practice)
    db.flush()

    def office(name, **kw):
        row = Office(org_id=org.id, provider_name=f"{p} {name}", specialty=kw.pop("specialty", "Dermatology"),
                     location=kw.pop("location", world["towns"]["Mill"]), region="", touched_fields={}, **kw)
        db.add(row)
        return row

    cases = {
        "derm": office("Skin Clinic", new_patients=Status.accepted),
        # Blank text: the practice's specialty is its name (tier 0).
        "blank": office("Practice Blank", specialty="", practice_id=practice.id, group_id=group.id),
        # A subspecialty token naming another specialty (tier 1).
        "token": office("Token Clinic", subspecialty="Cardiology, Pacing"),
        "closed_derm": office("Closed Skin", is_closed=True),
    }
    db.flush()
    label = Tag(org_id=org.id, tag_type="service", name="Primary Care")
    person_tag = Tag(org_id=org.id, tag_type="service", name="Orthopedics")
    db.add_all([label, person_tag])
    db.flush()
    # An office label (tier 1): the Harbor Heart office is also found by Primary Care.
    db.add(OfficeTag(org_id=org.id, office_id=world["offices"]["harbor"].id, tag_id=label.id))
    # A person label (tier 2): a person working at the skin clinic carries Orthopedics.
    person = Provider(org_id=org.id, full_name=f"{p} Person")
    db.add(person)
    db.flush()
    db.add(OfficeProvider(org_id=org.id, office_id=cases["derm"].id, provider_id=person.id))
    db.add(ProviderTag(org_id=org.id, provider_id=person.id, tag_id=person_tag.id))
    db.commit()
    return cases


@pytest.fixture()
def spec_worlds(db_session, worlds):
    for w in worlds.values():
        w["cases"] = add_specialty_cases(db_session, w)
    return worlds


@pytest.mark.parametrize("which", ["held", "wide"])
@pytest.mark.parametrize("np,su,ic", TOGGLES)
def test_every_specialty_count_equals_its_one_specialty_search(db_session, spec_worlds, which, np, su, ic):
    w = spec_worlds[which]
    org_id = w["org"].id
    mods = {"new_patients": np, "show_unknown": su, "include_closed": ic}
    got = fc.filter_counts(db_session, org_id, **mods)["specialties"]
    # Every option the specialty picker lists, none more.
    assert [r["value"] for r in got] == [r["value"] for r in _specialty_option_counts(db_session, org_id)]
    # Primary Care is no option: its one office is hidden (reserved), and a
    # label alone on a shown office makes no option.
    assert {r["value"] for r in got} >= {"Cardiology", "Dermatology", "Orthopedics"}
    assert "Primary Care" not in {r["value"] for r in got}
    for row in got:
        assert row["count"] == len(_reference(db_session, org_id, **mods, specialty=row["value"])), row


def test_the_specialty_numbers_themselves(db_session, spec_worlds):
    """By hand, default toggles, so a parity bug shared by both sides cannot
    hide. Open offices only: the closed Skin clinic and the closed Cardiology
    ones never count."""
    got = {r["value"]: r["count"] for r in fc.filter_counts(db_session, spec_worlds["held"]["org"].id)["specialties"]}
    assert got == {
        # Four Cardiology offices of the base world + the token office's "Cardiology" token.
        "Cardiology": 5,
        # Skin Clinic, the blank-text office (its practice's specialty), the token office's own text.
        "Dermatology": 3,
        "Orthopedics": 1,  # the person label on the skin clinic; the catalog row alone adds nothing
        # No Primary Care: the base world's Primary Care office is hidden
        # (reserved), and Harbor Heart's label alone is no option.
    }
    with_closed = {r["value"]: r["count"]
                   for r in fc.filter_counts(db_session, spec_worlds["held"]["org"].id, include_closed=True)["specialties"]}
    assert with_closed["Dermatology"] == 4 and with_closed["Cardiology"] == 7  # + closed Skin; + two closed Cardiology


def test_the_specialty_counts_agree_with_the_live_office_list(client, db_session, spec_worlds):
    """The same numbers from `GET /offices?specialty=` (the search the click
    runs)."""
    h = auth_headers("fc-held-lite@example.org")
    for mods in ({}, {"new_patients": "true", "show_unknown": "true"},
                 {"new_patients": "true", "show_unknown": "false", "include_closed": "true"}):
        body = client.get(PATH, params=mods, headers=h).json()
        for row in body["specialties"]:
            resp = client.get("/offices", params={**mods, "specialty": row["value"], "limit": 500}, headers=h)
            assert resp.status_code == 200, resp.text
            assert row["count"] == len({o["id"] for o in resp.json()}), (mods, row)


def test_a_second_organizations_specialties_never_appear(client, db_session, spec_worlds):
    held, wide = spec_worlds["held"], spec_worlds["wide"]
    db_session.add(Specialty(org_id=wide["org"].id, name="Osprey Only Specialty"))
    db_session.commit()
    a = client.get(PATH, headers=auth_headers("fc-held-lite@example.org"))
    assert "osprey" not in a.text.lower()
    assert a.json() == fc.filter_counts(db_session, held["org"].id)


# ─── No N+1 ──────────────────────────────────────────────────────────────────


def _count_statements(db_session):
    counter = {"n": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        counter["n"] += 1

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _before)
    return counter, lambda: event.remove(engine, "before_cursor_execute", _before)


def _statements(db_session, org_id, **mods) -> int:
    counter, stop = _count_statements(db_session)

    try:
        fc.filter_counts(db_session, org_id, **mods)
    finally:
        stop()
    return counter["n"]


def _steady_statements(db_session, org_id, **mods) -> int:
    """The statements of a call made after one warm-up: the first call after
    a commit also reloads the organization row the specialty-links check reads,
    which is the session's, not the answer's."""
    db_session.expire_all()
    fc.filter_counts(db_session, org_id, **mods)
    return _statements(db_session, org_id, **mods)


@pytest.mark.parametrize("np,su,ic", TOGGLES)
def test_a_fixed_number_of_statements_however_big_the_catalog(db_session, worlds, np, su, ic):
    """Three for the plans, places and chips and a fixed handful for the
    specialties (one read per source of names, never one per option)."""
    w = worlds["held"]
    org_id = w["org"].id
    mods = {"new_patients": np, "show_unknown": su, "include_closed": ic}
    base = _steady_statements(db_session, org_id, **mods)
    assert 3 < base <= SPECIALTY_READS + 3
    # Towns run to hundreds: 200 more towns in 40 more counties, 60 more plans,
    # 80 more specialties (catalog rows and office text alike).
    db_session.add_all([LocationMapping(org_id=org_id, town=f"Fixture Town {i}", region=f"Fixture County {i % 40}")
                        for i in range(200)])
    db_session.add_all([InsurancePlan(org_id=org_id, name=f"Fixture Plan {i}") for i in range(60)])
    db_session.add_all([Specialty(org_id=org_id, name=f"Fixture Specialty {i}") for i in range(80)])
    db_session.add_all([Office(org_id=org_id, provider_name=f"Fixture Many {i}", specialty=f"Fixture Office Specialty {i}",
                               touched_fields={}) for i in range(20)])
    db_session.commit()
    assert _steady_statements(db_session, org_id, **mods) == base
    got = fc.filter_counts(db_session, org_id, **mods)
    assert len(got["towns"]) == 203 and len(got["counties"]) == 42 and len(got["insurances"]) == 63
    # Cardiology, the 80 catalog rows and the 20 office texts (the base
    # world's Primary Care office is hidden as reserved).
    assert len(got["specialties"]) == 1 + 80 + 20


# The specialty reads: every office, the practice's specialty, the office and
# person labels, the subspecialty text, the office links, the catalog, the
# specialty-links check and the practice links, plus the in-scope ids.
SPECIALTY_READS = 12


# ─── Who reads it, and what they get ─────────────────────────────────────────


def _assert_counts_only(body: dict) -> None:
    assert set(body) == KEYS
    for key in ("insurances", "towns", "counties", "places", "specialties"):
        for row in body[key]:
            assert set(row) == {"value", "count"} and isinstance(row["count"], int), row
    for key in ("new_patients", "spanish", "include_closed"):
        assert isinstance(body[key], int)


@pytest.mark.parametrize("email", ["lite@example.org", "staff@example.org", "steward@example.org",
                                   "owner@example.org"])
def test_lite_and_up_read_it(client, worlds, email):
    resp = client.get(PATH, headers=auth_headers(email))
    assert resp.status_code == 200, resp.text
    _assert_counts_only(resp.json())


def test_signed_out_is_refused(client, worlds):
    assert client.get(PATH).status_code in (401, 403)


def test_an_invited_guest_reads_counts_only(client, db_session, worlds):
    w = worlds["held"]
    _guest(db_session, w["org"], "fc-card")
    guest = client.get(PATH, headers=auth_headers("fc-card@example.org"))
    lite = client.get(PATH, headers=auth_headers("fc-held-lite@example.org"))
    assert guest.status_code == 200, guest.text
    _assert_counts_only(guest.json())
    assert guest.json() == lite.json()
    for o in w["offices"].values():  # no office row of any kind
        assert o.provider_name.lower() not in guest.text.lower()
    assert "source" not in guest.text.lower() and "http" not in guest.text.lower()


def test_an_invited_guest_in_a_second_organization_reads_its_own_counts(client, db_session, worlds):
    w = worlds["wide"]
    _guest(db_session, w["org"], "fc-demo-card")
    resp = client.get(PATH, params={"new_patients": "true"}, headers=auth_headers("fc-demo-card@example.org"))
    assert resp.status_code == 200, resp.text
    _assert_counts_only(resp.json())
    assert resp.json() == fc.filter_counts(db_session, w["org"].id, new_patients=True)


def test_an_invited_guest_cannot_widen_the_answer(client, db_session, worlds):
    """Criteria are not read: the answer is the empty directory's, whatever
    the query string carries."""
    w = worlds["held"]
    _guest(db_session, w["org"], "fc-card-2")
    h = auth_headers("fc-card-2@example.org")
    plain = client.get(PATH, headers=h).json()
    noisy = client.get(PATH, params={"spanish": "true", "name": "Kestrel", "limit": 500,
                                     "insurances": "Kestrel Zeta Health"}, headers=h).json()
    assert noisy == plain


def test_a_second_organizations_offices_never_appear(client, db_session, worlds):
    held, wide = worlds["held"], worlds["wide"]
    a = client.get(PATH, headers=auth_headers("fc-held-lite@example.org"))
    b = client.get(PATH, headers=auth_headers("fc-wide-lite@example.org"))
    assert a.status_code == b.status_code == 200
    assert "osprey" not in a.text.lower() and "kestrel" not in b.text.lower()
    assert a.json() == fc.filter_counts(db_session, held["org"].id)
    assert b.json() == fc.filter_counts(db_session, wide["org"].id)
    # The seeded clinic's own answer names neither fixture organization.
    seeded = client.get(PATH, headers=auth_headers("lite@example.org"))
    assert "osprey" not in seeded.text.lower() and "kestrel" not in seeded.text.lower()
    # Another clinic's same-named plan, and its own mapping of the held
    # clinic's town name to one of the held clinic's counties, each with an
    # office of its own, count nothing here. The held clinic maps the town to
    # its West County, so a mapping join that read the other clinic's rows
    # would add the held clinic's two linked Ridge offices (the town rule and
    # the location-text rule) to its East County.
    wo = wide["org"].id
    ridge, east, west = held["towns"]["Ridge"], held["counties"]["east"], held["counties"]["west"]
    facility = db_session.query(Facility).filter(Facility.org_id == wo).one()
    shadow_town = Town(org_id=wo, name=ridge)
    shadow_plan = InsurancePlan(org_id=wo, name="Kestrel Zeta Health")
    db_session.add_all([shadow_town, shadow_plan, LocationMapping(org_id=wo, town=ridge, region=east)])
    db_session.flush()
    shadow = [
        Office(org_id=wo, provider_name="Osprey Shadow Linked", specialty="Cardiology", location="", region="",
               facility_id=facility.id, group_id=facility.group_id, town_id=shadow_town.id, touched_fields={}),
        Office(org_id=wo, provider_name="Osprey Shadow Text", specialty="Cardiology", location=ridge, region="",
               facility_id=facility.id, group_id=facility.group_id, touched_fields=dict(TOUCHED)),
    ]
    db_session.add_all(shadow)
    db_session.flush()
    db_session.add_all([OfficeInsuranceStatus(office_id=o.id, plan_id=shadow_plan.id, status=Status.accepted)
                        for o in shadow])
    db_session.commit()
    # The planted rows are live in their own clinic: its mapping files both
    # shadow offices under the held clinic's county name there.
    wide_now = {c["value"]: c["count"] for c in fc.filter_counts(db_session, wo)["counties"]}
    assert wide_now[east] == 2
    # The held clinic's answer has not moved, and its two counties still
    # equal the one-criterion search.
    after = client.get(PATH, headers=auth_headers("fc-held-lite@example.org")).json()
    assert after == a.json()
    held_counties = {c["value"]: c["count"] for c in after["counties"]}
    for county in (east, west):
        assert held_counties[county] == len(_reference(db_session, held["org"].id, locations=[county]))
    assert (held_counties[east], held_counties[west]) == (2, 2)  # as test_the_numbers_themselves


# ─── The typed location ids ───────────────────────────────────


@pytest.mark.parametrize("np,su,ic", TOGGLES)
def test_every_typed_place_count_equals_its_one_criterion_search(db_session, seeded, np, su, ic):
    """`places` comes from geo_filter.option_counts, the filter's own (office, id) pairs: each id's count is the
    search for it alone under the same toggles, and an option it leaves out finds nothing."""
    from app import geo_filter

    from .test_geo_filter import build_geo_org, load_reference_rows
    load_reference_rows(db_session)
    org = _org(db_session, "Fixture Geo Clinic", "fixture-geo-clinic")
    build_geo_org(db_session, org)
    db_session.commit()
    mods = {"new_patients": np, "show_unknown": su, "include_closed": ic}
    got = {r["value"]: r["count"] for r in fc.filter_counts(db_session, org.id, **mods)["places"]}
    assert got or (np and not su)  # the geo world records no new-patients answer
    for value, n in got.items():
        assert n == len(_reference(db_session, org.id, **mods, locations=[value])), value
    for opt in geo_filter.place_options(db_session, org.id):
        if opt["id"] not in got:
            assert not _reference(db_session, org.id, **mods, locations=[opt["id"]]), opt["id"]


def test_with_the_shipped_list_the_office_in_a_former_hidden_category_counts(db_session, worlds, monkeypatch):
    """The shipped list hides nothing: the Primary Care office is an option and a count like any other."""
    from app import vocabulary
    monkeypatch.delenv("RESERVED_CATEGORIES_FILE", raising=False)
    vocabulary.reset_cache_for_tests()
    got = fc.filter_counts(db_session, worlds["held"]["org"].id)
    assert {r["value"]: r["count"] for r in got["specialties"]} == {"Cardiology": 4, "Primary Care": 1}
    assert got["new_patients"] == 4  # the Primary Care office takes new patients
    assert {r["value"]: r["count"] for r in got["insurances"]} == {
        "Kestrel Zeta Health": 4, "Kestrel Alpha Care": 4, "Kestrel Unused Plan": 5}
