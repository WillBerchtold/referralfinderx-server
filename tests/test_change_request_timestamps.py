"""Change-request timestamps are serialized to the second.

A scanner that looks for a 6-digit run in POST /change-requests `changes_summary` can match the microseconds of an
unrelated row on GET /change-requests. `ChangeRequestOut` serializes
`created_at` / `processed_at` to the second (zone kept), so no random 6-digit run reaches that page.

Every name and value here is synthetic.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest
from sqlalchemy import event, insert
from sqlalchemy.orm import sessionmaker

from app import alerts, ticket_flow
from app.models import ChangeRequest, TicketEvent, VendorRequest

from ._teams_helpers import clinic, headers
from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
STEWARD = auth_headers("steward@example.org")
FRACTION = re.compile(r"T\d{2}:\d{2}:\d{2}\.\d")


def _no_fraction(row: dict) -> None:
    for key in ("created_at", "processed_at"):
        value = row.get(key)
        if value is not None:
            assert not FRACTION.search(value), (key, value)


# --- change-request timestamps, to the second ------------------------------------------


def test_change_request_timestamps_carry_no_fraction_of_a_second(client, seeded, db_session):
    office_id = seeded["offices"]["cardio_pdvc"].id
    created = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0177"},
    }, headers=STAFF)
    assert created.status_code == 201, created.text
    _no_fraction(created.json())
    request_id = created.json()["id"]

    # A stored moment with microseconds (Postgres keeps them; SQLite's default does not).
    row = db_session.get(ChangeRequest, request_id)
    row.created_at = datetime(2026, 10, 17, 14, 18, 23, 118600, tzinfo=timezone.utc)
    db_session.commit()

    listed = client.get("/change-requests?status=all", headers=STEWARD)
    assert listed.status_code == 200, listed.text
    assert listed.json()
    for r in listed.json():
        _no_fraction(r)
    mine = [r for r in listed.json() if r["id"] == request_id][0]
    assert mine["created_at"].startswith("2026-10-17T14:18:23")
    assert "118600" not in listed.text

    approved = client.post(f"/change-requests/{request_id}/approve", json={}, headers=STEWARD)
    assert approved.status_code == 200, approved.text
    assert approved.json()["processed_at"]
    _no_fraction(approved.json())
    for r in client.get("/change-requests?status=all", headers=STEWARD).json():
        _no_fraction(r)
    for r in client.get("/change-requests/mine", headers=STAFF).json():
        _no_fraction(r)


def test_template_text_in_changes_summary_is_saved_and_returned_unchanged(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    summary = "zj{{7*7}}zj"
    created = client.post("/change-requests", json={
        "change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0178"},
        "changes_summary": summary,
    }, headers=STAFF)
    assert created.status_code == 201, created.text
    assert created.json()["changes_summary"] == summary
    listed = client.get("/change-requests?status=all", headers=STEWARD).json()
    row = [r for r in listed if r["id"] == created.json()["id"]][0]
    assert row["changes_summary"] == summary
    assert "zj49zj" not in str(listed)
