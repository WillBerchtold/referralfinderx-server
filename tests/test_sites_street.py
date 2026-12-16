"""An optional street per site of an `add_offices` request.

A site may carry a string `address_line` (trimmed; the office field's
length cap and PHI door). `normalized_sites` copies it into the rebuilt
site dict, a non-string joins the site-field refusal, approval writes it on
each new office, and a payload without it behaves exactly as today. The
review payload keeps what was sent.

Fictional fixture data only. SQLite throughout.
"""
from __future__ import annotations

from app.models import Office
from app.routers.change_requests import _judge_payload_value, normalized_sites
from app.schemas import MAX_ADDRESS_LINE

from .conftest import auth_headers


def _submit(client, payload):
    return client.post(
        "/change-requests",
        json={"change_type": "add_offices", "payload": payload},
        headers=auth_headers("staff@example.org"),
    )


def _approve(client, cr_id, remap=None):
    body = {"remap": remap} if remap is not None else {}
    return client.post(
        f"/change-requests/{cr_id}/approve", json=body,
        headers=auth_headers("steward@example.org"),
    )


def _two_site_payload():
    return {
        "provider_name": "Harbor Practice",
        "locations": [
            {"location": "Jefferson", "region": "Jefferson County",
             "address_line": "  1113 East Dane Street, Suite 2  "},
            {"location": "Fort Atkinson", "region": "Jefferson County",
             "address_line": "264 Riverside Drive"},
        ],
    }


def test_two_site_add_offices_with_streets_saves_each_street(client, db_session, seeded):
    """Two sites with streets approve into two offices carrying their
    (trimmed) streets, beside the town and region."""
    resp = _submit(client, _two_site_payload())
    assert resp.status_code == 201, resp.text

    approved = _approve(client, resp.json()["id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["office_ids"] and len(approved.json()["office_ids"]) == 2

    streets = {}
    for office_id in approved.json()["office_ids"]:
        office = db_session.query(Office).filter(Office.id == office_id).one()
        streets[office.location] = (office.address_line, office.region)
    assert streets == {
        "Jefferson": ("1113 East Dane Street, Suite 2", "Jefferson County"),
        "Fort Atkinson": ("264 Riverside Drive", "Jefferson County"),
    }


def test_add_offices_without_streets_behaves_as_today(client, db_session, seeded):
    """A payload without a street behaves exactly as before: the new offices
    carry an empty street, plus the town and region."""
    resp = _submit(client, {
        "provider_name": "Harbor Practice",
        "locations": [
            {"location": "Jefferson", "region": "Jefferson County"},
            {"location": "Fort Atkinson", "region": "Jefferson County"},
        ],
    })
    assert resp.status_code == 201, resp.text

    approved = _approve(client, resp.json()["id"])
    assert approved.status_code == 200, approved.text
    for office_id in approved.json()["office_ids"]:
        office = db_session.query(Office).filter(Office.id == office_id).one()
        assert office.address_line == ""
    towns = sorted(
        db_session.query(Office).filter(
            Office.id.in_(approved.json()["office_ids"])).all(),
        key=lambda o: o.location)
    assert [(o.location, o.region) for o in towns] == [
        ("Fort Atkinson", "Jefferson County"), ("Jefferson", "Jefferson County")]


def test_non_string_street_joins_the_site_field_refusal(client, seeded):
    """A non-string street is refused at the door, naming the site field."""
    resp = _submit(client, {
        "provider_name": "Harbor Practice",
        "locations": [{"location": "Jefferson", "region": "Jefferson County",
                        "address_line": ["1113 East Dane Street"]}],
    })
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "locations.0.address_line must be text"


def test_overlong_street_is_refused(client, seeded):
    """A street past the office field's own cap is refused, naming the site
    field rather than the value."""
    resp = _submit(client, {
        "provider_name": "Harbor Practice",
        "locations": [{"location": "Jefferson", "region": "Jefferson County",
                        "address_line": "x" * (MAX_ADDRESS_LINE + 1)}],
    })
    assert resp.status_code == 400, resp.text
    assert "address_line" in resp.json()["detail"]
    assert "x" * 10 not in resp.json()["detail"]


def test_review_payload_keeps_the_street_as_sent(client, seeded):
    """The review queue shows the payload as sent, streets included."""
    sent = _two_site_payload()
    resp = _submit(client, sent)
    assert resp.status_code == 201, resp.text

    rows = client.get("/change-requests",
                      headers=auth_headers("steward@example.org")).json()
    row = next(r for r in rows if r["id"] == resp.json()["id"])
    assert row["payload"]["locations"] == sent["locations"]


def test_normalized_sites_copies_a_trimmed_street_and_omits_an_absent_one():
    """`normalized_sites` rebuilds each site as town + region plus the
    trimmed street when one was sent -- and exactly town + region otherwise."""
    assert normalized_sites(_two_site_payload()) == [
        {"location": "Jefferson", "region": "Jefferson County",
         "address_line": "1113 East Dane Street, Suite 2"},
        {"location": "Fort Atkinson", "region": "Jefferson County",
         "address_line": "264 Riverside Drive"},
    ]
    assert normalized_sites({"locations": [{"location": "Jefferson", "region": "Jefferson County"}]}) == [
        {"location": "Jefferson", "region": "Jefferson County"}]


def test_street_gets_the_office_fields_phi_door(client, db_session, seeded):
    """Both street shapes and towns reject identifiers. An ordinary suite still saves."""
    from app.phi_guard import NAME_RULES

    assert _judge_payload_value("payload.address_line") == NAME_RULES
    assert _judge_payload_value("payload.locations.0.address_line") == NAME_RULES
    assert _judge_payload_value("payload.locations.0.location") == NAME_RULES

    street = "Suite 01/02/1900"
    resp = _submit(client, {
        "provider_name": "Harbor Practice",
        "locations": [{"location": "Jefferson", "region": "Jefferson County",
                        "address_line": street}],
    })
    assert resp.status_code == 201, resp.text
    approved = _approve(client, resp.json()["id"])
    assert approved.status_code == 200, approved.text
    office = db_session.query(Office).filter(
        Office.id == approved.json()["office_ids"][0]).one()
    assert office.address_line == street

    # The flat office field behaves the same way.
    office_id = seeded["offices"]["cardio_pdvc"].id
    control = client.post(
        "/change-requests",
        json={"change_type": "update", "office_id": office_id,
              "payload": {"address_line": street}},
        headers=auth_headers("staff@example.org"),
    )
    assert control.status_code == 201, control.text

    identifier = "SYNTHETIC SSN 000-00-0000"
    for key in ("location", "address_line"):
        request = _two_site_payload()
        request["locations"][0][key] = identifier
        refused = _submit(client, request)
        assert refused.status_code == 422, refused.text
        assert "0000" not in refused.text
    refused = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"address_line": identifier}},
        headers=auth_headers("staff@example.org"))
    assert refused.status_code == 422 and "0000" not in refused.text
