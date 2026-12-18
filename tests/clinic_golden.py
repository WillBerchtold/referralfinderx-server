"""The clinic-unchanged proof: what a clinic that has no specialty links, groups or
places sees must not change when those features exist.

A synthetic, clinic-shaped organization -- made-up names only, never a real
health center -- shaped like such a clinic: offices with typed specialty
text (one blank), comma-joined subspecialty tokens, towns and regions,
insurance statuses, a closed office, a catalog that includes reserved names
(Family Medicine, Pediatrics) the clinic typed itself, one person with no
citations, and no groups, places, practices, specialty links or aliases.

`capture()` sends every search and facet read the clinic's screens make and
records status, the count headers and the exact response bytes.
`tests/fixtures/clinic_golden.json` holds that capture made by the code
before those features existed (run with this module copied in -- see `main()`); `tests/test_clinic_without_links_unchanged.py`
runs the same capture on the current code and requires byte equality.

Every timestamp is fixed, so nothing in a body depends on when it runs.
Only models that existed before those features are used here.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

FIXED = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
VERIFIED = datetime(2026, 9, 15, 9, 30, tzinfo=timezone.utc)

CLINIC_NAME = "Synthetic Valley Community Health"


def build_clinic(db) -> dict:
    """The clinic, committed. Returns its rows keyed for readability."""
    from app.models import (
        InsurancePlan,
        LocationMapping,
        Office,
        OfficeInsuranceStatus,
        OfficeProvider,
        OfficeSubspecialty,
        Organization,
        Provider,
        Role,
        Specialty,
        Status,
        Subspecialty,
        User,
    )

    org = Organization(name=CLINIC_NAME, slug="synthetic-valley-chc", created_at=FIXED)
    db.add(org)
    db.flush()
    users = {}
    for role, name in ((Role.staff, "valley_basic"), (Role.steward, "valley_advanced"), (Role.owner, "valley_master")):
        u = User(org_id=org.id, username=name, email=f"{name}@example.org", auth_email=f"{name}@example.org",
                 role=role, created_at=FIXED)
        db.add(u)
        users[role.value] = u
    db.flush()

    specialties = {}
    for i, name in enumerate(("Behavioral Health", "Cardiology", "Family Medicine", "Pediatrics",
                              "Physical Therapy", "Podiatry", "Speech Therapy")):
        s = Specialty(org_id=org.id, name=name, sort_order=i, created_at=FIXED)
        db.add(s)
        specialties[name] = s
    db.flush()
    sub_sleep = Subspecialty(org_id=org.id, name="Sleep Medicine", specialty_id=specialties["Cardiology"].id,
                             created_at=FIXED)
    sub_anx = Subspecialty(org_id=org.id, name="Anxiety", specialty_id=specialties["Behavioral Health"].id,
                           created_at=FIXED)
    db.add_all([sub_sleep, sub_anx])
    db.flush()

    ashcombe = InsurancePlan(org_id=org.id, name="Ashcombe Health")
    nfp = InsurancePlan(org_id=org.id, name="NFP Medicaid")
    db.add_all([ashcombe, nfp])
    db.add(LocationMapping(org_id=org.id, town="Valleytown", region="Valley County"))
    db.add(LocationMapping(org_id=org.id, town="Riverton", region="Valley County"))
    db.flush()

    def office(name, specialty, *, sub="", location="Valleytown", region="Valley County", closed=False,
               new=Status.accepted, pedi=Status.unknown, spanish=Status.unknown, verified=None, sid=True):
        o = Office(
            org_id=org.id, provider_name=name, specialty=specialty, subspecialty=sub, location=location,
            region=region, phone="262-555-0100", fax="262-555-0199", new_patients=new, pedi=pedi,
            spanish=spanish, is_closed=closed, verified_at=verified, created_at=FIXED, updated_at=FIXED,
            specialty_id=(specialties[specialty].id if sid and specialty in specialties else None),
        )
        db.add(o)
        return o

    offices = {
        "cardio_north": office("Valley Heart North", "Cardiology", sub="Sleep Medicine", verified=VERIFIED),
        "cardio_south": office("Valley Heart South", "cardiology", location="Riverton"),
        "family": office("Valley Family Practice", "Family Medicine", pedi=Status.accepted),
        "peds": office("Valley Children's Clinic", "Pediatrics", spanish=Status.accepted),
        "bh": office("Valley Counseling Center", "Behavioral Health", sub="Anxiety, Depression"),
        "pt": office("Valley Rehab", "PT", sub="Speech"),
        "podiatry": office("Valley Foot Care", "Podiatry", new=Status.unknown),
        "blank": office("Valley Walk-in Desk", "", sub="Physical Therapy"),
        "closed": office("Valley Heart Old Site", "Cardiology", closed=True),
        "typed_only": office("Valley Sports Medicine", "Sports Medicine", sid=False),
    }
    db.flush()
    db.add(OfficeSubspecialty(office_id=offices["cardio_north"].id, subspecialty_id=sub_sleep.id))
    db.add(OfficeSubspecialty(office_id=offices["bh"].id, subspecialty_id=sub_anx.id))
    db.add(OfficeInsuranceStatus(office_id=offices["cardio_north"].id, plan_id=ashcombe.id, status=Status.accepted))
    db.add(OfficeInsuranceStatus(office_id=offices["family"].id, plan_id=nfp.id, status=Status.declined))
    db.add(OfficeInsuranceStatus(office_id=offices["peds"].id, plan_id=nfp.id, status=Status.accepted))

    person = Provider(org_id=org.id, full_name="Dana Smith, NP", first_name="Dana", last_name="Smith",
                      credentials="NP", specialty_id=None)
    db.add(person)
    db.flush()
    db.add(OfficeProvider(org_id=org.id, office_id=offices["family"].id, provider_id=person.id))
    db.commit()
    return {"org": org, "users": users, "specialties": specialties, "offices": offices, "person": person}


def requests_for(data: dict) -> list[tuple[str, str, str]]:
    """(key, role, url) -- every search and facet read, as the clinic's
    screens send them."""
    o = data["offices"]
    person = data["person"]
    reads = [
        ("search-all", "staff", "/directory/search"),
        ("search-cardiology", "staff", "/directory/search?specialty=Cardiology"),
        ("search-pt-alias", "staff", "/directory/search?specialty=PT"),
        ("search-physical-therapy", "staff", "/directory/search?specialty=Physical%20Therapy"),
        ("search-family-medicine", "staff", "/directory/search?specialty=Family%20Medicine"),
        ("search-pediatrics", "staff", "/directory/search?specialty=Pediatrics"),
        ("search-behavioral", "staff", "/directory/search?specialty=Behavioral%20Health"),
        ("search-unknown", "staff", "/directory/search?specialty=Dermatology"),
        ("search-name", "staff", "/directory/search?name=heart"),
        ("search-name-field", "staff", "/directory/search?name=valley&search_field=provider_name"),
        ("search-person", "staff", "/directory/search?name=Smith&search_field=person"),
        ("search-town", "staff", "/directory/search?locations=Riverton"),
        ("search-region", "staff", "/directory/search?locations=Valley%20County&specialty=Cardiology"),
        ("search-closed", "staff", "/directory/search?include_closed=true&specialty=Cardiology"),
        ("search-page", "staff", "/directory/search?limit=3&offset=2"),
        ("search-insurance", "staff", "/directory/search?insurances=Ashcombe Health"),
        ("layers-cardiology", "staff", "/directory/layer-matches?specialty=Cardiology"),
        ("offices-all", "staff", "/offices"),
        ("offices-cardiology", "staff", "/offices?specialty=Cardiology"),
        ("offices-pt", "staff", "/offices?specialty=PT"),
        ("offices-name", "staff", "/offices?name=valley"),
        ("offices-family", "staff", "/offices?specialty=Family%20Medicine"),
        ("groups-all", "staff", "/offices/groups"),
        ("groups-cardiology", "staff", "/offices/groups?specialty=Cardiology"),
        ("specialties", "staff", "/specialties"),
        ("subspecialties", "staff", "/subspecialties"),
        ("affected-cardiology", "steward", "/specialties/Cardiology/affected"),
        ("affected-family", "steward", "/specialties/Family%20Medicine/affected"),
        ("person", "staff", f"/directory/people/{person.id}"),
        ("office-directory", "staff", f"/directory/offices/{o['family'].id}"),
        ("office-one", "staff", f"/offices/{o['cardio_north'].id}"),
    ]
    return reads


COUNT_HEADERS = ("x-total-count", "x-total-site-count")


def capture(db, data: dict) -> dict:
    """{key: {"status", "headers", "body"}} for every read, on the app in
    this checkout (dev-mode sign-in, the session's database)."""
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.main import app

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    out = {}
    try:
        with TestClient(app) as client:
            for key, role, url in requests_for(data):
                email = data["users"][role].email
                resp = client.get(url, headers={"X-Dev-User-Email": email})
                out[key] = {
                    "url": url,
                    "status": resp.status_code,
                    "headers": {h: resp.headers.get(h) for h in COUNT_HEADERS if resp.headers.get(h) is not None},
                    "body": resp.text,
                }
            out.update(_capture_edits(client, db, data))
            out.update(_capture_accounts(client, data))
    finally:
        app.dependency_overrides.clear()
    return out


# Written on every edit by the server clock; the only values the edit section
# blanks before comparing (the reads above are compared untouched).
CLOCK_KEYS = ("created_at", "updated_at")


def _without_clock(text: str) -> str:
    def walk(node):
        if isinstance(node, dict):
            return {k: ("<clock>" if k in CLOCK_KEYS and v is not None else walk(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    try:
        return json.dumps(walk(json.loads(text)), sort_keys=True)
    except ValueError:
        return text


def _capture_edits(client, db, data: dict) -> dict:
    """The clinic's own specialty edits -- a direct edit, a new office and an
    approved change request -- then what search, the facet list and the
    database's `offices.specialty_id` show afterwards. A clinic
    without specialty links keeps the narrow behavior exactly: the edit
    does not rewrite `specialty_id`."""
    from app.models import Office

    o = data["offices"]
    steward = {"X-Dev-User-Email": data["users"]["steward"].email}
    staff = {"X-Dev-User-Email": data["users"]["staff"].email}
    out = {}

    def keep(key, method, url, resp, body=True):
        out[key] = {"url": f"{method} {url}", "status": resp.status_code, "headers": {},
                    "body": _without_clock(resp.text) if body else ""}

    url = f"/offices/{o['cardio_south'].id}"
    keep("edit-direct", "PATCH", url, client.patch(url, json={"specialty": "Podiatry"}, headers=steward))
    keep("edit-create", "POST", "/offices", client.post(
        "/offices", json={"provider_name": "Valley New Heart Site", "specialty": "Cardiology",
                          "location": "Valleytown"}, headers=steward))
    submitted = client.post("/change-requests", json={
        "change_type": "update", "office_id": o["podiatry"].id, "payload": {"specialty": "Behavioral Health"}},
        headers=staff)
    keep("edit-request-submit", "POST", "/change-requests", submitted, body=False)
    if submitted.status_code == 201:
        rid = submitted.json()["id"]
        keep("edit-request-approve", "POST", "/change-requests/<id>/approve",
             client.post(f"/change-requests/{rid}/approve", json={}, headers=steward), body=False)
    for key, url in (("after-search-podiatry", "/directory/search?specialty=Podiatry"),
                     ("after-search-cardiology", "/directory/search?specialty=Cardiology"),
                     ("after-search-behavioral", "/directory/search?specialty=Behavioral%20Health"),
                     ("after-specialties", "/specialties"),
                     ("after-offices-cardiology", "/offices?specialty=Cardiology")):
        keep(key, "GET", url, client.get(url, headers=staff))
    db.expire_all()
    ids = {name: sid for name, sid in db.query(Office.provider_name, Office.specialty_id)
           .filter(Office.org_id == data["org"].id).order_by(Office.id).all()}
    out["after-db-specialty-ids"] = {"url": "offices.specialty_id", "status": 200, "headers": {},
                                     "body": json.dumps(ids, sort_keys=True)}
    return out


# Random or server-clock values in an account answer; blanked before comparing.
ACCOUNT_RANDOM_KEYS = ("id", "created_at", "temporary_password", "last_seen_at", "updated_at")


def _without_account_randoms(text: str) -> str:
    def walk(node):
        if isinstance(node, dict):
            return {k: ("<random>" if k in ACCOUNT_RANDOM_KEYS and v is not None else walk(v))
                    for k, v in node.items()}
        if isinstance(node, list):
            # The fixture's accounts share one created_at, so the roster's
            # order among them is the random ids' -- compared by username.
            return sorted((walk(v) for v in node), key=lambda v: str(v.get("username")) if isinstance(v, dict) else "")
        return node
    try:
        return json.dumps(walk(json.loads(text)), sort_keys=True)
    except ValueError:
        return text


def _capture_accounts(client, data: dict) -> dict:
    """POST /users: the clinic's Master lists the
    team, adds a person (password and link provisioning), and lists again.
    Ids, clocks and the generated password are blanked; everything else
    must match the earlier capture byte for byte."""
    master = {"X-Dev-User-Email": data["users"]["owner"].email}
    out = {}

    def keep(key, method, url, resp):
        out[key] = {"url": f"{method} {url}", "status": resp.status_code, "headers": {},
                    "body": _without_account_randoms(resp.text)}

    keep("accounts-list", "GET", "/users", client.get("/users", headers=master))
    keep("accounts-create-password", "POST", "/users", client.post(
        "/users", json={"username": "valley_new_basic", "display_name": "Valley New", "role": "staff"},
        headers=master))
    keep("accounts-create-link", "POST", "/users", client.post(
        "/users", json={"username": "valley_new_master", "role": "owner", "provisioning": "link"},
        headers=master))
    keep("accounts-create-duplicate", "POST", "/users", client.post(
        "/users", json={"username": "valley_basic", "role": "staff"}, headers=master))
    keep("accounts-create-by-advanced", "POST", "/users", client.post(
        "/users", json={"username": "valley_nope", "role": "staff"},
        headers={"X-Dev-User-Email": data["users"]["steward"].email}))
    keep("accounts-list-after", "GET", "/users", client.get("/users", headers=master))
    return out


def make_session(path: str):
    """A SQLite session on `path` with foreign keys on, its schema created
    table by table and each table's indexes in NAME order. `create_all`
    creates them in set order (hash and memory dependent), and SQLite breaks
    a tie between equal-cost indexes by creation order -- so the row order of
    an unordered query (e.g. GET /specialties/{value}/affected) would differ
    between two runs of the same code. Fixed here, both runs read alike."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.schema import CreateTable

    from app import models  # noqa: F401 -- registers every table on Base
    from app.db import Base

    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _fks(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            conn.execute(CreateTable(table))
            for index in sorted(table.indexes, key=lambda i: i.name or ""):
                index.create(conn)
    return sessionmaker(bind=engine)()


def main(argv: list[str]) -> int:
    """`python tests/clinic_golden.py <out.json>` from the repository
    root: builds the clinic in a throwaway SQLite file and writes the
    capture. Run once on the earlier code to make the golden file."""
    os.environ["AUTH_DEV_MODE"] = "1"
    os.environ["APP_ENV"] = "development"
    os.environ["RATE_LIMIT_DISABLED"] = "1"
    os.environ.pop("SUPABASE_JWT_SECRET", None)
    os.environ.pop("SUPABASE_URL", None)
    import tempfile

    tmp = tempfile.mkdtemp(prefix="rfx_hl_golden_")
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp}/boot.db"
    sys.path.insert(0, os.getcwd())
    db = make_session(f"{tmp}/golden.db")
    data = build_clinic(db)
    result = capture(db, data)
    Path(argv[1]).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {len(result)} reads to {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
