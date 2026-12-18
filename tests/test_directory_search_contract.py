"""Directory search contract: one match set for every search route, pure-rename
judging, placeless group offices, dropped empty layers and matched aliases. Every name is
synthetic -- never a real health center.

Mounts the offices and directory routers on a private FastAPI() app, the
same pattern as tests/test_directory_search.py, so `require_verified_user`
can be overridden with a fixture user.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import age_filter, directory_search
from app.auth import require_verified_user
from app.db import get_db
from app.models import (
    AgeRange,
    DirectoryGroup,
    GroupAlias,
    GroupTag,
    Office,
    Role,
    Snapshot,
    Specialty,
    Status,
    Tag,
    User,
)
from app.routers import directory as directory_router
from app.routers import offices as offices_router
from app.routers.specialties import RenameValue, rename_specialty

from . import directory_fixture

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def _client(db_session, user):
    app = FastAPI()
    app.include_router(offices_router.router)
    app.include_router(directory_router.router)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[require_verified_user] = lambda: user
    return TestClient(app)


def _age(db, office, m, u):
    db.add(AgeRange(org_id=office.org_id, office_id=office.id, min_age_months=m, under_age_months=u))
    db.flush()


@pytest.fixture()
def data(db_session, tmp_path, monkeypatch):
    d = directory_fixture.build(db_session)
    directory_fixture.use_aliases_file(tmp_path, monkeypatch)
    db = db_session
    org_a, group_a = d["org_a"], d["group_a"]

    # An office with a group and no place.
    placeless = Office(
        org_id=org_a.id, provider_name="Fixture Placeless Cardiology Desk", specialty="Cardiology",
        location="Fixture Town", group_id=group_a.id, pedi=Status.accepted,
    )
    db.add(placeless)
    db.flush()

    # Ages, so an age query splits the Cardiology set.
    offs = d["offices_a"]
    _age(db, offs["stage1"], 0, 216)             # a child office
    _age(db, offs["hospital_office"], 216, None)  # an adult office
    _age(db, placeless, 0, 228)                  # a child office with no place

    # A group whose only label is its own, and whose only office is closed.
    layer_group = DirectoryGroup(org_id=org_a.id, name="Fixture Layer Group", kind="independent")
    db.add(layer_group)
    db.flush()
    db.add(GroupTag(org_id=org_a.id, group_id=layer_group.id, tag_id=d["tags_a"]["allergy_service"].id,
                    source_url="https://fixture.example/layer-group"))
    closed = Office(
        org_id=org_a.id, provider_name="Fixture Layer Closed Desk", specialty="Dermatology",
        location="Fixture Town", group_id=layer_group.id, is_closed=True,
    )
    db.add(closed)
    db.commit()
    d["placeless"] = placeless
    d["layer_group"] = layer_group
    d["layer_closed"] = closed
    return d


def _offices_ids(client, params) -> set:
    resp = client.get("/offices", params={**params, "limit": 1000})
    assert resp.status_code == 200, resp.text
    return {o["id"] for o in resp.json()}


def _groups_ids(client, params) -> set:
    resp = client.get("/offices/groups", params=params)
    assert resp.status_code == 200, resp.text
    return {s["id"] for g in resp.json() for s in g["sites"]}


def _tree_nodes(entries) -> list:
    """Every office node in a /directory/search page: under a place, a direct
    child of a group, or a standalone entry."""
    nodes = []
    for e in entries:
        for place in e["places"]:
            nodes += place["offices"]
        nodes += e.get("offices", [])
        if e["office"]:
            nodes.append(e["office"])
    return nodes


def _search(client, params):
    resp = client.get("/directory/search", params={**params, "limit": 200})
    assert resp.status_code == 200, resp.text
    return resp


def _search_ids(client, params) -> set:
    return {n["id"] for n in _tree_nodes(_search(client, params).json()) if not n["context"]}


# ---------------------------------------------------------------------------
# One match set for every search route
# ---------------------------------------------------------------------------

QUERIES = [
    pytest.param({"specialty": "Cardiology"}, id="specialty"),
    pytest.param({}, id="no-filter"),
    pytest.param({"name": "Fixture", "search_field": "provider_name"}, id="name"),
    pytest.param({"specialty": "Cardiology", "age_from_months": "0", "age_under_months": "216"}, id="age-child"),
    pytest.param({"specialty": "Cardiology", "age_from_months": "216"}, id="age-adult"),
    pytest.param({"specialty": "Cardiology", "age_from_months": "24", "age_under_months": "36",
                  "show_unknown": "false"}, id="age-2-no-unknown"),
    pytest.param({"pedi_only": "true", "show_unknown": "true"}, id="old-pedi-flag"),
    pytest.param({"adult_only": "true", "show_unknown": "false"}, id="old-adult-flag"),
]


@pytest.mark.parametrize("params", QUERIES)
def test_offices_groups_and_directory_search_return_one_office_set(db_session, data, params):
    client = _client(db_session, data["user_a"])
    listed = _offices_ids(client, params)
    grouped = _groups_ids(client, params)
    found = _search_ids(client, params)
    assert listed == grouped == found
    resp = _search(client, params)
    assert int(resp.headers["X-Total-Site-Count"]) == len(listed)


def test_an_age_query_changes_the_directory_set(db_session, data):
    """The age parameters are read at all: the child query drops the adult
    office from /directory/search, the same as from /offices."""
    client = _client(db_session, data["user_a"])
    everyone = _search_ids(client, {"specialty": "Cardiology"})
    adults = _search_ids(client, {"specialty": "Cardiology", "age_from_months": "216",
                                  "show_unknown": "false"})
    children = _search_ids(client, {"specialty": "Cardiology", "age_from_months": "0",
                                    "age_under_months": "216", "show_unknown": "false"})
    hospital = data["offices_a"]["hospital_office"].id
    stage1 = data["offices_a"]["stage1"].id
    assert {hospital, stage1} <= everyone
    assert hospital in adults and stage1 not in adults
    assert stage1 in children and hospital not in children


@pytest.mark.parametrize("path", ["/directory/search", "/directory/layer-matches"])
@pytest.mark.parametrize("params,text", [
    ({"age_from_months": "two"}, age_filter.NOT_WHOLE),
    ({"age_from_months": "1200"}, age_filter.NINETY_UP),
    ({"age_from_months": "36", "age_under_months": "24"}, age_filter.BAD_RANGE),
    ({"adult_only": "true", "pedi_only": "true"}, age_filter.BOTH_FLAGS),
])
def test_bad_age_input_is_refused_with_the_offices_texts(db_session, data, path, params, text):
    client = _client(db_session, data["user_a"])
    offices_resp = client.get("/offices", params=params)
    assert offices_resp.status_code == 400
    assert offices_resp.json()["detail"] == text
    for extra in ({}, {"specialty": "Allergy"}):
        resp = client.get(path, params={**params, **extra})
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == text


def test_directory_search_calls_the_offices_filter_functions_not_a_copy(db_session, data, monkeypatch):
    """The SAME function /offices uses: a spy on routers/offices.py's
    `_age_search` and `apply_office_filters` sees /directory/search and
    /directory/layer-matches call them."""
    calls = {"age": 0, "filters": 0}
    real_age, real_filters = offices_router._age_search, offices_router.apply_office_filters

    def spy_age(*a, **k):
        calls["age"] += 1
        return real_age(*a, **k)

    def spy_filters(*a, **k):
        calls["filters"] += 1
        return real_filters(*a, **k)

    monkeypatch.setattr(offices_router, "_age_search", spy_age)
    monkeypatch.setattr(offices_router, "apply_office_filters", spy_filters)
    client = _client(db_session, data["user_a"])
    _search(client, {"specialty": "Allergy", "age_from_months": "84", "age_under_months": "96"})
    assert calls["age"] >= 1 and calls["filters"] >= 1
    calls.update(age=0, filters=0)
    resp = client.get("/directory/layer-matches", params={"specialty": "Allergy", "age_from_months": "84"})
    assert resp.status_code == 200, resp.text
    assert calls["age"] >= 1 and calls["filters"] >= 1


def test_directory_search_passes_no_old_age_flag_to_the_filters():
    """No call in directory_search.py hands `adult_only`/`pedi_only` to
    `_apply_filters` itself (the older strict flags)."""
    tree = ast.parse((APP_DIR / "directory_search.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "_apply_filters":
            pytest.fail(f"directory_search.py:{node.lineno} calls _apply_filters directly")


# ---------------------------------------------------------------------------
# A pure rename is judged on everything that carries the name
# ---------------------------------------------------------------------------

@pytest.fixture()
def rename_org(db_session):
    from app.models import Organization
    org = Organization(name="Synthetic Rename Clinic", slug="synthetic-rename-clinic", kind="tenant")
    db_session.add(org)
    db_session.flush()
    steward = User(org_id=org.id, username="synthetic_rename_steward",
                   email="synthetic_rename_steward@example.org",
                   auth_email="synthetic_rename_steward@example.org", role=Role.steward)
    db_session.add(steward)
    db_session.commit()
    return org, steward


def test_rename_onto_an_office_text_is_not_pure_and_leaves_tags(db_session, rename_org):
    org, steward = rename_org
    db = db_session
    db.add(Specialty(org_id=org.id, name="Cardiology"))
    # A rename onto off-list office text is refused; the office text here is a standard name.
    db.add(Office(org_id=org.id, provider_name="Synthetic Heart Desk", specialty="Nephrology",
                  touched_fields={}))
    db.add(Office(org_id=org.id, provider_name="Synthetic Cardio Desk", specialty="Cardiology", touched_fields={}))
    tag = Tag(org_id=org.id, tag_type="service", name="Cardiology")
    db.add(tag)
    db.commit()
    out = rename_specialty(RenameValue(old_value="Cardiology", new_value="Nephrology"), db, steward)
    db.refresh(tag)
    assert tag.name == "Cardiology"
    assert out["kind"] == "rename_onto"
    assert out["carried"] is None


def test_rename_onto_an_office_text_in_another_case_is_not_pure(db_session, rename_org):
    """Compared lower-cased."""
    org, steward = rename_org
    db = db_session
    db.add(Specialty(org_id=org.id, name="Cardiology"))
    # A rename onto off-list office text is refused; the office text here is a standard name.
    db.add(Office(org_id=org.id, provider_name="Synthetic Heart Desk", specialty="nephrology",
                  touched_fields={}))
    tag = Tag(org_id=org.id, tag_type="service", name="Cardiology")
    db.add(tag)
    db.commit()
    out = rename_specialty(RenameValue(old_value="Cardiology", new_value="Nephrology"), db, steward)
    db.refresh(tag)
    assert tag.name == "Cardiology"
    assert out["kind"] == "rename_onto"


def test_rename_of_office_only_text_carries_its_tag(db_session, rename_org):
    org, steward = rename_org
    db = db_session
    office = Office(org_id=org.id, provider_name="Synthetic Cardio Desk", specialty="Cardiology", touched_fields={})
    db.add(office)
    tag = Tag(org_id=org.id, tag_type="service", name="Cardiology")
    db.add(tag)
    db.commit()
    # A rename's new name is a standard name.
    out = rename_specialty(RenameValue(old_value="Cardiology", new_value="Nephrology"), db, steward)
    db.refresh(tag)
    db.refresh(office)
    assert tag.name == "Nephrology"
    assert office.specialty == "Nephrology"
    assert out["kind"] == "rename"
    assert [t.name for t in out["carried"].tags] == ["Nephrology"]


def test_rename_of_a_catalog_row_to_a_free_name_stays_pure(db_session, rename_org):
    org, steward = rename_org
    db = db_session
    db.add(Specialty(org_id=org.id, name="Cardiology"))
    db.add(Office(org_id=org.id, provider_name="Synthetic Cardio Desk", specialty="Cardiology", touched_fields={}))
    tag = Tag(org_id=org.id, tag_type="service", name="Cardiology")
    db.add(tag)
    db.commit()
    # A rename's new name is a standard name.
    out = rename_specialty(RenameValue(old_value="Cardiology", new_value="Nephrology"), db, steward)
    db.refresh(tag)
    assert tag.name == "Nephrology"
    assert out["kind"] == "rename"


def test_a_case_only_rename_stays_pure(db_session, rename_org):
    """The offices being renamed are not "another" carrier of the new name."""
    org, steward = rename_org
    db = db_session
    db.add(Specialty(org_id=org.id, name="cardiology"))
    db.add(Office(org_id=org.id, provider_name="Synthetic Cardio Desk", specialty="cardiology", touched_fields={}))
    tag = Tag(org_id=org.id, tag_type="service", name="cardiology")
    db.add(tag)
    db.commit()
    out = rename_specialty(RenameValue(old_value="cardiology", new_value="Cardiology"), db, steward)
    db.refresh(tag)
    assert out["kind"] == "rename"
    assert tag.name == "Cardiology"


def test_a_name_nothing_carries_is_not_a_pure_rename(db_session, rename_org):
    org, steward = rename_org
    db = db_session
    tag = Tag(org_id=org.id, tag_type="service", name="Cardiology")
    db.add(tag)
    db.commit()
    # A name no catalog row and no office text
    # carries is refused with 404 before anything is written. Never a pure rename:
    # the tag keeps its name, and no history line is written.
    with pytest.raises(HTTPException) as refused:
        rename_specialty(RenameValue(old_value="Cardiology", new_value="Heart Medicine"), db, steward)
    assert refused.value.status_code == 404
    db.refresh(tag)
    assert tag.name == "Cardiology"
    assert db.query(Snapshot).filter(Snapshot.org_id == org.id).count() == 0


# ---------------------------------------------------------------------------
# An office with a group and no place is a node of its group
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("params", [
    {"specialty": "Cardiology"}, {}, {"name": "Placeless", "search_field": "provider_name"},
])
def test_placeless_group_office_is_a_direct_child_of_its_group(db_session, data, params):
    client = _client(db_session, data["user_a"])
    entries = _search(client, params).json()
    group_entry = next(e for e in entries if e["kind"] == "group" and e["group"]["id"] == data["group_a"].id)
    direct = [o for o in group_entry["offices"] if not o["context"]]
    assert data["placeless"].id in {o["id"] for o in direct}
    assert all(data["placeless"].id not in {o["id"] for o in p["offices"]} for p in group_entry["places"])


@pytest.mark.parametrize("params", QUERIES)
def test_every_office_counted_in_office_matches_is_a_node(db_session, data, params):
    client = _client(db_session, data["user_a"])
    for e in _search(client, params).json():
        if e["kind"] != "group":
            continue
        matched_nodes = [o for p in e["places"] for o in p["offices"] if not o["context"]]
        matched_nodes += [o for o in e["offices"] if not o["context"]]
        assert len({o["id"] for o in matched_nodes}) == e["office_matches"]


# ---------------------------------------------------------------------------
# A layer entry with no office passing the other filters is dropped
# ---------------------------------------------------------------------------

def test_group_layer_with_only_a_closed_office_is_dropped(db_session, data):
    client = _client(db_session, data["user_a"])
    entries = _search(client, {"specialty": "Allergy"}).json()
    assert data["layer_group"].id not in {e["group"]["id"] for e in entries if e["kind"] == "group"}
    for e in entries:
        if e["kind"] == "group" and e["office_matches"] == 0:
            layer_offices = e["group"]["context_total"] + sum(p["context_total"] for p in e["practice_matches"])
            layer_offices += sum(len(p["offices"]) for p in e["places"])
            assert layer_offices > 0, e


def test_group_layer_kept_when_its_office_passes(db_session, data):
    client = _client(db_session, data["user_a"])
    entries = _search(client, {"specialty": "Allergy", "include_closed": "true"}).json()
    entry = next(e for e in entries if e["kind"] == "group" and e["group"]["id"] == data["layer_group"].id)
    assert entry["office_matches"] == 0
    assert entry["group"]["match"]["reason"] == "group_label"
    assert entry["group"]["context_total"] == 1


def test_practice_layer_dropped_by_a_town_filter(db_session, data):
    """The rehab practice's PT label: kept with its two offices, dropped when
    a town filter leaves none of them."""
    client = _client(db_session, data["user_a"])
    entries = _search(client, {"specialty": "Physical Therapy"}).json()
    group_entry = next(e for e in entries if e["kind"] == "group" and e["group"]["id"] == data["group_a"].id)
    rehab = next(p for p in group_entry["practice_matches"] if p["id"] == data["practices_a"]["rehab"].id)
    assert rehab["context_total"] == 2

    entries = _search(client, {"specialty": "Physical Therapy", "locations": "Nowhere Town"}).json()
    assert entries == []
    resp = client.get("/directory/layer-matches",
                      params={"specialty": "Physical Therapy", "locations": "Nowhere Town"})
    assert resp.status_code == 200
    assert resp.json() == []
    assert resp.headers["X-Total-Count"] == "0"


def test_layer_matches_drops_a_layer_with_no_passing_office(db_session, data):
    client = _client(db_session, data["user_a"])
    rows = client.get("/directory/layer-matches", params={"specialty": "Allergy"}).json()
    assert data["layer_group"].id not in {r["id"] for r in rows if r["layer"] == "group"}
    rows = client.get("/directory/layer-matches", params={"specialty": "Allergy", "include_closed": "true"}).json()
    assert data["layer_group"].id in {r["id"] for r in rows if r["layer"] == "group"}


# ---------------------------------------------------------------------------
# A group matched through an alias returns that alias
# ---------------------------------------------------------------------------

def test_alias_match_returns_matched_alias(db_session, data):
    client = _client(db_session, data["user_a"])
    entries = _search(client, {"name": "Sunrise", "search_field": "provider_name"}).json()
    entry = next(e for e in entries if e["kind"] == "group" and e["group"]["id"] == data["group_a"].id)
    assert entry["group"]["matched_alias"] == "Sunrise Health"


def test_name_match_on_the_group_name_has_no_matched_alias(db_session, data):
    client = _client(db_session, data["user_a"])
    entries = _search(client, {"name": "Fixture Health", "search_field": "provider_name"}).json()
    entry = next(e for e in entries if e["kind"] == "group" and e["group"]["id"] == data["group_a"].id)
    assert entry["group"]["matched_alias"] is None


def test_matched_alias_is_never_the_legal_name(db_session, data):
    """A second alias spelling the legal name differently still never shows."""
    db = db_session
    org_a, group_a = data["org_a"], data["group_a"]
    db.add(GroupAlias(org_id=org_a.id, group_id=group_a.id, alias="Fixture Health System Inc", kind="also_known_as"))
    db.add(GroupAlias(org_id=org_a.id, group_id=group_a.id, alias="Sunrise Health System", kind="former_name"))
    db.commit()
    client = _client(db_session, data["user_a"])
    for term in ("Inc", "Health System", "System"):
        for e in _search(client, {"name": term, "search_field": "provider_name"}).json():
            if e["kind"] == "group":
                alias = e["group"]["matched_alias"]
                assert alias not in {"Fixture Health System, Inc.", "Fixture Health System Inc"}
    entries = _search(client, {"name": "Sunrise Health S", "search_field": "provider_name"}).json()
    entry = next(e for e in entries if e["kind"] == "group")
    assert entry["group"]["matched_alias"] == "Sunrise Health System"


def test_no_matched_alias_without_a_name_search(db_session, data):
    client = _client(db_session, data["user_a"])
    for params in ({"specialty": "Cardiology"}, {"name": "Sunrise", "search_field": "person"}):
        for e in _search(client, params).json():
            if e["kind"] == "group":
                assert e["group"]["matched_alias"] is None


# ---------------------------------------------------------------------------
# A probe that the directory's age set matches the offices list's.
# ---------------------------------------------------------------------------

def test_directory_age_set_matches_offices(db_session):
    from types import SimpleNamespace

    from app.models import Organization
    db = db_session
    org = Organization(name="Synthetic Clinic", slug="synthetic-clinic-age", kind="tenant")
    db.add(org)
    db.flush()
    db.add(Office(org_id=org.id, provider_name="Synthetic Desk", pedi=Status.unknown, touched_fields={}))
    db.commit()
    f = SimpleNamespace(
        name="", search_field="provider_name", name_exact=False, specialty="",
        insurances=[], subspecialties=[], locations=[],
        adult_only=False, pedi_only=True, spanish=False, new_patients=False,
        show_unknown=True, include_closed=False, age_from_months=None, age_under_months=None,
    )
    _aq, tier = offices_router._age_search(db, org.id, f)
    listed = {row[0] for row in offices_router.apply_office_filters(
        db.query(Office.id).filter(Office.org_id == org.id), org.id, f, tier).all()}
    found = {m["id"] for m in directory_search._matched_offices(db, org.id, f)}
    assert found == listed
    assert len(found) == 1
