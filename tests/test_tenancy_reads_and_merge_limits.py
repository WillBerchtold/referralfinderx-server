"""Regression tests for tenancy on reads, contact-email claims and merge
limits: defense-in-depth reads of a stored office id, a contact email that may
not claim another account's address, and a bounded merge source list. The
route-level cases for office ids in a change-request body live in
tests/test_tenant_isolation.py beside the rest of the tenant walk.
"""
import pytest

from app import phi_sweep
from app.models import ChangeRequest, Snapshot, User
from app.routers import forgot_password

from .conftest import MARKER_B, auth_headers

A_STAFF = auth_headers("staff@example.org")
B_LITE = auth_headers("lite@second-tenant.example.org")
STEWARD = auth_headers("steward@example.org")


# ─── defense in depth: a stored row naming another clinic's office ───────────
#
# Submit refuses such an id, but older rows (or rows written by anything else)
# can still hold one: `change_requests.office_id` is a plain FK with no
# organization part. Every read of an office through a request must treat it
# as no office.

@pytest.fixture()
def legacy(db_session, tenant_pair):
    """A Pending `add_office` request of clinic A that names clinic B's office."""
    a, b = tenant_pair["a"], tenant_pair["b"]
    cr = ChangeRequest(org_id=a["org"].id, submitted_by=a["users"]["staff"].id, change_type="add_office",
                       office_id=b["office"].id, status="Pending",
                       payload={"provider_name": "Probe Office", "phone": "262-555-0111"})
    db_session.add(cr)
    db_session.flush()
    return {"a": a, "b": b, "cr": cr}


def test_the_phi_sweep_notice_never_names_another_clinics_office(db_session, legacy):
    office_id, name = phi_sweep._office_name_for(db_session, legacy["cr"])
    assert office_id is None
    assert name == "Probe Office"


# ─── a contact email may not claim another account's address ─────────────────

NOT_USABLE = "That email address cannot be used for this account"


@pytest.fixture()
def victim(db_session, tenant_pair):
    """Clinic A's Basic user signs in with staff@example.org and has a different contact email -- the legacy
    shape a cross-account claim needs."""
    user = tenant_pair["a"]["users"]["staff"]
    user.email = "staff.contact@example.org"
    db_session.commit()
    return user


def _email_of(db_session, user: User) -> str | None:
    db_session.expire_all()
    return db_session.get(User, user.id).email


def test_patch_me_refuses_another_accounts_sign_in_address(client, db_session, tenant_pair, victim):
    b_lite = tenant_pair["b"]["users"]["lite"]
    resp = client.patch("/me", json={"email": "Staff@Example.org"}, headers=B_LITE)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == NOT_USABLE
    assert _email_of(db_session, b_lite) == "lite@second-tenant.example.org"


def test_patch_me_answers_a_taken_contact_email_the_same_neutral_way(client, db_session, tenant_pair, victim):
    """Not a 409, which would be a cross-tenant "is this address registered?" oracle. The same answer as an
    address that is not an address at all."""
    taken = client.patch("/me", json={"email": "staff.contact@example.org"}, headers=B_LITE)
    malformed = client.patch("/me", json={"email": "not-an-email"}, headers=B_LITE)
    assert taken.status_code == 422, taken.text
    assert malformed.status_code == 422, malformed.text
    assert taken.json() == malformed.json() == {"detail": NOT_USABLE}


@pytest.mark.parametrize("bad", ["not-an-email", "a@b", "two@@example.org", "sp ace@example.org", "@example.org"])
def test_patch_me_refuses_an_address_of_the_wrong_shape(client, tenant_pair, bad):
    resp = client.patch("/me", json={"email": bad}, headers=B_LITE)
    assert resp.status_code == 422, resp.text


def test_patch_me_still_takes_a_fresh_address_and_ones_own_sign_in_address(client, db_session, tenant_pair):
    b_lite = tenant_pair["b"]["users"]["lite"]
    fresh = client.patch("/me", json={"email": "New.Lite@Second-Tenant.example.org"}, headers=B_LITE)
    assert fresh.status_code == 200, fresh.text
    assert _email_of(db_session, b_lite) == "new.lite@second-tenant.example.org"
    # Back to the account's own sign-in address: that row is the caller's own, not "another row". (Dev sign-in
    # finds the account by its contact email, so the header follows the change.)
    own = client.patch("/me", json={"email": "lite@second-tenant.example.org"},
                       headers=auth_headers("new.lite@second-tenant.example.org"))
    assert own.status_code == 200, own.text
    assert _email_of(db_session, b_lite) == "lite@second-tenant.example.org"
    # Resending the same value is no change, even in another case.
    assert client.patch("/me", json={"email": "LITE@second-tenant.example.org"}, headers=B_LITE).status_code == 200


def test_sign_in_address_prefers_the_account_that_signs_in_with_the_address(client, db_session, tenant_pair,
                                                                            victim):
    """An older row: clinic B's account holds A's sign-in address as its contact email. The address must not
    resolve to B's sign-in address, which would redirect A's sign-in."""
    b_lite = tenant_pair["b"]["users"]["lite"]
    b_lite.email = "staff@example.org"
    db_session.commit()
    resp = client.post("/sign-in-address", json={"identifier": "staff@example.org"})
    assert resp.status_code == 200
    assert resp.json() == {"sign_in": None}
    # The designed path still works: A's own contact email resolves to A's sign-in address.
    own = client.post("/sign-in-address", json={"identifier": "staff.contact@example.org"})
    assert own.json() == {"sign_in": "staff@example.org"}


def test_forgot_password_finds_the_account_that_signs_in_with_the_address(db_session, tenant_pair, victim):
    b_lite = tenant_pair["b"]["users"]["lite"]
    b_lite.email = "staff@example.org"
    db_session.commit()
    found = forgot_password._find_account(db_session, "staff@example.org")
    assert found is not None and found.id == victim.id
    # A contact email that no account signs in with still finds its account.
    assert forgot_password._find_account(db_session, "staff.contact@example.org").id == victim.id


# ─── a merge's source list is bounded ────────────────────────────────────────

def _last_description(db_session) -> str:
    db_session.expire_all()
    snap = db_session.query(Snapshot).order_by(Snapshot.id.desc()).first()
    assert snap is not None, "a snapshot was expected"
    return snap.description


@pytest.mark.parametrize("kind", ["specialties", "subspecialties"])
def test_a_merge_of_more_than_fifty_sources_is_refused(client, seeded, db_session, kind):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Echo"
    db_session.commit()
    source = "Cardiology" if kind == "specialties" else "Echo"
    resp = client.post(f"/{kind}/merge", json={"source_values": [source] * 51, "target_value": "Sleep Medicine"},
                       headers=STEWARD)
    assert resp.status_code == 422, resp.text
    assert db_session.query(Snapshot).count() == 0


@pytest.mark.parametrize("kind", ["specialties", "subspecialties"])
def test_a_merge_source_longer_than_a_name_is_refused(client, seeded, kind):
    resp = client.post(f"/{kind}/merge", json={"source_values": ["x" * 201], "target_value": "Sleep Medicine"},
                       headers=STEWARD)
    assert resp.status_code == 422, resp.text


def test_a_repeated_specialty_source_is_merged_once(client, seeded, db_session):
    resp = client.post("/specialties/merge", json={"source_values": ["Cardiology"] * 50,
                                                   "target_value": "Sleep Medicine"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 2
    assert _last_description(db_session) == "['Cardiology'] -> 'Sleep Medicine'"


def test_a_repeated_subspecialty_source_is_merged_once(client, seeded, db_session):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Lipids, Echo"
    db_session.commit()
    resp = client.post("/subspecialties/merge", json={"source_values": ["Echo", "Echo", "Echo"],
                                                      "target_value": "Breast Surgery"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 1
    assert _last_description(db_session) == "['Echo'] -> 'Breast Surgery'"


def test_a_specialty_target_named_among_the_sources_is_not_merged_into_itself(client, seeded, db_session):
    """The merge dialog sends the target among the sources; it is dropped from the work, not refused, and the
    count of offices now carrying the target is the same as before."""
    seeded["offices"]["cardio_cranston"].specialty = "Cardio"
    db_session.commit()
    resp = client.post("/specialties/merge", json={"source_values": ["Cardiology", "Cardio", "Cardiology"],
                                                   "target_value": "Cardiology"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 2
    assert _last_description(db_session) == "['Cardio'] -> 'Cardiology'"


def test_a_subspecialty_target_named_among_the_sources_is_not_merged_into_itself(client, seeded, db_session):
    seeded["offices"]["cardio_pdvc"].subspecialty = "Lipids, Echo"
    db_session.commit()
    resp = client.post("/subspecialties/merge", json={"source_values": ["Echo", "Breast Surgery"],
                                                      "target_value": "Breast Surgery"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert _last_description(db_session) == "['Echo'] -> 'Breast Surgery'"


def test_a_subspecialty_target_named_among_the_sources_still_normalizes_its_own_case_variants(
        client, seeded, db_session):
    # Dropping the target from the sources must not stop the merge rewriting (and counting) the offices that
    # hold the target in another case.
    seeded["offices"]["cardio_pdvc"].subspecialty = "Lipids, Echo"
    seeded["offices"]["cardio_cranston"].subspecialty = "breast surgery"
    db_session.commit()
    resp = client.post("/subspecialties/merge", json={"source_values": ["Echo", "Breast Surgery"],
                                                      "target_value": "Breast Surgery"}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    # One per source per office it rewrites, so the office rewritten from Echo and then to the target's
    # spelling counts twice.
    assert resp.json()["affected"] == 3
    db_session.expire_all()
    assert seeded["offices"]["cardio_pdvc"].subspecialty == "Lipids, Breast Surgery"
    assert seeded["offices"]["cardio_cranston"].subspecialty == "Breast Surgery"
