"""The quality report's "Offices without a town" replaces the old unmapped-town list, and
the directory-health dashboard counts a filed town's county as known (the reference gives every town one).

/quality-report `offices_without_town`: every open office whose town_id is NULL (blank or text-only location);
never read from location_mappings (`unmapped_locations` carries the same list for open app tabs).
Synthetic clinic.
"""
import pytest

from app.models import LocationMapping, Office, Town

from .conftest import auth_headers
from .geo_rows import WARWICK_RI, load_geo

STEWARD = auth_headers("steward@example.org")


@pytest.fixture()
def geo(db_session, seeded):
    load_geo(db_session)
    db_session.commit()
    return seeded


def test_offices_without_a_town_are_the_open_offices_with_no_town_id(client, db_session, geo):
    org_id = geo["org"].id
    warwick = Town(org_id=org_id, name="Warwick", state="RI", county="Kent County", geoid=WARWICK_RI)
    db_session.add(warwick)
    db_session.flush()
    filed = Office(org_id=org_id, provider_name="Synthetic Filed", location="Warwick", town_id=warwick.id)
    blank = Office(org_id=org_id, provider_name="Synthetic Blank", location="")
    closed = Office(org_id=org_id, provider_name="Synthetic Closed", location="Elsewhere", is_closed=True)
    db_session.add_all([filed, blank, closed])
    # A mapping row no longer makes a text-only office count as placed.
    db_session.add(LocationMapping(org_id=org_id, town="Elsewhere", region="Some County"))
    db_session.commit()

    body = client.get("/quality-report", headers=STEWARD).json()
    ids = {row["office_id"] for row in body["offices_without_town"]}
    seeded_ids = {o.id for o in geo["offices"].values()}          # Providence, Cranston: text only
    assert ids == seeded_ids | {blank.id}
    assert body["unmapped_locations"] == body["offices_without_town"]
    row = next(r for r in body["offices_without_town"] if r["office_id"] == blank.id)
    assert row == {"office_id": blank.id, "provider_name": "Synthetic Blank", "location": ""}


def test_the_town_worklists_split_the_offices_without_a_town(client, db_session, geo):
    """/quality/worklists: `town_unmatched` = open offices with location text and no town_id, `no_town` = open
    offices with a blank location and no town_id; together they are /quality-report's `offices_without_town`."""
    org_id = geo["org"].id
    warwick = Town(org_id=org_id, name="Warwick", state="RI", county="Kent County", geoid=WARWICK_RI)
    db_session.add(warwick)
    db_session.flush()
    filed = Office(org_id=org_id, provider_name="Synthetic Filed", location="Warwick", town_id=warwick.id)
    filed_blank = Office(org_id=org_id, provider_name="Synthetic Filed Blank", location="", town_id=warwick.id)
    text_only = Office(org_id=org_id, provider_name="Synthetic Text", location="Elsewhere")
    blank = Office(org_id=org_id, provider_name="Synthetic Blank", location="")
    closed_text = Office(org_id=org_id, provider_name="Synthetic Closed", location="Elsewhere", is_closed=True)
    closed_blank = Office(org_id=org_id, provider_name="Synthetic Closed Blank", location="", is_closed=True)
    db_session.add_all([filed, filed_blank, text_only, blank, closed_text, closed_blank])
    db_session.commit()

    body = client.get("/quality/worklists", params={"limit": 200}, headers=STEWARD).json()
    unmatched = {r["office_id"] for r in body["town_unmatched"]["items"]}
    no_town = {r["office_id"] for r in body["no_town"]["items"]}
    seeded_ids = {o.id for o in geo["offices"].values()}          # Providence, Cranston: text only
    assert unmatched == seeded_ids | {text_only.id}
    assert no_town == {blank.id}
    assert body["town_unmatched"]["total"] == len(unmatched) and body["no_town"]["total"] == 1

    report = client.get("/quality-report", headers=STEWARD).json()
    without = {r["office_id"] for r in report["offices_without_town"]}
    assert without == unmatched | no_town
    assert body["town_unmatched"]["total"] + body["no_town"]["total"] == len(report["offices_without_town"])
