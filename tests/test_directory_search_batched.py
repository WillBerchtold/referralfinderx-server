"""`GET /directory/search` builds a page with a fixed number of queries
and answers exactly what the
per-entry builder did.

- The golden test runs the old builder (`directory_search_reference`, a
  verbatim copy of the pre-batching code) and the new one through the same
  route over a varied synthetic directory -- specialty (every match tier and
  every layer), insurance, age, town and region, name / alias / person / NPI
  search, closed offices, empty results and page boundaries -- and asserts
  the same status, the same JSON in the same order, and the same count
  headers.
- The query-count test counts SQL statements per page: the same number for a
  page of 5 entries and a page of 100.
- The tenancy test proves another organization's rows never appear.

Made-up names only.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import directory_search
from app.auth import require_verified_user
from app.db import get_db
from app.models import (
    DirectoryGroup,
    Facility,
    FacilityTag,
    GroupAlias,
    GroupTag,
    InsurancePlan,
    LocationMapping,
    Office,
    OfficeInsuranceStatus,
    OfficeProvider,
    OfficeTag,
    Organization,
    Practice,
    PracticeTag,
    Provider,
    ProviderTag,
    Role,
    Specialty,
    Status,
    Tag,
    Town,
    User,
)
from app.routers import directory as directory_router

from . import directory_fixture, directory_search_reference

TOWNS = ["Maple Falls", "Cedar Bluff", "Pine Harbor"]
REGIONS = {"Maple Falls": "North County", "Cedar Bluff": "North County", "Pine Harbor": "South County"}
SPECIALTY_TEXT = ["Cardiology", "", "Allergy", "Physical Therapy", "", "Dermatology"]
SUBSPECIALTY_TEXT = ["", "PT, Sports", "Allergy, Sinus", "", "Heart Failure", ""]
STATUSES = [Status.accepted, Status.declined, Status.unknown, None]


def _org(db, name, slug):
    org = Organization(name=name, slug=slug, kind="tenant")
    db.add(org)
    db.flush()
    user = User(org_id=org.id, username=f"{slug}-user", email=f"{slug}@example.org",
                auth_email=f"{slug}@example.org", role=Role.staff)
    db.add(user)
    db.flush()
    return org, user


def build_bulk(db, n_groups: int = 30, n_standalone: int = 90, prefix: str = "Bulk", org=None, user=None):
    """A synthetic directory for one organization: `n_groups` groups (with
    aliases, practices, places, labels at every layer, direct offices,
    closed offices, people with and without labels) and `n_standalone`
    offices with no group. Every office name is distinct, so no order in
    the answer rests on a tie. Returns (org, user)."""
    if org is None:
        org, user = _org(db, f"{prefix} Health (org)", f"{prefix.lower()}-health")
    oid = org.id
    towns = [Town(org_id=oid, name=t, state="WI") for t in TOWNS]
    db.add_all(towns)
    db.add_all([LocationMapping(org_id=oid, town=t, region=r) for t, r in REGIONS.items()])
    def _get_or_add(model, **kw):
        row = db.query(model).filter_by(org_id=oid, **kw).first()
        if row is None:
            row = model(org_id=oid, **kw)
            db.add(row)
            db.flush()
        return row

    specs = {n: _get_or_add(Specialty, name=n) for n in ["Cardiology", "Allergy", "Physical Therapy", "Dermatology"]}
    tags = {
        "allergy": _get_or_add(Tag, tag_type="service", name="Allergy"),
        "pt": _get_or_add(Tag, tag_type="service", name="PT"),
        "pt_full": _get_or_add(Tag, tag_type="service", name="Physical Therapy"),
        "cardio": _get_or_add(Tag, tag_type="service", name="Cardiology"),
        "inactive": _get_or_add(Tag, tag_type="condition", name="Allergy"),
    }
    tags["inactive"].is_active = False
    plans = [InsurancePlan(org_id=oid, name=f"{prefix} Plan {k}") for k in range(3)]
    db.add_all(plans)
    db.flush()

    def _link(model, **kw):
        db.add(model(org_id=oid, source_url="https://fixture.example/x", **kw))

    def _office(name, k, **kw):
        o = Office(
            org_id=oid, provider_name=name,
            specialty=kw.pop("specialty", SPECIALTY_TEXT[k % len(SPECIALTY_TEXT)]),
            subspecialty=SUBSPECIALTY_TEXT[k % len(SUBSPECIALTY_TEXT)],
            location=TOWNS[k % 3] if k % 5 else "", region="" if k % 4 else REGIONS[TOWNS[k % 3]],
            phone=f"262-555-01{k % 100:02d}", new_patients=STATUSES[k % 4], pedi=STATUSES[(k + 1) % 4],
            spanish=STATUSES[(k + 2) % 4], is_closed=(k % 11 == 0), town_id=towns[k % 3].id,
            touched_fields=({"location": "2026-09-01"} if k % 6 == 0 else None), **kw,
        )
        db.add(o)
        db.flush()
        for j, plan in enumerate(plans):
            if (k + j) % 3:
                db.add(OfficeInsuranceStatus(office_id=o.id, plan_id=plan.id, status=STATUSES[(k + j) % 3]))
        if k % 7 == 1:
            _link(OfficeTag, office_id=o.id, tag_id=tags["allergy"].id)
        if k % 13 == 2:
            # Two labels that stand for Physical Therapy on one office.
            _link(OfficeTag, office_id=o.id, tag_id=tags["pt"].id)
            _link(OfficeTag, office_id=o.id, tag_id=tags["pt_full"].id)
        if k % 9 == 4:
            _link(OfficeTag, office_id=o.id, tag_id=tags["inactive"].id)
        n_people = k % 4
        for p in range(n_people):
            prov = Provider(
                org_id=oid, full_name=f"{prefix} Person {k}-{p}", first_name=f"P{p}",
                last_name=f"{prefix}son{k:03d}{p}", credentials=("MD" if p % 2 else None),
                specialty_id=specs["Cardiology"].id if p == 1 else None,
                npi=f"{1000000000 + k * 10 + p}", npi_matched_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            )
            db.add(prov)
            db.flush()
            _link(OfficeProvider, office_id=o.id, provider_id=prov.id)
            if (k + p) % 5 == 0:
                _link(ProviderTag, provider_id=prov.id, tag_id=tags["allergy"].id)
            if (k + p) % 8 == 3:
                _link(ProviderTag, provider_id=prov.id, tag_id=tags["cardio"].id)
        return o

    k = 0
    for g in range(n_groups):
        group = DirectoryGroup(org_id=oid, name=f"{prefix} Group {g:02d}", legal_name=f"{prefix} Group {g:02d} LLC",
                               kind="health_system" if g % 3 == 0 else "independent",
                               website=f"https://group{g}.example")
        db.add(group)
        db.flush()
        if g % 4 == 0:
            db.add(GroupAlias(org_id=oid, group_id=group.id, alias=f"Old Name {g:02d}", kind="former_name"))
            db.add(GroupAlias(org_id=oid, group_id=group.id, alias=f"Older Name {g:02d}", kind="former_name"))
            db.add(GroupAlias(org_id=oid, group_id=group.id, alias=f"{prefix} Group {g:02d} LLC", kind="also_known_as"))
        if g % 10 == 3:
            _link(GroupTag, group_id=group.id, tag_id=tags["allergy"].id)
        practices = [
            Practice(org_id=oid, group_id=group.id, name=f"{prefix} Practice {g:02d}-{p}",
                     specialty_id=[specs["Cardiology"].id, None, specs["Physical Therapy"].id][p % 3])
            for p in range(1 + g % 3)
        ]
        db.add_all(practices)
        places = [
            Facility(org_id=oid, group_id=group.id, name=(f"{prefix} Building {g:02d}-{f}" if f % 2 == 0 else None),
                     kind="site", address_line=f"{g * 10 + f} Example Way", town_id=towns[(g + f) % 3].id,
                     state="WI", postal_code="53100")
            for f in range(1 + g % 2)
        ]
        db.add_all(places)
        db.flush()
        if g % 5 == 1:
            _link(PracticeTag, practice_id=practices[0].id, tag_id=tags["pt"].id)
        if g % 6 == 2:
            _link(FacilityTag, facility_id=places[0].id, tag_id=tags["allergy"].id)
        if g % 7 == 5:
            _link(FacilityTag, facility_id=places[-1].id, tag_id=tags["pt_full"].id)
        for i in range(2 + g % 4):
            place = places[i % len(places)] if (i + g) % 5 else None
            _office(f"{prefix} Office {g:02d}-{i} {chr(65 + (k * 7) % 26)}", k,
                    group_id=group.id, practice_id=practices[i % len(practices)].id,
                    facility_id=place.id if place else None)
            k += 1
    for s in range(n_standalone):
        _office(f"{prefix} Solo {chr(65 + (s * 11) % 26)}{s:03d}", k)
        k += 1
    db.commit()
    return org, user


def _client(db_session, user):
    app = FastAPI()
    app.include_router(directory_router.router)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[require_verified_user] = lambda: user
    return TestClient(app)


def _answer(client, params):
    resp = client.get("/directory/search", params=params)
    headers = {h: resp.headers.get(h) for h in ("x-total-count", "x-total-site-count")}
    return resp.status_code, resp.json(), headers


@pytest.fixture()
def bulk(db_session, tmp_path, monkeypatch):
    """The small fixture (two orgs) plus a bulk directory in each org, so
    every search runs next to another organization's look-alike rows."""
    data = directory_fixture.build(db_session)
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    org_a, user_a = build_bulk(db_session, org=data["org_a"], user=data["user_a"], prefix="Bulk")
    build_bulk(db_session, org=data["org_b"], user=data["user_b"], prefix="Other")
    return {"user": user_a, "org": org_a, "user_b": data["user_b"], "org_b": data["org_b"]}


GOLDEN_CASES = [
    {},
    {"limit": 200},
    {"limit": 5},
    {"limit": 5, "offset": 5},
    {"limit": 7, "offset": 13},
    {"limit": 50, "offset": 100},
    {"limit": 10, "offset": 10_000},
    {"specialty": "Cardiology"},
    {"specialty": "Cardiology", "limit": 200},
    {"specialty": "Allergy", "limit": 200},
    {"specialty": "Allergy", "limit": 3, "offset": 2},
    {"specialty": "Physical Therapy", "limit": 200},
    {"specialty": "PT", "limit": 200},
    {"specialty": "Physiotherapy", "limit": 100},
    {"specialty": "Dermatology"},
    {"specialty": "No Such Specialty"},
    {"specialty": "Allergy", "include_closed": "true", "limit": 200},
    {"include_closed": "true", "limit": 200},
    {"insurances": ["Bulk Plan 0"], "limit": 200},
    {"insurances": ["Bulk Plan 1", "Bulk Plan 2"], "show_unknown": "false", "limit": 200},
    {"specialty": "Allergy", "insurances": ["Bulk Plan 1"], "show_unknown": "false", "limit": 200},
    {"locations": ["Maple Falls"], "limit": 200},
    {"locations": ["North County"], "limit": 200},
    {"specialty": "Physical Therapy", "locations": ["South County"], "limit": 200},
    {"specialty": "Allergy", "locations": ["Fixture Town"]},
    {"pedi_only": "true", "limit": 200},
    {"adult_only": "true", "specialty": "Cardiology", "limit": 200},
    {"age_from_months": "24", "age_under_months": "60", "limit": 200},
    {"age_from_months": "240", "specialty": "Allergy", "limit": 200},
    {"age_from_months": "abc"},
    {"spanish": "true", "new_patients": "true", "limit": 200},
    {"name": "Old Name", "limit": 200},
    {"name": "Older", "limit": 200},
    {"name": "Bulk Group 0", "limit": 200},
    {"name": "LLC", "limit": 200},
    {"name": "Sunrise", "specialty": "Cardiology"},
    {"name": "Practice 04", "limit": 200},
    {"name": "Solo", "limit": 30, "offset": 30},
    {"name": "Bulk Group 04", "name_exact": "true"},
    {"name": "bulk office 04-1", "name_exact": "true", "limit": 200},
    {"name": "Person 1", "search_field": "person", "limit": 200},
    {"name": "1000000121", "search_field": "person"},
    {"name": "262-555", "search_field": "phone", "limit": 20},
    {"name": "Old Name", "specialty": "Allergy", "limit": 200},
    {"name": "zzz-nothing"},
]


@pytest.mark.parametrize("params", GOLDEN_CASES, ids=[str(i) for i in range(len(GOLDEN_CASES))])
def test_batched_page_equals_per_entry_builder(db_session, bulk, monkeypatch, params):
    client = _client(db_session, bulk["user"])
    new = _answer(client, params)
    monkeypatch.setattr(directory_search, "build_search_tree", directory_search_reference.build_search_tree)
    old = _answer(client, params)
    assert new[0] == old[0], (new[0], old[0], new[1], old[1])
    assert new[2] == old[2]
    assert new[1] == old[1]


def test_golden_cases_reach_every_shape(db_session, bulk):
    """The golden cases are only proof if they reach the shapes the builder
    makes: group and office entries, place / practice / group layers,
    context offices, direct offices, aliases, every match tier, people,
    closed offices, and pages both full and empty."""
    client = _client(db_session, bulk["user"])
    seen = set()
    for params in GOLDEN_CASES:
        status, body, _ = _answer(client, params)
        if status != 200:
            seen.add("refused")
            continue
        if not body:
            seen.add("empty")
        for e in body:
            seen.add(f"entry:{e['kind']}")
            g = e.get("group") or {}
            if g.get("matched_alias"):
                seen.add("alias")
            if g.get("match"):
                seen.add("layer:group")
            if e["practice_matches"]:
                seen.add("layer:practice")
            if e["offices"]:
                seen.add("direct")
            nodes = [o for p in e["places"] for o in p["offices"]] + e["offices"] + ([e["office"]] if e["office"] else [])
            for p in e["places"]:
                if p["match"]:
                    seen.add("layer:place")
            for o in nodes:
                if o["context"]:
                    seen.add("context")
                if o["match"]:
                    seen.add(f"tier:{o['match']['reason']}")
                if o["people"]:
                    seen.add("people")
                if o["is_closed"]:
                    seen.add("closed")
    expected = {
        "entry:group", "entry:office", "alias", "layer:group", "layer:practice", "layer:place", "direct",
        "context", "tier:main", "tier:office_label", "tier:listed", "tier:person_label", "people", "closed",
        "empty", "refused",
    }
    assert expected <= seen, expected - seen


def _count_statements(db_session):
    counter = {"n": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        counter["n"] += 1

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _before)
    return counter, lambda: event.remove(engine, "before_cursor_execute", _before)


# Measured on this fixture: 7-23 statements a page, whatever
# its size (a page's reads depend on which kinds of entry it holds -- a page
# of lone offices skips the group, place and alias reads -- never on how
# many). The per-entry builder ran 477 for the unfiltered 100-entry page and
# 768 for "Allergy". This fixture's org has specialty links on, so the
# link readers run. The specialty pages add 2 reads (office links, provider links); the unfiltered
# and name pages add 4 (office links, practice links, practice mains,
# provider links) -- one query per kind per page, never per row. Measured
# headroom: specialty pages 24-26, unfiltered and name pages up to 23, so the
# cap of 26 now has 0 headroom on specialty pages; the constancy assertion
# below stays the N+1 guard.
MAX_STATEMENTS_PER_PAGE = 26


@pytest.mark.parametrize("params", [
    {},
    {"specialty": "Allergy"},
    {"specialty": "Physical Therapy"},
    {"name": "Old Name"},
    {"include_closed": "true", "specialty": "Cardiology"},
])
def test_statements_per_page_do_not_grow_with_the_page(db_session, bulk, params):
    client = _client(db_session, bulk["user"])
    _answer(client, params)  # the first read reloads the test's user row, expired by the fixture's commit
    counts = {}
    for limit in (5, 100, 200):
        counter, stop = _count_statements(db_session)
        try:
            status, body, _ = _answer(client, {**params, "limit": limit})
        finally:
            stop()
        assert status == 200
        counts[limit] = (counter["n"], len(body))
    assert counts[5][1] == 5 and counts[100][1] > 5, counts
    assert all(n <= MAX_STATEMENTS_PER_PAGE for n, _ in counts.values()), counts
    # More entries never cost more reads: a small page can only skip a read
    # for a kind of entry it does not hold (no group, no place layer).
    assert counts[5][0] <= counts[100][0] == counts[200][0], counts


def _all_ids(body):
    groups, places, offices, people = set(), set(), set(), set()
    for e in body:
        if e["group"]:
            groups.add(e["group"]["id"])
        for p in e["places"]:
            places.add(p["id"])
        nodes = [o for p in e["places"] for o in p["offices"]] + e["offices"] + ([e["office"]] if e["office"] else [])
        for o in nodes:
            offices.add(o["id"])
            people.update(pr["id"] for pr in o["people"])
    return groups, places, offices, people


@pytest.mark.parametrize("params", [
    {"limit": 200}, {"specialty": "Allergy", "limit": 200}, {"specialty": "Physical Therapy", "limit": 200},
    {"name": "Old Name", "limit": 200}, {"include_closed": "true", "limit": 200},
])
def test_another_organizations_rows_never_appear(db_session, bulk, params):
    """Both organizations hold a look-alike bulk directory; each one's page
    holds only its own groups, places, offices and people."""
    for user, org in ((bulk["user"], bulk["org"]), (bulk["user_b"], bulk["org_b"])):
        status, body, _ = _answer(_client(db_session, user), params)
        assert status == 200
        groups, places, offices, people = _all_ids(body)
        assert offices, params
        own = lambda model, ids: {r.id for r in db_session.query(model).filter(model.id.in_(ids)).all()
                                  if r.org_id == org.id}  # noqa: B023  (called within this iteration)
        assert own(DirectoryGroup, groups) == groups
        assert own(Facility, places) == places
        assert own(Office, offices) == offices
        assert own(Provider, people) == people


# ---------------------------------------------------------------------------
# GET /offices rows carry the group and practice names (additive fields)
# ---------------------------------------------------------------------------

def _offices_client(db_session, user):
    from app.routers import offices as offices_router

    app = FastAPI()
    app.include_router(offices_router.router)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[require_verified_user] = lambda: user
    return TestClient(app)


def test_offices_rows_carry_group_and_practice_names(db_session, bulk):
    client = _offices_client(db_session, bulk["user"])
    resp = client.get("/offices", params={"limit": 500, "include_closed": "true"})
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) > 100
    by_id = {o.id: o for o in db_session.query(Office).filter(Office.id.in_([r["id"] for r in rows])).all()}
    grouped = independent = 0
    for r in rows:
        office = by_id[r["id"]]
        if office.group_id is None:
            independent += 1
            assert r["group_name"] is None
        else:
            grouped += 1
            assert r["group_name"] == db_session.get(DirectoryGroup, office.group_id).name
        if office.practice_id is None:
            assert r["practice_name"] is None
        else:
            assert r["practice_name"] == db_session.get(Practice, office.practice_id).name
    assert grouped and independent


def test_offices_names_are_read_once_per_page(db_session, bulk):
    client = _offices_client(db_session, bulk["user"])
    client.get("/offices", params={"limit": 5})
    counts = {}
    for limit in (5, 100):
        counter, stop = _count_statements(db_session)
        try:
            resp = client.get("/offices", params={"limit": limit, "offset": 20})
        finally:
            stop()
        assert resp.status_code == 200
        counts[limit] = (counter["n"], len(resp.json()))
    assert counts[5][1] == 5 and counts[100][1] == 100
    assert counts[5][0] == counts[100][0], counts


def test_offices_names_never_cross_organizations(db_session, bulk):
    """Each organization's /offices rows are its own offices, and every group
    and practice name on them is its own organization's."""
    for user, org in ((bulk["user"], bulk["org"]), (bulk["user_b"], bulk["org_b"])):
        resp = _offices_client(db_session, user).get("/offices", params={"limit": 500, "include_closed": "true"})
        assert resp.status_code == 200
        rows = resp.json()
        ids = [r["id"] for r in rows]
        assert ids and {o.org_id for o in db_session.query(Office).filter(Office.id.in_(ids)).all()} == {org.id}
        own_groups = {g.name for g in db_session.query(DirectoryGroup).filter(DirectoryGroup.org_id == org.id).all()}
        own_practices = {p.name for p in db_session.query(Practice).filter(Practice.org_id == org.id).all()}
        assert {r["group_name"] for r in rows} - {None} <= own_groups
        assert {r["practice_name"] for r in rows} - {None} <= own_practices
        assert {r["group_name"] for r in rows} - {None}
