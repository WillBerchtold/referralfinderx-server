"""The Standard list read and the batch add (API).

Covered: the read (every eligible entry once, `on_list`, `kind`, never a reserved / joint / search-only entry, roles,
held 409, one timed read); three never-used names land as their own kind (unused tags stay out of the filters, the
pickers' list names them); a bad key refuses the whole batch with no text; already-listed keys are skipped; one Undo
history entry per batch, restoring it removes every added name (tags included) and nothing else; the reserved-token
reads; the answer and the snapshot description carry standard names only.
Shapes: default (demo), real clinic (purpose clinic, access granted) and held. Fictional fixture data only.
"""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import tag_search, vocabulary
from app.db import get_db
from app.main import app
from app.models import (
    Office,
    OfficeTag,
    Organization,
    Role,
    Snapshot,
    Specialty,
    Subspecialty,
    Tag,
    User,
)

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

KIND_ORDER = ("specialty", "subspecialty", "service", "condition", "procedure", "test")
OB_KEY = "specialty:obstetrics-and-gynecology"
PT_KEY = "service:physical-therapy"

RELEASE1_SHAPES = ["default", "real_clinic"]


@pytest.fixture()
def api(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _make_clinic(db_session, shape, offices=2):
    slug = f"list-read-{shape.replace('_', '-')}"
    if shape == "default":
        org = Organization(name="List Read Default Clinic", slug=slug)
        turn_on_specialty_links(org)
    elif shape == "held":
        org = Organization(name="List Read Held Clinic", slug=slug, specialty_links=False)
    elif shape == "typed_tags_only":
        org = Organization(name="List Read Typed Clinic", slug=slug, typed_tags=True)
    else:
        org = Organization(name="List Read Real Clinic", slug=slug, specialty_links=True)
    db_session.add(org)
    db_session.flush()
    emails = {}
    for role in (Role.lite, Role.staff, Role.steward, Role.owner):
        email = f"vps3{role.value}{shape}@vps3.example.org"
        db_session.add(User(org_id=org.id, username=f"vps3{role.value}{shape}", email=email,
                            auth_email=email, role=role))
        emails[role.value] = email
    made = [Office(org_id=org.id, provider_name=f"List Read Fixture Office {i}", subspecialty="")
            for i in range(offices)]
    db_session.add_all(made)
    db_session.commit()
    return {"org": org, "lite": emails["lite"], "basic": emails["staff"], "advanced": emails["steward"],
            "master": emails["owner"], "office_id": made[0].id, "office_ids": [o.id for o in made]}


@pytest.fixture(params=RELEASE1_SHAPES)
def clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


@pytest.fixture(params=["held", "typed_tags_only"])
def held_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


def _vocab():
    return vocabulary.load()


def _eligible():
    return [e for e in _vocab().entries if not e.reserved and e.rule not in ("joint", "search_only")]


def _first(kind, used=()):
    """The first eligible entry of `kind` (by the file's order) not in `used`."""
    return next(e for e in _eligible() if e.kind == kind and e.key not in used)


def _library(api, who, **params):
    return api.get("/vocabulary/library", params=params, headers=auth_headers(who))


def _add(api, who, keys):
    return api.post("/vocabulary/library/add", json={"keys": keys}, headers=auth_headers(who))


def _tag_options(api, who):
    resp = api.get("/subspecialties", params={"scope": "search"}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return {(o["value"], o["type"]): o for o in resp.json()}


def _specialty_options(api, who):
    resp = api.get("/specialties", headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return {o["value"]: o for o in resp.json()}


def _snapshots(api, who):
    resp = api.get("/snapshots", headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _catalog_counts(db_session, org):
    db_session.expire_all()
    return tuple(db_session.query(m).filter(m.org_id == org.id).count()
                 for m in (Specialty, Subspecialty, Tag, Snapshot))


# --- the read ------------------------------------------------------------------------------------------------------


def test_read_lists_every_eligible_entry_once_sorted(api, clinic):
    """Every non-reserved, non-joint, non-search-only entry, once, standard spelling, kind then sort order
    then name; one read timed ."""
    started = time.perf_counter()
    resp = _library(api, clinic["advanced"])
    elapsed_ms = (time.perf_counter() - started) * 1000
    print(f"\nA1 one library read: {elapsed_ms:.1f} ms")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["entries"]
    keys = [r["key"] for r in rows]
    assert len(keys) == len(set(keys))
    assert set(keys) == {e.key for e in _eligible()}
    by_key = {e.key: e for e in _eligible()}
    for row in rows:
        entry = by_key[row["key"]]
        assert isinstance(row.pop("also"), list)  # its content: test_library_rows_carry_also_names
        assert row == {"key": entry.key, "name": entry.canonical, "kind": entry.kind,
                       "abbreviation": entry.abbreviation, "on_list": False}
    sort = _vocab()._sort
    expected = sorted(_eligible(), key=lambda e: (KIND_ORDER.index(e.kind), sort.get(e.key, 0),
                                                   e.canonical.lower()))
    assert keys == [e.key for e in expected]
    assert elapsed_ms < 2000


def test_kind_filters_and_a_bad_kind_is_400(api, clinic):
    """`kind` returns that kind only; the kinds together are the whole read; a bad kind is 400."""
    whole = {r["key"] for r in _library(api, clinic["advanced"]).json()["entries"]}
    union = set()
    for kind in KIND_ORDER:
        resp = _library(api, clinic["advanced"], kind=kind)
        assert resp.status_code == 200, resp.text
        rows = resp.json()["entries"]
        assert rows and {r["kind"] for r in rows} == {kind}
        union |= {r["key"] for r in rows}
    assert union == whole
    for bad in ("tag", "joint", "Specialty", ""):
        assert _library(api, clinic["advanced"], kind=bad).status_code == 400, bad


@pytest.mark.usefixtures("filled_reserved_list")
def test_never_a_reserved_or_joint_entry(api, clinic):
    """Loop every reserved and every joint entry, whole read and per kind."""
    banned = [e for e in _vocab().entries if e.reserved or e.rule in ("joint", "search_only")]
    assert any(e.reserved for e in banned) and any(e.rule == "joint" for e in banned)
    reads = [_library(api, clinic["advanced"]).json()["entries"]]
    reads += [_library(api, clinic["advanced"], kind=k).json()["entries"] for k in KIND_ORDER]
    for rows in reads:
        keys = {r["key"] for r in rows}
        names = {(r["name"], r["kind"]) for r in rows}
        for entry in banned:
            assert entry.key not in keys, entry.key
            if not any(e.canonical == entry.canonical and e.kind == entry.kind for e in _eligible()):
                assert (entry.canonical, entry.kind) not in names, entry.key


def test_a_search_only_entry_is_never_listed_nor_added(api, db_session, clinic, monkeypatch, tmp_path):
    """The file holds no search-only entry; one is added to a copy of it to prove the rule."""
    data = json.loads(vocabulary.DEFAULT_PATH.read_text(encoding="utf-8"))
    data["entries"].append({"key": "service:zzyzx-search-only", "kind": "service",
                            "canonical": "Zzyzx Search Only", "rule": "search_only", "sort_order": 0})
    path = tmp_path / "vocabulary.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(vocabulary, "DEFAULT_PATH", path)
    vocabulary.reset_cache_for_tests()
    try:
        keys = {r["key"] for r in _library(api, clinic["advanced"]).json()["entries"]}
        assert "service:zzyzx-search-only" not in keys
        before = _catalog_counts(db_session, clinic["org"])
        resp = _add(api, clinic["advanced"], [PT_KEY, "service:zzyzx-search-only"])
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == {"code": "not_on_standard_list"}
        assert _catalog_counts(db_session, clinic["org"]) == before
    finally:
        monkeypatch.undo()
        vocabulary.reset_cache_for_tests()


def test_on_list_marks_keyed_and_same_name_rows(api, db_session, clinic):
    """`on_list` is true for a keyed specialty row, a keyed tag, and one unkeyed same-name same-kind tag;
    false for everything else, and a same-name row of ANOTHER kind does not count."""
    org = clinic["org"]
    resp = api.patch(f"/offices/{clinic['office_id']}", json={"specialty": "Obstetrics and Gynecology",
                                                               "subspecialty": "Physical Therapy"},
                     headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 200, resp.text
    cond = _first("condition")
    proc = _first("procedure")
    db_session.add(Tag(org_id=org.id, tag_type="condition", name=cond.canonical.upper(), abbreviation=""))
    # A same-name row of another kind: never makes the procedure "on the list".
    db_session.add(Tag(org_id=org.id, tag_type="service", name=proc.canonical, abbreviation=""))
    db_session.commit()
    rows = {r["key"]: r["on_list"] for r in _library(api, clinic["advanced"]).json()["entries"]}
    on = {k for k, v in rows.items() if v}
    assert on == {OB_KEY, PT_KEY, cond.key}, on


def test_basic_and_lite_get_403(api, clinic):
    """Basic (staff) and Lite are refused both routes; Master reads."""
    for who in ("basic", "lite"):
        assert _library(api, clinic[who]).status_code == 403, who
        assert _add(api, clinic[who], [PT_KEY]).status_code == 403, who
    assert _library(api, clinic["master"]).status_code == 200


def test_held_clinic_gets_409_on_both_routes(api, db_session, held_clinic):
    """A clinic without specialty links gets 409 `standard_list_unavailable` and nothing is written."""
    resp = _library(api, held_clinic["advanced"])
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"code": "standard_list_unavailable"}
    before = _catalog_counts(db_session, held_clinic["org"])
    resp = _add(api, held_clinic["advanced"], [PT_KEY])
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"code": "standard_list_unavailable"}
    assert _catalog_counts(db_session, held_clinic["org"]) == before


# --- batch add: new names ------------------------------------------------------------------------------------------------------


def test_three_new_names_land_as_their_own_kind_with_count_0(api, db_session, clinic):
    """A service, a condition and a specialty the clinic never used: the specialty is a list value with
    count 0; the service and condition are Tags of their own kind, absent from the search filters but in
    the pickers' plain list, and NO Subspecialty row exists for them."""
    org = clinic["org"]
    service, condition = _first("service"), _first("condition")
    specialty = _first("specialty")
    resp = _add(api, clinic["advanced"], [service.key, condition.key, specialty.key])
    assert resp.status_code == 200, resp.text
    tags = _tag_options(api, clinic["advanced"])
    plain = {o["value"]: o for o in _plain_list(api, clinic["advanced"])}
    for entry in (service, condition):
        assert (entry.canonical, entry.kind) not in tags, entry.key
        assert plain[entry.canonical]["count"] == 0, entry.key
        db_session.expire_all()
        tag = db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == entry.key).one()
        assert (tag.tag_type, tag.name, tag.subspecialty_id) == (entry.kind, entry.canonical, None)
        assert db_session.query(Subspecialty).filter(
            Subspecialty.org_id == org.id, Subspecialty.name == entry.canonical).count() == 0
    assert _specialty_options(api, clinic["advanced"])[specialty.canonical]["count"] == 0
    assert db_session.query(Specialty).filter(Specialty.org_id == org.id,
                                              Specialty.vocab_key == specialty.key).count() == 1


def test_procedure_and_test_land_as_their_own_kind(api, db_session, clinic):
    """A procedure and a test name land as their own tag kind, never a subspecialty."""
    org = clinic["org"]
    proc, test = _first("procedure"), _first("test")
    assert _add(api, clinic["advanced"], [proc.key, test.key]).status_code == 200
    db_session.expire_all()
    for entry in (proc, test):
        tag = db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == entry.key).one()
        assert tag.tag_type == entry.kind
    assert db_session.query(Subspecialty).filter(Subspecialty.org_id == org.id).count() == 0


def test_a_subspecialty_key_gets_its_row_and_tag(api, db_session, clinic):
    """A subspecialty key gets its keyed Subspecialty row and a subspecialty tag pointing at it."""
    org = clinic["org"]
    sub = _first("subspecialty")
    assert _add(api, clinic["advanced"], [sub.key]).status_code == 200
    db_session.expire_all()
    row = db_session.query(Subspecialty).filter(Subspecialty.org_id == org.id,
                                                Subspecialty.vocab_key == sub.key).one()
    tag = db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == sub.key).one()
    assert (row.name, tag.tag_type, tag.subspecialty_id) == (sub.canonical, "subspecialty", row.id)
    assert _tag_options(api, clinic["advanced"])[(sub.canonical, "subspecialty")]["count"] == 0


# --- batch add: refusals ------------------------------------------------------------------------------------------------------


def _bad_keys():
    v = _vocab()
    reserved = next(e.key for e in v.entries if e.reserved)
    joint = next(e.key for e in v.entries if e.rule == "joint")
    return {"reserved": reserved, "joint": joint, "unknown": "service:zzyzx-made-up-name"}


@pytest.mark.usefixtures("filled_reserved_list")
@pytest.mark.parametrize("bad", ["reserved", "joint", "unknown"])
def test_one_bad_key_refuses_the_whole_batch_with_no_text(api, db_session, clinic, bad):
    """One reserved, joint or unknown key beside good ones: 400, a code only, nothing written."""
    bad_key = _bad_keys()[bad]
    before = _catalog_counts(db_session, clinic["org"])
    resp = _add(api, clinic["advanced"], [PT_KEY, OB_KEY, bad_key])
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"detail": {"code": "not_on_standard_list"}}
    assert bad_key not in resp.text
    assert _catalog_counts(db_session, clinic["org"]) == before


@pytest.mark.parametrize("keys", [[], [PT_KEY, PT_KEY], [f"service:zzyzx-{i}" for i in range(51)]])
def test_batch_shape_is_1_to_50_distinct(api, db_session, clinic, keys):
    """An empty batch, a repeated key or more than 50 keys is refused before anything is read or written."""
    before = _catalog_counts(db_session, clinic["org"])
    resp = _add(api, clinic["advanced"], keys)
    assert resp.status_code == 422, resp.text
    assert "zzyzx" not in resp.text
    assert _catalog_counts(db_session, clinic["org"]) == before


def test_every_reserved_entry_is_refused(api, db_session, clinic):
    """Loop every reserved entry; each one alone is refused."""
    before = _catalog_counts(db_session, clinic["org"])
    for entry in [e for e in _vocab().entries if e.reserved or e.rule == "joint"]:
        resp = _add(api, clinic["advanced"], [entry.key])
        assert resp.status_code == 400, entry.key
        assert entry.canonical not in resp.text
    assert _catalog_counts(db_session, clinic["org"]) == before


# --- batch add: already listed ------------------------------------------------------------------------------------------------------


def test_already_listed_keys_are_skipped_and_reported(api, db_session, clinic):
    """A key already on the list goes in `already`; the same batch twice leaves one row each."""
    org = clinic["org"]
    api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": "Physical Therapy"},
              headers=auth_headers(clinic["advanced"]))
    cond, sub = _first("condition"), _first("subspecialty")
    batch = [PT_KEY, cond.key, sub.key, OB_KEY]
    first = _add(api, clinic["advanced"], batch)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["already"] == ["Physical Therapy"]
    assert sorted(body["added"]) == sorted([cond.canonical, sub.canonical, "Obstetrics and Gynecology"])
    second = _add(api, clinic["advanced"], batch)
    assert second.status_code == 200, second.text
    assert second.json()["added"] == []
    assert sorted(second.json()["already"]) == sorted(["Physical Therapy", cond.canonical, sub.canonical,
                                                      "Obstetrics and Gynecology"])
    db_session.expire_all()
    for key in (PT_KEY, cond.key, sub.key):
        assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == key).count() == 1, key
    assert db_session.query(Subspecialty).filter(Subspecialty.org_id == org.id,
                                                 Subspecialty.vocab_key == sub.key).count() == 1
    assert db_session.query(Specialty).filter(Specialty.org_id == org.id,
                                              Specialty.vocab_key == OB_KEY).count() == 1
    rows = {r["key"]: r["on_list"] for r in _library(api, clinic["advanced"]).json()["entries"]}
    assert all(rows[k] for k in batch)


# --- Undo ------------------------------------------------------------------------------------------------------


def _restore(api, clinic, snap_id):
    resp = api.post(f"/snapshots/{snap_id}/restore", headers=auth_headers(clinic["master"]))
    assert resp.status_code == 200, resp.text


def test_one_undo_entry_and_restore_removes_every_added_name(api, db_session, clinic):
    """One Undo history entry per batch; restoring it removes every added name (tags included) and nothing
    that was there before."""
    org = clinic["org"]
    api.patch(f"/offices/{clinic['office_id']}", json={"specialty": "Cardiology", "subspecialty": "Physical Therapy"},
              headers=auth_headers(clinic["advanced"]))
    db_session.expire_all()
    kept = {m.__name__: {r.id for r in db_session.query(m).filter(m.org_id == org.id)}
            for m in (Specialty, Subspecialty, Tag)}
    snaps_before = len(_snapshots(api, clinic["advanced"]))
    service = _first("service", used={PT_KEY})
    cond, proc, sub, spec = _first("condition"), _first("procedure"), _first("subspecialty"), OB_KEY
    resp = _add(api, clinic["advanced"], [service.key, cond.key, proc.key, sub.key, spec])
    assert resp.status_code == 200, resp.text
    change_id = resp.json()["change_id"]
    snaps = _snapshots(api, clinic["advanced"])
    assert len(snaps) == snaps_before + 1
    assert snaps[0]["id"] == change_id and snaps[0]["action"] == "add_standard_names"
    _restore(api, clinic, change_id)
    db_session.expire_all()
    now = {m.__name__: {r.id for r in db_session.query(m).filter(m.org_id == org.id)}
           for m in (Specialty, Subspecialty, Tag)}
    assert now == kept
    for key in (service.key, cond.key, proc.key, sub.key, spec):
        assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == key).count() == 0, key
    rows = {r["key"]: r["on_list"] for r in _library(api, clinic["advanced"]).json()["entries"]}
    assert {k for k, v in rows.items() if v} == {PT_KEY, "specialty:cardiology"}


def test_a_tag_an_office_linked_after_the_add_is_kept(api, db_session, clinic):
    """Undo's rule for linked rows: a tag an office linked after the add survives the restore."""
    org = clinic["org"]
    service, cond = _first("service", used={PT_KEY}), _first("condition")
    resp = _add(api, clinic["advanced"], [service.key, cond.key])
    assert resp.status_code == 200, resp.text
    resp2 = api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": service.canonical},
                      headers=auth_headers(clinic["advanced"]))
    assert resp2.status_code == 200, resp2.text
    db_session.expire_all()
    linked_tag = db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == service.key).one()
    assert db_session.query(OfficeTag).filter(OfficeTag.tag_id == linked_tag.id).count() == 1
    _restore(api, clinic, resp.json()["change_id"])
    db_session.expire_all()
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == service.key).count() == 1
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == cond.key).count() == 0


def test_a_batch_that_adds_nothing_leaves_no_undo_entry(api, clinic):
    """A batch whose every key is already listed writes nothing, so it leaves no Undo history entry."""
    assert _add(api, clinic["advanced"], [PT_KEY]).status_code == 200
    count = len(_snapshots(api, clinic["advanced"]))
    resp = _add(api, clinic["advanced"], [PT_KEY])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"added": [], "already": ["Physical Therapy"], "change_id": None}
    assert len(_snapshots(api, clinic["advanced"])) == count


# --- reserved typed text ------------------------------------------------------------------------------------------------------


@pytest.fixture(params=RELEASE1_SHAPES + ["held", "typed_tags_only"])
def any_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


@pytest.mark.usefixtures("filled_reserved_list")
def test_plain_subspecialties_hides_reserved_typed_text(api, db_session, any_clinic):
    """Plain `GET /subspecialties` lists no reserved typed token; other counts unchanged."""
    reserved = [e for e in _vocab().entries if e.reserved and e.kind in vocabulary.TOKEN_KINDS]
    reserved_specialty = next(e for e in _vocab().entries if e.reserved and e.kind == "specialty")
    first, second = any_clinic["office_ids"][:2]
    db_session.get(Office, first).subspecialty = ", ".join(
        ["Zzyzx Old Typed Word", "Physical Therapy"] + [e.canonical for e in reserved])
    db_session.get(Office, second).subspecialty = f"Physical Therapy, {reserved_specialty.canonical}"
    db_session.commit()
    resp = api.get("/subspecialties", headers=auth_headers(any_clinic["advanced"]))
    assert resp.status_code == 200, resp.text
    values = {o["value"]: o["count"] for o in resp.json()}
    for entry in reserved + [reserved_specialty]:
        assert entry.canonical not in values, entry.canonical
    assert values["Zzyzx Old Typed Word"] == 1
    assert values["Physical Therapy"] == 2


def test_reserved_check_runs_once_per_distinct_token(api, db_session, monkeypatch):
    """One options build looks each distinct token up once, however many offices hold it."""
    clinic = _make_clinic(db_session, "default", offices=12)
    for oid in clinic["office_ids"]:
        db_session.get(Office, oid).subspecialty = "Zzyzx Old Typed Word, Zzyzx Second Word"
    db_session.commit()
    seen = []
    real = tag_search._reserved_token

    def counting(token):
        seen.append(token)
        return real(token)

    monkeypatch.setattr(tag_search, "_reserved_token", counting)
    for params in ({"scope": "search"}, {}):
        seen.clear()
        resp = api.get("/subspecialties", params=params, headers=auth_headers(clinic["advanced"]))
        assert resp.status_code == 200, resp.text
        assert len(seen) == len(set(seen)), (params, seen)
        assert {"Zzyzx Old Typed Word", "Zzyzx Second Word"} <= set(seen)


# --- answer and description ------------------------------------------------------------------------------------------------------


def test_answer_and_description_carry_standard_names_only(api, db_session, clinic):
    """The answer names standard spellings; the snapshot description is those names, nothing typed."""
    cond = _first("condition")
    resp = _add(api, clinic["advanced"], [OB_KEY, cond.key])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"added", "already", "change_id"}
    assert body["added"] == ["Obstetrics and Gynecology", cond.canonical]
    db_session.expire_all()
    snap = db_session.get(Snapshot, body["change_id"])
    assert snap.action == "add_standard_names"
    assert snap.description == f"Obstetrics and Gynecology, {cond.canonical}"
    standard = {e.canonical for e in _eligible()}
    for name in body["added"] + body["already"]:
        assert name in standard


# --- added keyed tags show in the pickers' list only ----------------------


def _plain_list(api, who):
    resp = api.get("/subspecialties", headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _search_list(api, who):
    resp = api.get("/subspecialties", params={"scope": "search"}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_added_service_and_condition_show_in_the_pickers_list_only(api, clinic):
    """After the add, the plain list holds the service and condition once, count 0; `scope=search`
    (the filters) holds neither until an office uses it."""
    service, condition = _first("service"), _first("condition")
    assert _add(api, clinic["advanced"], [service.key, condition.key]).status_code == 200
    search = _search_list(api, clinic["advanced"])
    plain = _plain_list(api, clinic["advanced"])
    for entry in (service, condition):
        hits = [o for o in search if o["value"] == entry.canonical]
        assert hits == [], hits
        plain_hits = [o for o in plain if o["value"] == entry.canonical]
        assert len(plain_hits) == 1 and plain_hits[0]["count"] == 0, plain_hits


def test_a_linked_tags_count_and_other_options_are_unchanged(api, clinic):
    """A linked tag keeps its count; every option there before keeps its value and count."""
    api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": "Physical Therapy"},
              headers=auth_headers(clinic["advanced"]))
    search_before = _search_list(api, clinic["advanced"])
    plain_before = _plain_list(api, clinic["advanced"])
    assert [o["count"] for o in search_before if o["value"] == "Physical Therapy"] == [1]
    service, condition = _first("service", used={PT_KEY}), _first("condition")
    assert _add(api, clinic["advanced"], [service.key, condition.key]).status_code == 200
    search_after = _search_list(api, clinic["advanced"])
    plain_after = _plain_list(api, clinic["advanced"])
    new = {service.canonical, condition.canonical}
    assert [o for o in search_after if o["value"] not in new] == search_before
    assert [o for o in plain_after if o["value"] not in new] == plain_before


def test_held_and_typed_tags_answers_are_unchanged(api, db_session, held_clinic):
    """A held and a typed-tags-only clinic: an unlinked keyed tag changes neither read."""
    api.patch(f"/offices/{held_clinic['office_id']}", json={"subspecialty": "Physical Therapy"},
              headers=auth_headers(held_clinic["advanced"]))
    search_before = _search_list(api, held_clinic["advanced"])
    plain_before = _plain_list(api, held_clinic["advanced"])
    condition = _first("condition")
    db_session.add(Tag(org_id=held_clinic["org"].id, tag_type="condition", name=condition.canonical,
                       vocab_key=condition.key, abbreviation=""))
    db_session.commit()
    assert _search_list(api, held_clinic["advanced"]) == search_before
    assert _plain_list(api, held_clinic["advanced"]) == plain_before


# --- Undo, also names, restore and inactive rows ---------------------------------------------------------------------


def _org_ids(db_session, org):
    db_session.expire_all()
    return {m.__name__: {r.id for r in db_session.query(m).filter(m.org_id == org.id)}
            for m in (Specialty, Subspecialty, Tag)}


def test_undo_removes_an_added_subspecialty_and_its_added_parent(api, db_session, clinic):
    """One batch adds a subspecialty AND its parent specialty; Undo removes both, and the tag."""
    org = clinic["org"]
    keys = {e.key for e in _eligible()}
    sub = next(e for e in _eligible()
               if e.kind == "subspecialty" and e.parents and e.parents[0] in keys)
    before = _org_ids(db_session, org)
    resp = _add(api, clinic["advanced"], [sub.parents[0], sub.key])
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    row = db_session.query(Subspecialty).filter(Subspecialty.org_id == org.id,
                                                Subspecialty.vocab_key == sub.key).one()
    assert row.specialty_id is not None  # the child points at the parent the same batch added
    _restore(api, clinic, resp.json()["change_id"])
    assert _org_ids(db_session, org) == before


def test_library_rows_carry_also_names(api, clinic):
    """Each row carries `also` -- the entry's other standard spellings, deduped, never its own name and
    never reserved text. Gastroenterology has "GI"."""
    rows = {r["key"]: r for r in _library(api, clinic["advanced"]).json()["entries"]}
    gi = rows["specialty:gastroenterology"]
    assert "GI" in gi["also"]
    assert "OBGYN" in rows[OB_KEY]["also"]
    reserved = set()
    for e in _vocab().entries:
        if e.reserved:
            reserved.add(vocabulary.normalise(e.canonical))
            reserved.update(vocabulary.normalise(s) for s in e.replaces)
    for r in rows.values():
        normed = [vocabulary.normalise(s) for s in r["also"]]
        assert len(normed) == len(set(normed)), r
        assert vocabulary.normalise(r["name"]) not in normed, r
        assert not reserved & set(normed), r


def test_an_older_restore_keeps_an_unlinked_tag_added_since(api, db_session, clinic):
    """A restore of any snapshot other than `add_standard_names` behaves as before: an unlinked
    tag added after it stays."""
    from app.snapshots import create_snapshot
    org = clinic["org"]
    snap = create_snapshot(db_session, org.id, "rename_specialty", "fixture")
    db_session.commit()
    cond = _first("condition")
    resp = _add(api, clinic["advanced"], [cond.key])
    assert resp.status_code == 200, resp.text
    _restore(api, clinic, snap.id)
    db_session.expire_all()
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == cond.key).count() == 1


def test_an_add_standard_names_restore_drops_the_unlinked_tag(api, db_session, clinic):
    """The same tag goes when the snapshot restored is the batch add's own."""
    org = clinic["org"]
    cond = _first("condition")
    resp = _add(api, clinic["advanced"], [cond.key])
    assert resp.status_code == 200, resp.text
    _restore(api, clinic, resp.json()["change_id"])
    db_session.expire_all()
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == cond.key).count() == 0


def _picker_names(api, who):
    return {o["value"] for o in _plain_list(api, who)}


def test_an_inactive_row_is_not_on_list_and_adding_switches_it_back_on(api, db_session, clinic):
    """`on_list` counts active rows only; adding a name whose row (or tag) is inactive switches it back on,
    in the pickers; Undo makes it inactive again."""
    org = clinic["org"]
    cond = _first("condition")
    sub = _first("subspecialty")
    db_session.add(Specialty(org_id=org.id, name="Obstetrics and Gynecology", vocab_key=OB_KEY, is_active=False))
    db_session.add(Subspecialty(org_id=org.id, name=sub.canonical, vocab_key=sub.key, is_active=False))
    db_session.add(Tag(org_id=org.id, tag_type="condition", name=cond.canonical, abbreviation="",
                       vocab_key=cond.key, is_active=False))
    db_session.commit()
    who = clinic["advanced"]
    rows = {r["key"]: r["on_list"] for r in _library(api, who).json()["entries"]}
    assert (rows[OB_KEY], rows[cond.key], rows[sub.key]) == (False, False, False)
    assert "Obstetrics and Gynecology" not in _specialty_options(api, who)
    assert cond.canonical not in _picker_names(api, who)
    resp = _add(api, who, [OB_KEY, cond.key, sub.key])
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["added"]) == {"Obstetrics and Gynecology", cond.canonical, sub.canonical}
    db_session.expire_all()
    q = lambda m, k: db_session.query(m).filter(m.org_id == org.id, m.vocab_key == k).one()  # noqa: E731
    assert (q(Specialty, OB_KEY).is_active, q(Tag, cond.key).is_active, q(Subspecialty, sub.key).is_active) \
        == (True, True, True)
    assert "Obstetrics and Gynecology" in _specialty_options(api, who)
    assert cond.canonical in _picker_names(api, who)
    rows = {r["key"]: r["on_list"] for r in _library(api, who).json()["entries"]}
    assert (rows[OB_KEY], rows[cond.key], rows[sub.key]) == (True, True, True)
    _restore(api, clinic, resp.json()["change_id"])
    db_session.expire_all()
    assert (q(Specialty, OB_KEY).is_active, q(Tag, cond.key).is_active, q(Subspecialty, sub.key).is_active) \
        == (False, False, False)
    assert cond.canonical not in _picker_names(api, who)
    rows = {r["key"]: r["on_list"] for r in _library(api, who).json()["entries"]}
    assert (rows[OB_KEY], rows[cond.key], rows[sub.key]) == (False, False, False)


# --- two identical batches at once ----------------------------------------------------------


def test_the_clinic_lock_is_taken_before_on_list_is_read(api, clinic, monkeypatch):
    """The batch takes the clinic's lock BEFORE it reads `on_list`, so a later batch waits for an
    earlier one to commit and then reads what it wrote (on SQLite the lock is a no-op: one writer)."""
    from app.routers import vocabulary as route

    calls = []
    real_lock, real_test = route._lock_clinic_list, route._on_list_test
    monkeypatch.setattr(route, "_lock_clinic_list",
                        lambda db, org_id: (calls.append(("lock", org_id)), real_lock(db, org_id))[1])
    monkeypatch.setattr(route, "_on_list_test",
                        lambda db, org_id: (calls.append(("on_list", org_id)), real_test(db, org_id))[1])
    resp = _add(api, clinic["advanced"], [PT_KEY])
    assert resp.status_code == 200, resp.text
    org_id = clinic["org"].id
    assert calls == [("lock", org_id), ("on_list", org_id)]


def test_a_second_identical_batch_reports_all_already_and_writes_no_snapshot(api, db_session, clinic):
    """Once the first batch has committed, the same batch again adds nothing, names every key in
    `already`, writes no Undo entry (change_id null) and no row."""
    cond, sub = _first("condition"), _first("subspecialty")
    batch = [PT_KEY, cond.key, sub.key, OB_KEY]
    first = _add(api, clinic["advanced"], batch)
    assert first.status_code == 200, first.text
    assert first.json()["change_id"] is not None
    before = _catalog_counts(db_session, clinic["org"])
    second = _add(api, clinic["advanced"], batch)
    assert second.status_code == 200, second.text
    assert second.json()["added"] == [] and second.json()["change_id"] is None
    assert sorted(second.json()["already"]) == sorted(first.json()["added"])
    assert _catalog_counts(db_session, clinic["org"]) == before


def test_two_switched_off_rows_differing_by_case_are_switched_back_on_lowest_id(api, db_session, clinic):
    """Two switched-off keyless rows whose names differ only by case (a specialty and a
    subspecialty) no longer make the add answer 409 every time: the add keys and switches on the lowest id,
    leaves the other off, a second add reports `already`, and Undo switches the row off again."""
    org = clinic["org"]
    sub = _first("subspecialty")
    specs = [Specialty(org_id=org.id, name="Obstetrics and Gynecology", is_active=False),
             Specialty(org_id=org.id, name="OBSTETRICS AND GYNECOLOGY", is_active=False)]
    subs = [Subspecialty(org_id=org.id, name=sub.canonical, is_active=False),
            Subspecialty(org_id=org.id, name=sub.canonical.lower(), is_active=False)]
    db_session.add_all(specs + subs)
    db_session.commit()
    low_spec, high_spec = sorted(s.id for s in specs)
    low_sub, high_sub = sorted(s.id for s in subs)
    who = clinic["advanced"]
    resp = _add(api, who, [OB_KEY, sub.key])
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["added"]) == {"Obstetrics and Gynecology", sub.canonical}
    db_session.expire_all()
    g = db_session.get
    assert (g(Specialty, low_spec).vocab_key, g(Specialty, low_spec).is_active) == (OB_KEY, True)
    assert (g(Specialty, high_spec).vocab_key, g(Specialty, high_spec).is_active) == (None, False)
    assert (g(Subspecialty, low_sub).vocab_key, g(Subspecialty, low_sub).is_active) == (sub.key, True)
    assert (g(Subspecialty, high_sub).vocab_key, g(Subspecialty, high_sub).is_active) == (None, False)
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.vocab_key == sub.key).one().is_active
    again = _add(api, who, [OB_KEY, sub.key])
    assert again.status_code == 200, again.text
    assert again.json()["added"] == [] and again.json()["change_id"] is None
    _restore(api, clinic, resp.json()["change_id"])
    db_session.expire_all()
    assert not g(Specialty, low_spec).is_active and not g(Specialty, high_spec).is_active
    assert not g(Subspecialty, low_sub).is_active and not g(Subspecialty, high_sub).is_active


def test_a_restore_takes_the_clinic_lock_before_it_reads(api, db_session, clinic, monkeypatch):
    """An Undo takes the same per-clinic lock as the batch add, first, so the two never interleave
    (on SQLite the lock is a no-op: one writer)."""
    from app import snapshots
    from app.routers import vocabulary as route

    resp = _add(api, clinic["advanced"], [PT_KEY])
    assert resp.status_code == 200, resp.text
    calls = []
    real_lock, real_check = snapshots.lock_clinic_list, snapshots.check_restorable
    monkeypatch.setattr(snapshots, "lock_clinic_list",
                        lambda db, org_id: (calls.append(("lock", org_id)), real_lock(db, org_id))[1])
    monkeypatch.setattr(snapshots, "check_restorable",
                        lambda snap: (calls.append(("read", snap.id)), real_check(snap))[1])
    _restore(api, clinic, resp.json()["change_id"])
    # The restore route takes the lock too, before its safety snapshot, so it is taken once
    # there and once more in `restore_snapshot` -- every time before the read.
    first_read = calls.index(("read", resp.json()["change_id"]))
    assert calls[0] == ("lock", clinic["org"].id) and first_read > 0
    assert set(calls[:first_read]) == {("lock", clinic["org"].id)}
    # The add's lock is the same helper, so the two share one key.
    assert route._lock_clinic_list.__module__ == route.__name__
    seen = []
    monkeypatch.setattr(snapshots, "lock_clinic_list", lambda db, org_id: seen.append(org_id))
    route._lock_clinic_list(db_session, clinic["org"].id)
    assert seen == [clinic["org"].id]


RFX_TEST_PG_URL = os.environ.get("RFX_TEST_PG_URL")


@pytest.mark.skipif(not RFX_TEST_PG_URL, reason="set RFX_TEST_PG_URL to a local Postgres to run the two-session race")
def test_a_batch_waits_for_the_clinic_lock_then_sees_the_first_batch():
    """On a real Postgres, two sessions: while session A holds the clinic's lock, session B's
    identical batch waits; A adds and commits; B then answers every name `already` with change_id null, and the
    clinic has exactly one Undo entry. Throwaway database from the models, dropped in a `finally`; refuses the
    master and production (db_url_guard). Synthetic data only."""
    import secrets
    import threading

    import db_url_guard
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session

    from app.routers import vocabulary as route
    from app.schemas import LibraryAddIn

    from ._schema_template import create_schema

    role = db_url_guard.classify_url(RFX_TEST_PG_URL)
    if role in (db_url_guard.MASTER, db_url_guard.PRODUCTION):
        raise db_url_guard.DbUrlRefused("RFX_TEST_PG_URL names the master or production; refused.")
    assert role == db_url_guard.LOCAL_POSTGRES
    name = f"rfx_vp_ki12_{secrets.token_hex(4)}"
    admin = create_engine(RFX_TEST_PG_URL, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(make_url(RFX_TEST_PG_URL).set(database=name).render_as_string(hide_password=False))
        create_schema(engine)
        with Session(engine) as s:
            org = Organization(name="VP KI12 Fictional Clinic", slug=f"vp-ki12-{secrets.token_hex(3)}")
            turn_on_specialty_links(org)
            s.add(org)
            s.flush()
            user = User(org_id=org.id, username="vpki12steward", email="vpki12@vpki12.example.org",
                        auth_email="vpki12@vpki12.example.org", role=Role.steward)
            s.add(user)
            s.commit()
            org_id, user_id = org.id, user.id
        cond = _first("condition")
        body = LibraryAddIn(keys=[PT_KEY, cond.key, OB_KEY])
        out = {}

        def batch_b():
            with Session(engine) as b:
                try:
                    out["b"] = route.add_from_library(body, b, b.get(User, user_id))
                except Exception as exc:  # surfaced by the asserts below
                    out["b_error"] = exc

        with Session(engine) as a:
            route._lock_clinic_list(a, org_id)  # A is mid-batch: it holds the clinic's lock
            thread = threading.Thread(target=batch_b)
            thread.start()
            thread.join(timeout=1.5)
            assert thread.is_alive(), f"batch B did not wait for the clinic's lock: {out}"
            out["a"] = route.add_from_library(body, a, a.get(User, user_id))  # commits, releasing the lock
        thread.join(timeout=30)
        assert not thread.is_alive() and "b_error" not in out, out
        assert sorted(out["a"]["added"]) == sorted([e.canonical for e in map(_vocab().entry, body.keys)])
        assert out["a"]["change_id"] is not None
        assert out["b"] == {"added": [], "already": out["b"]["already"], "change_id": None}
        assert sorted(out["b"]["already"]) == sorted(out["a"]["added"])
        with Session(engine) as s:
            assert s.query(Snapshot).filter(Snapshot.org_id == org_id).count() == 1
            assert s.query(Tag).filter(Tag.org_id == org_id, Tag.vocab_key == PT_KEY).count() == 1
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
