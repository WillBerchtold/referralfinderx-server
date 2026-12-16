from .conftest import auth_headers


def test_staff_can_read_insurance_plans_but_not_add_them(client, seeded):
    resp = client.get("/catalog/insurance-plans", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert {p["name"] for p in resp.json()} == {"Ashcombe Health", "NFP Medicaid"}

    resp = client.post(
        "/catalog/insurance-plans", json={"name": "Tarnwell Health"}, headers=auth_headers("staff@example.org")
    )
    assert resp.status_code == 403


def test_a_rename_is_gone_and_office_statuses_stay(client, seeded):
    """A plan's name is the reference's, so the old tab's rename answers 410 and
    changes nothing."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    plan_id = seeded["plans"]["Ashcombe Health"].id

    resp = client.patch(
        f"/catalog/insurance-plans/{plan_id}",
        json={"new_name": "Ashcombe Health Better Health"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 410

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["insurance"]["Ashcombe Health"] == "accepted"


def test_add_duplicate_insurance_plan_returns_the_existing_plan(client, seeded):
    """A duplicate answers 201 like a new add, with the stored row and
    `X-Add-Result: existing` (ZAP rule 10104)."""
    resp = client.post(
        "/catalog/insurance-plans", json={"name": "Ashcombe Health"}, headers=auth_headers("steward@example.org")
    )
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    assert resp.json()["id"] == seeded["plans"]["Ashcombe Health"].id
    assert resp.json()["name"] == "Ashcombe Health"


def test_hiding_an_insurance_plan_cascades_to_office_status(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    plan_id = seeded["plans"]["Ashcombe Health"].id

    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"hidden": True},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200

    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert "Ashcombe Health" not in office["insurance"]


def test_custom_column_add_and_set_value(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    client.post("/catalog/custom-columns", json={"name": "Procedures"}, headers=auth_headers("steward@example.org"))

    resp = client.patch(
        f"/offices/{office_id}", json={"custom": {"Procedures": "EKG, stress test"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["custom"]["Procedures"] == "EKG, stress test"


def test_location_mapping_list_reads(client, seeded):
    resp = client.get("/catalog/locations", headers=auth_headers("staff@example.org"))
    assert len(resp.json()) == 2


# --- a catalog label cannot read as a path, markup or control bytes ---------
#
# A ZAP scan raised four High "Path Traversal" alerts on the
# three catalog create routes. Rule 6 re-sends a request with the parameter
# replaced by the URL's own last path segment, and a create endpoint answers by
# echoing the name it stored, which the rule reads as a file being served. No
# file is ever touched -- catalog.py opens none -- but a label that reads as a
# path has no legitimate use, and the bound is what makes the alert not arise.

import pytest

REFUSED = [
    "/custom-columns",                       # exactly what ZAP sent
    "/insurance-plans",
    "/locations",
    "../../etc/passwd",
    "..\..\Windows\system.ini",
    "c:\Windows\system.ini",
    "<script>alert(1);</script>",            # the persistent-XSS probe
    "Plan\x00Name",                          # control characters
    "Plan\tName",
    "   ",                                   # empty once trimmed
]

KEPT = [
    "Medicare A/B",       # a slash inside the value is ordinary
    "OB/GYN",
    "Bramblecote PPO",
    "Saint-Jean d'Arc",
    "Neighborhood INTEGRITY",
]


@pytest.mark.parametrize("value", REFUSED)
def test_a_catalog_name_that_reads_as_a_path_or_markup_is_refused(client, seeded, value):
    for path, body in (
        ("/catalog/custom-columns", {"name": value}),
        ("/catalog/insurance-plans", {"name": value}),
    ):
        resp = client.post(path, json=body, headers=auth_headers("steward@example.org"))
        # 422 from this bound, or 400 from `reject_null_bytes` for the NUL byte,
        # which is refused a layer earlier and never reaches a schema at all.
        assert resp.status_code in (400, 422), f"{path} accepted {value!r}"
        # The refusal never echoes the submitted value back (main.py's handler).
        if value.strip():
            assert value.strip() not in resp.text


@pytest.mark.parametrize("value", KEPT)
def test_an_ordinary_catalog_name_still_passes(client, seeded, value):
    # A typed insurance plan name is refused unless it is on the list, so the bound's pass side is
    # proven on the other free-text catalog (custom columns).
    resp = client.post(
        "/catalog/custom-columns", json={"name": value}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 201, f"refused the ordinary name {value!r}"
    assert resp.json()["name"] == value


def test_a_catalog_name_is_trimmed_before_it_is_stored(client, seeded):
    resp = client.post(
        "/catalog/custom-columns", json={"name": "  Procedures 2  "},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "Procedures 2"


def test_renaming_a_plan_is_bounded_the_same_way(client, seeded):
    plan_id = seeded["plans"]["Ashcombe Health"].id
    bad = client.patch(
        f"/catalog/insurance-plans/{plan_id}", json={"new_name": "/insurance-plans"},
        headers=auth_headers("steward@example.org"),
    )
    assert bad.status_code == 422

    # An allowed name reaches the route, which answers 410.
    good = client.patch(
        f"/catalog/insurance-plans/{plan_id}", json={"new_name": "Ashcombe Health PPO"},
        headers=auth_headers("steward@example.org"),
    )
    assert good.status_code == 410


def test_the_refusal_says_why_in_plain_words(client, seeded):
    """A `value_error`'s message only survives main.py's rebuild if it is on
    the allowed list of fixed sentences; a bound whose reason gets
    replaced by "That value is not valid." teaches the user nothing."""
    resp = client.post(
        "/catalog/insurance-plans", json={"name": "/insurance-plans"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == "A name cannot start with '/'"

    resp = client.post(
        "/catalog/custom-columns", json={"name": "<script>alert(1);</script>"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.json()["detail"][0]["msg"] == "A name cannot contain '<' or '>'"


def test_a_saved_filter_keeps_its_own_words_for_a_blank_name(client, seeded):
    """The bound applies its character rules to saved filters, but a blank name
    still answers the route's own 400 and its own sentence."""
    headers = auth_headers("staff@example.org")
    saved = client.post("/saved-filters", json={"name": "Pedi BH", "filters": {}}, headers=headers).json()

    blank = client.patch(f"/saved-filters/{saved['id']}", json={"name": "  "}, headers=headers)
    assert blank.status_code == 400
    assert blank.json()["detail"] == "Enter a name for this filter combination"

    path_like = client.patch(f"/saved-filters/{saved['id']}", json={"name": "/saved-filters"}, headers=headers)
    assert path_like.status_code == 422


# --- refusals, not 500s ------------------------------------------------------

STEWARD_H = auth_headers("steward@example.org")


def test_renaming_a_plan_onto_another_plans_name_is_410_and_changes_nothing(client, db_session, seeded):
    """Every rename answers 410 before anything is written, so a clash with
    another plan's name (409) and its constraint race cannot happen."""
    from app.models import InsurancePlan, Snapshot

    ashcombe = seeded["plans"]["Ashcombe Health"]
    snaps = db_session.query(Snapshot).count()
    for name in ("NFP Medicaid", "nfp medicaid", "Ashcombe Health"):
        resp = client.patch(f"/catalog/insurance-plans/{ashcombe.id}", json={"new_name": name}, headers=STEWARD_H)
        assert resp.status_code == 410, resp.text
        assert name not in resp.text
    db_session.expire_all()
    assert db_session.get(InsurancePlan, ashcombe.id).name == "Ashcombe Health"
    assert db_session.query(Snapshot).count() == snaps
    assert client.get("/catalog/insurance-plans", headers=STEWARD_H).status_code == 200


def test_removing_a_plan_an_insurance_citation_names_hides_it_and_keeps_it(client, db_session, seeded):
    """Remove hides the plan; the cited status and its plan stay."""
    from datetime import datetime, timezone

    from app.models import InsurancePlan, InsuranceStatusSource

    org, plan = seeded["org"], seeded["plans"]["NFP Medicaid"]
    office = seeded["offices"]["cardio_pdvc"]
    db_session.add(InsuranceStatusSource(
        org_id=org.id, office_id=office.id, plan_id=plan.id, source_class="system_site",
        source_url="https://example.test/insurance-source", quote="accepted here",
        fetched_at=datetime(2026, 10, 7, tzinfo=timezone.utc), batch_id="seed-007"))
    db_session.commit()

    resp = client.patch(f"/catalog/insurance-plans/{plan.id}", json={"hidden": True}, headers=STEWARD_H)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan.id).hidden is True


def test_removing_a_plan_works_where_the_citation_table_does_not_exist(client, db_session, seeded):
    """A database without the citation table still answers the remove, and the
    plan is hidden, not deleted."""
    from sqlalchemy import inspect, text

    from app.models import InsurancePlan

    plan_id = seeded["plans"]["Ashcombe Health"].id
    db_session.execute(text("DROP TABLE insurance_status_sources"))
    db_session.commit()
    assert not inspect(db_session.connection()).has_table("insurance_status_sources")

    resp = client.patch(f"/catalog/insurance-plans/{plan_id}", json={"hidden": True}, headers=STEWARD_H)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(InsurancePlan, plan_id).hidden is True
