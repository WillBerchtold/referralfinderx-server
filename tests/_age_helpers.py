"""Shared builders for the age-range tests. Every name here is synthetic --
never a real health center."""
from datetime import datetime, timezone

from app.models import AgeRange, Office, OfficeProvider, Provider, Status, Tag

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
OWNER = auth_headers("owner@example.org")
LITE = auth_headers("lite@example.org")

# The tier-matrix queries, as the API's two parameters.
CHILD = {"age_from_months": "0", "age_under_months": "216"}
ADULT = {"age_from_months": "216"}
AGE7 = {"age_from_months": "84", "age_under_months": "96"}
AGE2 = {"age_from_months": "24", "age_under_months": "36"}
AGE3 = {"age_from_months": "36", "age_under_months": "48"}
AGE18 = {"age_from_months": "216", "age_under_months": "228"}
AGE90 = {"age_from_months": "1080"}

CODES = {
    "match": "M", "likely": "L", "partial": "P", "via_clinician": "V",
    "clinician_conflict": "C", "not_recorded": "N", "marked_not_pediatric": "X",
}

STAMP = "2026-09-20T00:00:00+00:00"


def office(db, org, name, pedi=Status.unknown, specialty="Cardiology", touched=None, **kw):
    o = Office(org_id=org.id, provider_name=name, specialty=specialty, pedi=pedi, **kw)
    if touched:
        o.touched_fields = {k: STAMP for k in touched}
    db.add(o)
    db.flush()
    return o


def tag(db, org, name, tag_type="service"):
    t = Tag(org_id=org.id, tag_type=tag_type, name=name)
    db.add(t)
    db.flush()
    return t


def rng(db, subject, m, u, tag_id=None, origin="", source_url=""):
    kwargs = {"office_id": subject.id} if isinstance(subject, Office) else {"provider_id": subject.id}
    r = AgeRange(org_id=subject.org_id, min_age_months=m, under_age_months=u, tag_id=tag_id,
                 origin=origin, source_url=source_url,
                 source_class="official-site" if source_url else "", **kwargs)
    db.add(r)
    db.flush()
    return r


def person(db, org, name, touched_ages=False):
    p = Provider(org_id=org.id, full_name=name)
    if touched_ages:
        p.touched_fields = {"age_ranges": STAMP}
    db.add(p)
    db.flush()
    return p


def link(db, o, p):
    db.add(OfficeProvider(org_id=o.org_id, office_id=o.id, provider_id=p.id))
    db.flush()


def listing(client, params, headers=STAFF, show_unknown=True, path="/offices"):
    q = {"limit": "1000", "show_unknown": "true" if show_unknown else "false", **params}
    r = client.get(path, params=q, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def tiers(client, params, show_unknown=True):
    """{office id: code} for every office the listing shows; absent means hidden."""
    return {o["id"]: CODES[o["age_match"]] for o in listing(client, params, show_unknown=show_unknown)}


def code(client, params, office_id, show_unknown=True):
    return tiers(client, params, show_unknown).get(office_id, "H")


def forge(db, sql, params=()):
    """A raw insert with the foreign-key pragma off -- only for the cross-tenant
    tests, which need a row the database itself would refuse, to prove the
    query's own org filter (not the key) is what keeps it out. Commits the
    session first (SQLite takes the pragma only outside a transaction, and a
    second connection would otherwise wait on the session's write lock)."""
    db.commit()
    raw = db.get_bind().raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute(sql, params)
        raw.commit()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
    finally:
        raw.close()
    db.expire_all()
