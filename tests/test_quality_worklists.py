from app.models import Office, Organization

from .conftest import auth_headers


def test_worklists_classify_by_reason(client, seeded, db_session):
    """`seeded` gives both offices a location and insurance rows but no
    `town_id`, so they land in
    town_unmatched. Add one office of each other kind and check each lands in
    exactly the list its condition names."""
    org = seeded["org"]
    plan = next(iter(seeded["plans"].values()))

    blank_town = Office(org_id=org.id, provider_name="No Town Clinic", specialty="Cardiology", location="")
    no_insurance = Office(
        org_id=org.id, provider_name="Uninsured Clinic", specialty="Cardiology",
        location="Somewhereville",
    )
    closed_no_insurance = Office(
        org_id=org.id, provider_name="Closed No Insurance", specialty="Cardiology",
        location="Somewhereville", is_closed=True,
    )
    db_session.add_all([blank_town, no_insurance, closed_no_insurance])
    db_session.commit()

    resp = client.get("/quality/worklists", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    body = resp.json()

    no_town_ids = {row["office_id"] for row in body["no_town"]["items"]}
    town_unmatched_ids = {row["office_id"] for row in body["town_unmatched"]["items"]}
    no_insurance_ids = {row["office_id"] for row in body["no_insurance"]["items"]}

    assert blank_town.id in no_town_ids
    assert blank_town.id not in town_unmatched_ids

    # Both original seeded offices have a location but no town_id.
    assert {seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id} <= town_unmatched_ids

    assert no_insurance.id in no_insurance_ids
    # is_closed offices are out of scope for the insurance worklist.
    assert closed_no_insurance.id not in no_insurance_ids
    # The seeded offices carry insurance rows, so they are absent here.
    assert seeded["offices"]["cardio_pdvc"].id not in no_insurance_ids

    assert body["no_town"]["total"] == 1
    # blank_town also has no insurance rows and is open, so it is in both lists.
    assert no_insurance.id in no_insurance_ids and blank_town.id in no_insurance_ids
    assert body["no_insurance"]["total"] == 2


def test_worklists_are_scoped_to_the_callers_org(client, seeded, db_session):
    other_org = Organization(id="not-this-org", name="Other Org", slug="other-org")
    db_session.add(other_org)
    db_session.flush()
    other = Office(org_id=other_org.id, provider_name="Other Org Clinic", specialty="X", location="")
    db_session.add(other)
    db_session.commit()

    resp = client.get("/quality/worklists", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    ids = {row["office_id"] for row in resp.json()["no_town"]["items"]}
    assert other.id not in ids


def test_worklists_require_steward_role(client, seeded):
    resp = client.get("/quality/worklists", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 403


def test_worklists_section_param_pages_one_list(client, seeded, db_session):
    org = seeded["org"]
    for i in range(3):
        db_session.add(Office(org_id=org.id, provider_name=f"Blank {i}", specialty="X", location=""))
    db_session.commit()

    resp = client.get(
        "/quality/worklists", params={"section": "no_town", "limit": 2},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["no_town"]["items"]) == 2
    assert body["no_town"]["total"] == 3
    # The other sections still report a total but skip fetching rows.
    assert body["town_unmatched"]["items"] == []
    assert body["town_unmatched"]["total"] >= 2


# ─── Ages to confirm ────────────────


from app.models import Role, User  # noqa: E402

from ._age_helpers import STEWARD, office  # noqa: E402

AGES = "ages_to_confirm"


def _ages(client, headers=STEWARD, **params):
    resp = client.get("/quality/worklists", params={"section": AGES, "limit": 200, **params},
                      headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()[AGES]


def test_the_ages_section_is_scoped_to_the_callers_org(client, seeded, db_session):
    other_org = Organization(id="not-this-org-ages", name="Other Ages Org", slug="other-ages-org")
    db_session.add(other_org)
    db_session.flush()
    theirs = office(db_session, other_org, "Their Office")
    db_session.commit()
    ids = {i["office_id"] for i in _ages(client)["items"]}
    assert theirs.id not in ids


def test_in_the_core_the_route_answers_and_only_the_ages_section_refuses(client, db_session):
    core = Organization(name="Synthetic Worklist Core", slug="synthetic-worklist-core", kind="core")
    db_session.add(core)
    db_session.flush()
    db_session.add(User(org_id=core.id, username="coresteward", email="coresteward@example.org",
                        auth_email="coresteward@example.org", role=Role.steward))
    db_session.add(Office(org_id=core.id, provider_name="Core Blank", specialty="X", location=""))
    db_session.commit()
    h = auth_headers("coresteward@example.org")
    resp = client.get("/quality/worklists", headers=h)
    assert resp.status_code == 200
    body = resp.json()
    assert body[AGES] == {"total": 0, "to_confirm": 0, "snoozed": 0, "items": []}
    assert body["no_town"]["total"] == 1
    resp = client.get("/quality/worklists", params={"section": AGES}, headers=h)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "The shared catalog is not edited here."
