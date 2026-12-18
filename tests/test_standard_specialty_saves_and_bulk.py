"""The API proof behind library names in the specialty field, the wizard and bulk edit.

Covered: specialty direct save; a new office (the wizard's route); bulk edit adds one catalog row and one tag for 20
offices; reserved tag text is no filter option, other counts unchanged; the real-clinic shape (purpose clinic, access
granted, specialty links on).
Fictional fixture data only.
"""

import pytest
from fastapi.testclient import TestClient

from app import vocabulary
from app.db import get_db
from app.main import app
from app.models import Office, OfficeSpecialty, OfficeTag, Organization, Role, Specialty, Subspecialty, Tag, User

from ._specialty_links import turn_on_specialty_links
from .conftest import auth_headers

OB = "Obstetrics and Gynecology"
OB_KEY = "specialty:obstetrics-and-gynecology"
PT = "Physical Therapy"
PT_KEY = "service:physical-therapy"

CLINIC_SHAPES = ["default", "typed_tags_only", "real_clinic"]


@pytest.fixture()
def api(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _make_clinic(db_session, shape, offices=2):
    slug = f"specialty-saves-{shape.replace('_', '-')}"
    if shape == "default":
        org = Organization(name="Specialty Saves Default Clinic", slug=slug)
        turn_on_specialty_links(org)
    elif shape == "held":
        # A held clinic (no demo purpose, no access grant, typed-tags off): the filter options' held path.
        org = Organization(name="Specialty Saves Held Clinic", slug=slug, specialty_links=False)
    elif shape == "typed_tags_only":
        org = Organization(name="Specialty Saves Typed Clinic", slug=slug, typed_tags=True)
    else:
        org = Organization(name="Specialty Saves Real Clinic", slug=slug, specialty_links=True)
    db_session.add(org)
    db_session.flush()
    emails = {}
    for role in (Role.staff, Role.steward):
        email = f"vps2{role.value}{shape}@vps2.example.org"
        db_session.add(User(org_id=org.id, username=f"vps2{role.value}{shape}", email=email,
                            auth_email=email, role=role))
        emails[role.value] = email
    made = [Office(org_id=org.id, provider_name=f"Specialty Saves Fixture Office {i}", subspecialty="")
            for i in range(offices)]
    db_session.add_all(made)
    db_session.commit()
    return {"org": org, "basic": emails["staff"], "advanced": emails["steward"],
            "office_id": made[0].id, "office_ids": [o.id for o in made]}


@pytest.fixture(params=CLINIC_SHAPES)
def clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


# The typed-tags-only clinic takes the plain specialty path by design: keyed specialty rows are for specialty-links clinics only.
RELEASE1_SHAPES = ["default", "real_clinic"]


@pytest.fixture(params=RELEASE1_SHAPES)
def r1_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


# This also runs on a held clinic: its options come from the held path.
@pytest.fixture(params=CLINIC_SHAPES + ["held"])
def a4_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param)


@pytest.fixture(params=CLINIC_SHAPES)
def big_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param, offices=20)


@pytest.fixture(params=RELEASE1_SHAPES)
def r1_big_clinic(request, api, db_session):
    return _make_clinic(db_session, request.param, offices=20)


def _tag_options(api, who):
    resp = api.get("/subspecialties", params={"scope": "search"}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return {o["value"]: o for o in resp.json()}


def _specialty_options(api, who):
    resp = api.get("/specialties", headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return {o["value"]: o for o in resp.json()}


def _search_ids(api, who, name):
    resp = api.get("/offices", params={"specialty": name}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return sorted(o["id"] for o in resp.json())


def _rows(db_session, org, model, key):
    db_session.expire_all()
    return db_session.query(model).filter(model.org_id == org.id, model.vocab_key == key).all()


def _suggest(api, who, kind, q):
    resp = api.get("/vocabulary/suggest", params={"kind": kind, "q": q}, headers=auth_headers(who))
    assert resp.status_code == 200, resp.text
    return resp.json()["matches"]


def _reserved(kind_set):
    return [e for e in vocabulary.load().entries if e.reserved and e.kind in kind_set]


# --- direct save ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sent", ["OBGYN", OB])
def test_advanced_direct_save_of_an_unused_standard_specialty(api, db_session, r1_clinic, sent):
    """Short or full form saves; one keyed Specialty row; filter count 1; directory search finds the office."""
    org = r1_clinic["org"]
    assert _rows(db_session, org, Specialty, OB_KEY) == []
    resp = api.patch(f"/offices/{r1_clinic['office_id']}", json={"specialty": sent},
                     headers=auth_headers(r1_clinic["advanced"]))
    assert resp.status_code == 200, resp.text
    assert len(_rows(db_session, org, Specialty, OB_KEY)) == 1
    assert _specialty_options(api, r1_clinic["advanced"])[OB]["count"] == 1
    assert _search_ids(api, r1_clinic["advanced"], OB) == [r1_clinic["office_id"]]


def test_cap_of_ten_and_main_specialty_unchanged(api, db_session, r1_clinic):
    """The first name stays main; an 11th name is refused."""
    names = [OB, "Cardiology", "Dermatology", "Neurology", "Urology", "Gastroenterology",
             "Endocrinology", "Rheumatology", "Pulmonology", "Nephrology"]
    resp = api.patch(f"/offices/{r1_clinic['office_id']}", json={"specialties": names},
                     headers=auth_headers(r1_clinic["advanced"]))
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Office, r1_clinic["office_id"]).specialty == OB
    main = db_session.query(OfficeSpecialty).filter_by(office_id=r1_clinic["office_id"], is_main=True).all()
    assert len(main) == 1
    resp = api.patch(f"/offices/{r1_clinic['office_id']}", json={"specialties": names + ["Hematology"]},
                     headers=auth_headers(r1_clinic["advanced"]))
    assert resp.status_code == 422, resp.text
    db_session.expire_all()
    assert db_session.query(OfficeSpecialty).filter_by(office_id=r1_clinic["office_id"]).count() == 10


def test_suggest_specialty_has_it_and_never_a_reserved_one(api, clinic):
    """kind=specialty finds OBGYN; no reserved specialty is returned by key or name."""
    assert OB in [m["canonical"] for m in _suggest(api, clinic["advanced"], "specialty", "OBGYN")]
    reserved = _reserved({"specialty"})
    reserved_keys = {e.key for e in reserved}
    for entry in reserved:
        for q in (entry.canonical, entry.canonical[:4], entry.canonical.lower()):
            matches = _suggest(api, clinic["advanced"], "specialty", q)
            assert not reserved_keys & {m["key"] for m in matches}, (q, matches)
            assert entry.canonical not in [m["canonical"] for m in matches], q


# --- new office ------------------------------------------------------------------------------------------------------


def _new_office(api, who, **extra):
    body = {"provider_name": "Specialty Saves Wizard Office", "address": "1 Example Way", "city": "Waukesha",
            "state": "WI", "zip_code": "53186", **extra}
    return api.post("/offices", json=body, headers=auth_headers(who))


def test_new_office_with_standard_tag_and_specialty(api, db_session, r1_clinic):
    """A never-used standard tag and specialty make keyed rows, filter count 1."""
    org = r1_clinic["org"]
    resp = _new_office(api, r1_clinic["advanced"], specialty=OB, subspecialty=PT)
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["id"]
    assert len(_rows(db_session, org, Specialty, OB_KEY)) == 1
    assert len(_rows(db_session, org, Tag, PT_KEY)) == 1
    assert _specialty_options(api, r1_clinic["advanced"])[OB]["count"] == 1
    assert _tag_options(api, r1_clinic["advanced"])[PT]["count"] == 1
    assert _search_ids(api, r1_clinic["advanced"], OB) == [new_id]


def test_new_office_with_standard_tag_typed_tags_clinic(api, db_session, big_clinic):
    """The tag half holds on every shape, the typed-tags clinic included."""
    resp = _new_office(api, big_clinic["advanced"], subspecialty=PT)
    assert resp.status_code == 201, resp.text
    assert len(_rows(db_session, big_clinic["org"], Tag, PT_KEY)) == 1
    assert _tag_options(api, big_clinic["advanced"])[PT]["count"] == 1


def test_a_name_off_the_list_is_still_refused(api, clinic):
    """Made-up names are 400 with the plain codes."""
    resp = _new_office(api, clinic["advanced"], specialty="Zzyzx Quillwork Medicine")
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "unknown_specialty"
    resp = _new_office(api, clinic["advanced"], subspecialty="Zzyzx Quillwork Therapy")
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "unknown_subspecialty"


# --- bulk edit ------------------------------------------------------------------------------------------------------


def _bulk(api, clinic, payload):
    resp = api.post("/change-requests", json={
        "change_type": "bulk_update", "office_ids": clinic["office_ids"], "payload": payload},
        headers=auth_headers(clinic["basic"]))
    assert resp.status_code == 201, resp.text
    resp = api.post(f"/change-requests/{resp.json()['id']}/approve", json={},
                    headers=auth_headers(clinic["advanced"]))
    assert resp.status_code == 200, resp.text


def test_bulk_tag_for_20_offices_makes_one_row_and_one_tag(api, db_session, big_clinic):
    """One never-used standard tag on 20 offices: one catalog row, one tag, filter count 20."""
    org = big_clinic["org"]
    assert len(big_clinic["office_ids"]) == 20
    _bulk(api, big_clinic, {"subspecialty": PT})
    assert len(_rows(db_session, org, Tag, PT_KEY)) == 1
    assert db_session.query(Tag).filter(Tag.org_id == org.id, Tag.name == PT).count() == 1
    assert db_session.query(OfficeTag).filter(OfficeTag.org_id == org.id).count() == 20
    assert _tag_options(api, big_clinic["advanced"])[PT]["count"] == 20


def test_bulk_specialty_for_20_offices_makes_one_row(api, db_session, r1_big_clinic):
    """Same for a standard specialty."""
    org = r1_big_clinic["org"]
    _bulk(api, r1_big_clinic, {"specialty": OB})
    assert len(_rows(db_session, org, Specialty, OB_KEY)) == 1
    assert db_session.query(Specialty).filter(Specialty.org_id == org.id, Specialty.name == OB).count() == 1
    assert _specialty_options(api, r1_big_clinic["advanced"])[OB]["count"] == 20
    assert _search_ids(api, r1_big_clinic["advanced"], OB) == sorted(r1_big_clinic["office_ids"])


# --- reserved text --------------------------------------------------------------------------------------


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_text_is_no_filter_option_but_the_office_keeps_it(api, db_session, a4_clinic):
    """A reserved name typed in the tag cell is no filter option; the office keeps its text."""
    reserved = _reserved(vocabulary.TOKEN_KINDS)
    assert reserved
    for entry in reserved:
        resp = api.patch(f"/offices/{a4_clinic['office_id']}", json={"subspecialty": entry.canonical},
                         headers=auth_headers(a4_clinic["advanced"]))
        assert resp.status_code == 200, (entry.canonical, resp.text)
        assert entry.canonical not in _tag_options(api, a4_clinic["advanced"]), entry.canonical
        got = api.get(f"/offices/{a4_clinic['office_id']}", headers=auth_headers(a4_clinic["advanced"]))
        assert got.status_code == 200, got.text
        db_session.expire_all()
        assert db_session.get(Office, a4_clinic["office_id"]).subspecialty == entry.canonical


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_specialty_text_in_the_tag_cell_is_no_filter_option(api, db_session, a4_clinic):
    """A reserved SPECIALTY spelling in the tag cell is hidden too. The API refuses it on save
    (unknown_subspecialty), so it can only be old data: put it in the cell directly."""
    reserved = _reserved({"specialty"})
    assert reserved
    office = db_session.get(Office, a4_clinic["office_id"])
    office.subspecialty = ", ".join(e.canonical for e in reserved)
    db_session.commit()
    options = _tag_options(api, a4_clinic["advanced"])
    for entry in reserved:
        assert entry.canonical not in options, entry.canonical
    got = api.get(f"/offices/{a4_clinic['office_id']}", headers=auth_headers(a4_clinic["advanced"]))
    assert got.status_code == 200, got.text


@pytest.mark.usefixtures("filled_reserved_list")
def test_other_option_counts_do_not_change(api, db_session, a4_clinic):
    """A non-reserved typed token and a keyed tag keep their counts beside a reserved one."""
    reserved = _reserved(vocabulary.TOKEN_KINDS)[0].canonical
    first, second = a4_clinic["office_ids"][:2]
    api.patch(f"/offices/{second}", json={"subspecialty": PT}, headers=auth_headers(a4_clinic["advanced"]))
    # Typed text that is not on the list cannot be saved by the API; put it in the cell the way old data holds it.
    db_session.get(Office, first).subspecialty = f"Zzyzx Old Typed Word, {reserved}"
    db_session.commit()
    options = _tag_options(api, a4_clinic["advanced"])
    assert reserved not in options
    assert options["Zzyzx Old Typed Word"]["count"] == 1
    assert options[PT]["count"] == 1
