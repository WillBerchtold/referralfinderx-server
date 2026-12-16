"""What a Lite account can and cannot reach.

Lite exists so front-line staff can be handed the directory without the
back-office workflow around it. The interesting failure mode is not "the check
is missing" -- it is the two asymmetric ways this goes wrong:

- **Too open**: an endpoint left on bare `get_current_user` still lets Lite
  submit change requests or write notes. Every such endpoint is named below.
- **Too closed**: `require_role(Role.staff)` used to be a no-op, because staff
  was the floor. Adding a role beneath it turned five filter-option endpoints
  into real checks, which would have handed Lite users a Search page with empty
  dropdowns and no error. Those are named below too, and they matter more,
  because nothing about that failure looks like a permissions problem.
"""
from .conftest import auth_headers

LITE = auth_headers("lite@example.org")


# --- What Lite must be able to do --------------------------------------------

def test_lite_can_search_offices(client, seeded):
    resp = client.get("/offices", headers=LITE)
    assert resp.status_code == 200
    assert len(resp.json()) == 2


def test_lite_can_open_a_provider_record(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.get(f"/offices/{office_id}", headers=LITE)
    assert resp.status_code == 200
    # The fields the Copy action puts on the clipboard.
    assert resp.json()["provider_name"] == "Dunholt Cardiology"
    assert "phone" in resp.json()
    assert "insurance" in resp.json()


def test_lite_can_load_every_search_filter_option(client, seeded):
    """The regression this whole file exists for.

    These five were `require_role(Role.staff)` back when staff was the floor, so
    the check never fired. A Lite user hitting a 403 here would see a search form
    with empty selects -- no error, no explanation, and nothing that reads as a
    permissions problem to whoever they report it to.
    """
    for path in (
        "/specialties",
        "/subspecialties",
        "/catalog/insurance-plans",
        "/catalog/custom-columns",
        "/catalog/locations",
    ):
        assert client.get(path, headers=LITE).status_code == 200, path


def test_lite_can_use_saved_filters(client, seeded):
    created = client.post("/saved-filters", json={"name": "Pedi BH", "filters": {"pedi_only": True}}, headers=LITE)
    assert created.status_code == 201
    saved_id = created.json()["id"]

    assert client.get("/saved-filters", headers=LITE).status_code == 200
    assert client.patch(f"/saved-filters/{saved_id}", json={"name": "Pedi"}, headers=LITE).status_code == 200
    assert client.delete(f"/saved-filters/{saved_id}", headers=LITE).status_code == 204


def test_lite_can_read_and_update_their_own_profile(client, seeded):
    assert client.get("/me", headers=LITE).json()["role"] == "lite"
    assert client.patch("/me", json={"display_name": "Front Desk"}, headers=LITE).status_code == 200


# --- What Lite must not be able to do ----------------------------------------

def test_lite_cannot_touch_notes(client, seeded):
    """Gated at the router, not just hidden in the UI. Notes take free text,
    which is where PHI enters this system."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.get("/notes", headers=LITE).status_code == 403
    assert client.get(f"/notes/{office_id}", headers=LITE).status_code == 403
    assert client.post(f"/notes/{office_id}", json={"text": "note"}, headers=LITE).status_code == 403
    assert client.patch("/notes/item/1", json={"text": "note"}, headers=LITE).status_code == 403
    assert client.delete("/notes/item/1", headers=LITE).status_code == 403


def test_lite_cannot_submit_or_view_change_requests(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0108"},
    }, headers=LITE).status_code == 403
    assert client.get("/change-requests/mine", headers=LITE).status_code == 403
    assert client.get("/change-requests", headers=LITE).status_code == 403


def test_lite_cannot_add_or_edit_an_office(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.post("/offices", json={"provider_name": "New Clinic"}, headers=LITE).status_code == 403
    assert client.patch(f"/offices/{office_id}", json={"phone": "262-555-0108"}, headers=LITE).status_code == 403


def test_lite_cannot_mark_a_record_verified(client, seeded):
    """verified_at is a claim the whole directory trusts, stamped with a name.
    Reading the directory to a patient is not a position to make it from."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    assert client.post(f"/offices/{office_id}/verify", headers=LITE).status_code == 403
    assert client.get(f"/offices/{office_id}", headers=LITE).json()["verified_at"] is None


def test_lite_cannot_reach_the_duplicate_probe(client, seeded):
    """Only the add/edit flows use it, and it is the app's most expensive
    endpoint, and its cost is bounded."""
    assert client.get("/offices/similar?name=Cardio", headers=LITE).status_code == 403


def test_lite_cannot_reach_steward_or_owner_surfaces(client, seeded):
    for path in ("/quality-report", "/snapshots", "/users", "/logs"):
        assert client.get(path, headers=LITE).status_code == 403, path


def test_lite_cannot_edit_the_catalog(client, seeded):
    assert client.post("/catalog/insurance-plans", json={"name": "New Plan"}, headers=LITE).status_code == 403


# --- Role management ----------------------------------------------------------

def test_owner_can_assign_the_lite_role(client, seeded):
    staff_id = seeded["users"]["staff"].id
    resp = client.patch(f"/users/{staff_id}", json={"role": "lite"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["role"] == "lite"


def test_creating_a_lite_user_works(client, seeded):
    resp = client.post("/users", json={"username": "frontdesk", "role": "lite"},
                        headers=auth_headers("owner@example.org"))
    assert resp.status_code == 201
    assert resp.json()["role"] == "lite"


def test_staff_keeps_everything_lite_loses(client, seeded):
    """Guards against the checks being set one rank too high -- every restriction
    above is meant to separate lite from staff, not to tighten staff."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    staff = auth_headers("staff@example.org")

    assert client.get("/notes", headers=staff).status_code == 200
    assert client.post(f"/notes/{office_id}", json={"text": "called them"}, headers=staff).status_code == 201
    assert client.get("/change-requests/mine", headers=staff).status_code == 200
    assert client.post(f"/offices/{office_id}/verify", headers=staff).status_code == 200
    assert client.get("/offices/similar?name=Cardio", headers=staff).status_code == 200
    assert client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0108"},
    }, headers=staff).status_code == 201
