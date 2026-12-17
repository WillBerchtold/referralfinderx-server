"""The API proof behind the library names in the office tag cell.

The office save already makes a keyed catalog row and tag the first time a clinic uses a standard name; these tests
pin that, for the two clinic shapes the picker meets: a default (specialty links on) clinic and a typed-tags-only
clinic. Fictional fixture data only.

Covered:
- a direct save of a never-used standard service and condition: keyed tag, filter option with count 1, directory
  search returns the office; default clinic and typed-tags-only clinic;
- a Basic change request: accepted, nothing linked before approval, after Advanced approval tag + count 1;
- a reserved name in an office save: no catalog row, no tag, no filter option (kept as typed);
- /vocabulary/suggest kind=tag: PT -> Physical Therapy, TMJ -> Temporomandibular Joint Disorder, no reserved;
- a name off the list is still refused: 400 unknown_subspecialty.
"""

import pytest
from fastapi.testclient import TestClient

from app import vocabulary
from app.db import get_db
from app.main import app
from app.models import ChangeRequest, Office, OfficeTag, Organization, Role, Subspecialty, Tag, User

from .conftest import auth_headers
from ._specialty_links import turn_on_specialty_links

PT = "Physical Therapy"
TMJ = "Temporomandibular Joint Disorder"
PT_KEY = "service:physical-therapy"
TMJ_KEY = "condition:temporomandibular-joint-disorder"

CLINIC_SHAPES = ["default", "typed_tags_only", "real_clinic"]


def _reserved_tag_entries():
    return [e for e in vocabulary.load().entries
            if e.reserved and e.kind in vocabulary.TOKEN_KINDS]


@pytest.fixture()
def api(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _make_clinic(db_session, shape):
    """A clinic of `shape`, one office with no tags, a Basic and an Advanced user."""
    if shape == "default":
        org = Organization(name="Tag Saves Default Clinic", slug="tag-saves-default-clinic")
        turn_on_specialty_links(org)
    elif shape == "real_clinic":
        org = Organization(name="Tag Saves Real Clinic", slug="tag-saves-real-clinic",
                           specialty_links=True)
    else:
        org = Organization(name="Tag Saves Typed Clinic", slug="tag-saves-typed-clinic", typed_tags=True)
    db_session.add(org)
    db_session.flush()
    emails = {}
    for role in (Role.staff, Role.steward):
        email = f"vps1{role.value}{shape}@vps1.example.org"
        db_session.add(User(org_id=org.id, username=f"vps1{role.value}{shape}", email=email,
                            auth_email=email, role=role))
        emails[role.value] = email
    office = Office(org_id=org.id, provider_name="Tag Saves Fixture Office", subspecialty="")
    other = Office(org_id=org.id, provider_name="Tag Saves Other Office", subspecialty="")
    db_session.add_all([office, other])
    db_session.commit()
    return {"org": org, "basic": emails["staff"], "advanced": emails["steward"],
            "office_id": office.id, "other_id": other.id}


@pytest.fixture(params=CLINIC_SHAPES)
def clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


def _options(api, who):
    resp = api.get("/subspecialties", params={"scope": "search"}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return {o["value"]: o for o in resp.json()}


def _search_ids(api, who, name):
    resp = api.get("/offices", params={"tags": [f"any:{name}"]}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return [o["id"] for o in resp.json()]


def _org_tags(db_session, org):
    db_session.expire_all()
    return {t.name: t for t in db_session.query(Tag).filter(Tag.org_id == org.id).all()}


# --- direct save ------------------------------------------------------------------------------------------------------


def test_advanced_direct_save_of_unused_standard_tags(api, db_session, clinic):
    """A service and a condition the clinic never used save, are keyed, listed with count 1 and searchable."""
    org = clinic["org"]
    assert _org_tags(db_session, org) == {}
    resp = api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": f"{PT}, {TMJ}"},
                     headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 200, resp.text

    tags = _org_tags(db_session, org)
    assert (tags[PT].tag_type, tags[PT].vocab_key) == ("service", PT_KEY)
    assert (tags[TMJ].tag_type, tags[TMJ].vocab_key) == ("condition", TMJ_KEY)
    linked = {t.name for t in tags.values()
              if db_session.query(OfficeTag).filter(OfficeTag.office_id == clinic["office_id"],
                                                    OfficeTag.tag_id == t.id).count() == 1}
    assert linked == {PT, TMJ}

    options = _options(api, clinic["advanced"])
    assert options[PT]["count"] == 1
    assert options[TMJ]["count"] == 1
    assert _search_ids(api, clinic["advanced"], PT) == [clinic["office_id"]]
    assert _search_ids(api, clinic["advanced"], TMJ) == [clinic["office_id"]]


def test_a_short_spelling_saves_the_standard_name(api, db_session, clinic):
    """"PT" typed into a save becomes the standard Physical Therapy tag."""
    resp = api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": "PT"},
                     headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 200, resp.text
    assert PT in _org_tags(db_session, clinic["org"])
    assert _options(api, clinic["advanced"])[PT]["count"] == 1


# --- basic request ------------------------------------------------------------------------------------------------------


def test_basic_request_waits_then_advanced_approval_applies(api, db_session, clinic):
    """A Basic suggestion with the tag is accepted, links nothing, and lands on approval."""
    org = clinic["org"]
    resp = api.post("/change-requests", json={
        "change_type": "update", "office_id": clinic["office_id"],
        "payload": {"subspecialty": f"{PT}, {TMJ}"}}, headers=auth_headers(clinic["basic"]))
    assert resp.status_code == 201, resp.text
    request_id = resp.json()["id"]

    db_session.expire_all()
    assert _org_tags(db_session, org) == {}
    assert db_session.query(OfficeTag).filter(OfficeTag.org_id == org.id).count() == 0
    assert (db_session.get(Office, clinic["office_id"]).subspecialty or "") == ""
    assert db_session.get(ChangeRequest, request_id).status == "Pending"
    assert PT not in _options(api, clinic["advanced"])

    resp = api.post(f"/change-requests/{request_id}/approve", json={},
                    headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 200, resp.text

    tags = _org_tags(db_session, org)
    assert (tags[PT].tag_type, tags[PT].vocab_key) == ("service", PT_KEY)
    assert (tags[TMJ].tag_type, tags[TMJ].vocab_key) == ("condition", TMJ_KEY)
    options = _options(api, clinic["advanced"])
    assert options[PT]["count"] == 1 and options[TMJ]["count"] == 1
    assert _search_ids(api, clinic["advanced"], PT) == [clinic["office_id"]]


# --- reserved names ------------------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_names_get_no_row_no_tag_no_option(api, db_session, clinic):
    """Every reserved tag-kind name sent in an office save is kept as typed and makes nothing keyed."""
    reserved = _reserved_tag_entries()
    assert reserved, "the vocabulary has reserved tag entries to test with"
    for entry in reserved:
        before_rows = db_session.query(Subspecialty).filter(Subspecialty.org_id == clinic["org"].id).count()
        resp = api.patch(f"/offices/{clinic['office_id']}", json={"subspecialty": entry.canonical},
                         headers=auth_headers(clinic["advanced"]))
        assert resp.status_code == 200, (entry.canonical, resp.text)
        db_session.expire_all()
        assert entry.canonical not in _org_tags(db_session, clinic["org"]), entry.canonical
        assert db_session.query(Tag).filter(Tag.org_id == clinic["org"].id,
                                            Tag.vocab_key == entry.key).count() == 0
        assert db_session.query(Subspecialty).filter(
            Subspecialty.org_id == clinic["org"].id,
            Subspecialty.vocab_key == entry.key).count() == 0
        assert db_session.query(Subspecialty).filter(
            Subspecialty.org_id == clinic["org"].id).count() == before_rows
        # The filter list does not show it.
        option = _options(api, clinic["advanced"]).get(entry.canonical)
        assert option is None
        # Kept as typed: the cell holds the words, and the office is not found by a keyed tag.
        assert db_session.get(Office, clinic["office_id"]).subspecialty == entry.canonical


# --- suggest ------------------------------------------------------------------------------------------------------


def _suggest(api, who, q):
    resp = api.get("/vocabulary/suggest", params={"kind": "tag", "q": q}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return resp.json()["matches"]


def test_suggest_pt_and_tmj(api, clinic):
    """The type-ahead finds the standard names from their short forms."""
    assert PT in [m["canonical"] for m in _suggest(api, clinic["advanced"], "PT")]
    assert TMJ in [m["canonical"] for m in _suggest(api, clinic["advanced"], "TMJ")]


@pytest.mark.usefixtures("filled_reserved_list")
def test_suggest_never_returns_a_reserved_entry(api, clinic):
    """Looping the reserved entries' names, kind=tag never returns one (by key or by name)."""
    reserved = _reserved_tag_entries()
    assert reserved
    reserved_keys = {e.key for e in reserved}
    for entry in reserved:
        for q in (entry.canonical, entry.canonical[:4], entry.canonical.lower()):
            matches = _suggest(api, clinic["advanced"], q)
            assert not reserved_keys & {m["key"] for m in matches}, (q, matches)
            assert entry.canonical not in [m["canonical"] for m in matches], q


# --- off the list ------------------------------------------------------------------------------------------------------


def test_a_name_off_the_list_is_still_refused(api, db_session, clinic):
    """A made-up name is 400 unknown_subspecialty on an office save, and nothing is written."""
    resp = api.patch(f"/offices/{clinic['office_id']}",
                     json={"subspecialty": "Zzyzx Quillwork Therapy"},
                     headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "unknown_subspecialty"
    assert _org_tags(db_session, clinic["org"]) == {}
    db_session.expire_all()
    assert (db_session.get(Office, clinic["office_id"]).subspecialty or "") == ""
