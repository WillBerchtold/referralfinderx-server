from .conftest import auth_headers


def test_requires_auth(client):
    assert client.get("/saved-filters").status_code == 401


def test_list_starts_empty(client, seeded):
    resp = client.get("/saved-filters", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json() == []


def test_create_and_list(client, seeded):
    resp = client.post(
        "/saved-filters",
        json={"name": "Pedi BH NFP Medicaid", "filters": {"pedi_only": True, "insurances": ["NFP Medicaid"]}},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "Pedi BH NFP Medicaid"
    assert body["filters"]["pedi_only"] is True

    listed = client.get("/saved-filters", headers=auth_headers("staff@example.org")).json()
    assert len(listed) == 1
    assert listed[0]["name"] == "Pedi BH NFP Medicaid"


def test_saving_same_name_updates_in_place(client, seeded):
    headers = auth_headers("staff@example.org")
    client.post("/saved-filters", json={"name": "My Filter", "filters": {"pedi_only": True}}, headers=headers)
    resp = client.post("/saved-filters", json={"name": "my filter", "filters": {"spanish": True}}, headers=headers)
    assert resp.status_code == 201
    listed = client.get("/saved-filters", headers=headers).json()
    assert len(listed) == 1
    assert listed[0]["filters"] == {"spanish": True}


def test_cap_at_ten_requires_deleting_one(client, seeded):
    headers = auth_headers("staff@example.org")
    for i in range(10):
        resp = client.post("/saved-filters", json={"name": f"Filter {i}", "filters": {}}, headers=headers)
        assert resp.status_code == 201

    over_cap = client.post("/saved-filters", json={"name": "Filter 10", "filters": {}}, headers=headers)
    assert over_cap.status_code == 409

    first_id = client.get("/saved-filters", headers=headers).json()[0]["id"]
    assert client.delete(f"/saved-filters/{first_id}", headers=headers).status_code == 204

    resp = client.post("/saved-filters", json={"name": "Filter 10", "filters": {}}, headers=headers)
    assert resp.status_code == 201


def test_cannot_delete_another_users_saved_filter(client, seeded):
    resp = client.post(
        "/saved-filters", json={"name": "Staff Only", "filters": {}}, headers=auth_headers("staff@example.org"),
    )
    saved_id = resp.json()["id"]

    resp = client.delete(f"/saved-filters/{saved_id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 404

    listed = client.get("/saved-filters", headers=auth_headers("staff@example.org")).json()
    assert len(listed) == 1


def test_rename_leaves_the_definition_alone(client, seeded):
    """The old flow could only "rename" by re-POSTing the name, which overwrote
    what the filter matched as a side effect."""
    headers = auth_headers("staff@example.org")
    saved = client.post("/saved-filters", json={"name": "Pedi BH", "filters": {"pedi_only": True}},
                         headers=headers).json()

    resp = client.patch(f"/saved-filters/{saved['id']}", json={"name": "Pedi Behavioral Health"}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["name"] == "Pedi Behavioral Health"
    assert resp.json()["filters"] == {"pedi_only": True}


def test_redefine_leaves_the_name_alone(client, seeded):
    headers = auth_headers("staff@example.org")
    saved = client.post("/saved-filters", json={"name": "Pedi BH", "filters": {"pedi_only": True}},
                         headers=headers).json()

    resp = client.patch(f"/saved-filters/{saved['id']}",
                        json={"filters": {"pedi_only": True, "spanish": True}}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["name"] == "Pedi BH"
    assert resp.json()["filters"] == {"pedi_only": True, "spanish": True}


def test_rename_onto_an_existing_name_is_refused(client, seeded):
    headers = auth_headers("staff@example.org")
    client.post("/saved-filters", json={"name": "Pedi BH", "filters": {}}, headers=headers)
    second = client.post("/saved-filters", json={"name": "Spanish", "filters": {}}, headers=headers).json()

    # Would otherwise violate uq_saved_filter_user_name and surface as a 500.
    resp = client.patch(f"/saved-filters/{second['id']}", json={"name": "pedi bh"}, headers=headers)
    assert resp.status_code == 409

    # Renaming a filter to what it already is stays fine.
    assert client.patch(f"/saved-filters/{second['id']}", json={"name": "Spanish"},
                         headers=headers).status_code == 200


def test_rename_to_blank_is_refused(client, seeded):
    headers = auth_headers("staff@example.org")
    saved = client.post("/saved-filters", json={"name": "Pedi BH", "filters": {}}, headers=headers).json()
    assert client.patch(f"/saved-filters/{saved['id']}", json={"name": "  "}, headers=headers).status_code == 400


def test_cannot_patch_another_users_saved_filter(client, seeded):
    saved = client.post("/saved-filters", json={"name": "Staff Only", "filters": {}},
                         headers=auth_headers("staff@example.org")).json()

    resp = client.patch(f"/saved-filters/{saved['id']}", json={"name": "Taken Over"},
                        headers=auth_headers("owner@example.org"))
    assert resp.status_code == 404

    listed = client.get("/saved-filters", headers=auth_headers("staff@example.org")).json()
    assert listed[0]["name"] == "Staff Only"


def test_saved_filters_are_scoped_per_user(client, seeded):
    client.post("/saved-filters", json={"name": "Staff Preset", "filters": {}}, headers=auth_headers("staff@example.org"))
    owner_list = client.get("/saved-filters", headers=auth_headers("owner@example.org")).json()
    assert owner_list == []
