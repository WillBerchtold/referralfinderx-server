"""A harvest fill in Directory history -- the read side of a `harvest_apply` row.

The data engine writes these rows straight to Postgres, so what the API does with the
row it leaves behind is what these tests pin down: the row reads as a harvest
fill in the office timeline and the changelog, names the data hygiene engine
rather than an account, keeps its provenance out of
the field list, and never reaches the review queue, "my requests", or the
request-count insights.

End users see only the value and one note naming the data hygiene engine and a date: a
clinic caller of any role reads the engine on both ends and no provenance --
no partner or model name, no trial, no page address. That holds for every reader.
"""
import json
from datetime import datetime, timezone

import pytest

from app.models import ChangeRequest
from app.serializers import INSURANCE_VERIFIED_METHOD

from .conftest import auth_headers

STAFF = "staff@example.org"
STEWARD = "steward@example.org"
OWNER = "owner@example.org"

# What the switched-off fill path stored: old words, mapped at
# read time, never rewritten in the database.
SENTENCE = ("Applied 16 Sep 2026 from the harvest pipeline (collected by Collector-Needle, "
            "checked by Checker-Needle; recorded by Recorder-Needle). Not a user-submitted request.")
ENGINE = "ReferralFinderX data hygiene engine"
ENGINE_SENTENCE = "Applied by the ReferralFinderX data hygiene engine. Not a user-submitted request."


def _harvest_row(db_session, office, fields=None, summary=SENTENCE):
    row = ChangeRequest(
        org_id=office.org_id,
        submitted_by=None,
        change_type="harvest_apply",
        office_id=office.id,
        payload={
            **(fields or {"fax": "262-555-0101", "address_line": "12 Example Street", "website": "https://example.org/x"}),
            "_provenance": {
                "collector": ["Collector-Needle"], "checker": ["Checker-Needle"], "trial": "trial-100",
                "sample_index": 233, "applied_by": "Recorder-Needle", "applied_on": "16 Sep 2026",
                "fields": {"fax": {"source_url": "https://example.org/x", "check_source": "checkfile-needle-230-239.json"}},
            },
        },
        changes_summary=summary,
        status="Applied",
        processed_by=None,
        processed_at=datetime.now(timezone.utc),
    )
    db_session.add(row)
    db_session.commit()
    return row


def test_a_harvest_fill_reads_as_such_on_the_office_timeline(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    row = _harvest_row(db_session, office)

    r = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    event = body["events"][0]
    assert event["id"] == row.id
    assert event["change_type"] == "harvest_apply"
    assert event["outcome"] == "applied"
    assert event["summary"] == ENGINE_SENTENCE
    assert event["submitted_by"] == ENGINE
    assert event["decided_by"] == ENGINE  # a clinic reads the engine, not the partner
    assert event["office_count"] == 1
    assert event["offices"][0]["provider_name"] == office.provider_name


def test_a_request_a_person_made_carries_no_provenance(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    db_session.add(ChangeRequest(
        org_id=office.org_id, submitted_by=seeded["users"]["staff"].id, change_type="update",
        office_id=office.id, payload={"phone": "262-555-0199"}, changes_summary="phone",
        status="Approved", processed_by=seeded["users"]["steward"].id,
        processed_at=datetime.now(timezone.utc),
    ))
    db_session.commit()
    event = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()["events"][0]
    assert event["change_type"] == "update"
    assert event["provenance"] is None


def test_a_badge_the_pipeline_set_names_the_pipeline(client, seeded, db_session):
    """The apply script marks the office verified with no verifier in the
    same transaction as the fill. The record and its timeline say so, rather
    than reporting a verification by nobody."""
    office = seeded["offices"]["cardio_pdvc"]
    row = _harvest_row(db_session, office)
    office.verified_at = row.processed_at
    office.verified_by_id = None
    db_session.commit()

    timeline = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()
    assert timeline["verification"]["verified_by"] == ENGINE
    record = client.get(f"/offices/{office.id}", headers=auth_headers(STAFF)).json()
    assert record["verified_by"] == ENGINE
    assert record["verified_at"] is not None


def test_a_badge_with_no_fill_that_day_names_nobody(client, seeded, db_session):
    """A null verifier on its own is not evidence of a pipeline fill -- a
    deleted account nulls the same column -- so without a same-day fill the
    record reports what it knows, which is nothing."""
    office = seeded["offices"]["cardio_pdvc"]
    office.verified_at = datetime(2026, 8, 12, 15, 20, tzinfo=timezone.utc)
    office.verified_by_id = None
    db_session.commit()
    _harvest_row(db_session, office)  # applied today, not on 12 Aug

    timeline = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()
    assert timeline["verification"]["verified_by"] is None
    record = client.get(f"/offices/{office.id}", headers=auth_headers(STAFF)).json()
    assert record["verified_by"] is None


def test_the_provenance_is_not_listed_as_a_field(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office)
    event = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()["events"][0]
    fields = {c["field"] for c in event["changes"]}
    assert fields == {"fax", "address_line", "website"}
    assert "_provenance" not in fields


def test_the_street_reads_as_a_field_not_an_insurance_plan(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office)
    event = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()["events"][0]
    street = next(c for c in event["changes"] if c["field"] == "address_line")
    assert street["kind"] == "field"
    assert street["after"] == "12 Example Street"


def test_the_changelog_carries_and_filters_harvest_fills(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office)
    everything = client.get("/history", headers=auth_headers(STEWARD)).json()
    assert everything["total"] == 1
    only = client.get("/history", params={"change_type": "harvest_apply"}, headers=auth_headers(STEWARD)).json()
    assert only["total"] == 1
    none = client.get("/history", params={"change_type": "update"}, headers=auth_headers(STEWARD)).json()
    assert none["total"] == 0


def test_a_harvest_fill_never_enters_the_review_queue(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office)
    queue = client.get("/change-requests", params={"status": "all"}, headers=auth_headers(STEWARD))
    assert queue.status_code == 200
    assert [r for r in queue.json() if r["change_type"] == "harvest_apply"] == []
    mine = client.get("/change-requests/mine", headers=auth_headers(STAFF))
    assert mine.status_code == 200
    assert mine.json() == []


# --- the engine's name, never "harvest"/"pipeline" --


def test_the_engine_name_is_the_insurance_lines_constant():
    from app.routers import history, offices
    assert ENGINE == INSURANCE_VERIFIED_METHOD
    assert history.PIPELINE_VERIFIER == INSURANCE_VERIFIED_METHOD
    assert offices.PIPELINE_VERIFIER == INSURANCE_VERIFIED_METHOD
    assert history.ENGINE_SUMMARY == ENGINE_SENTENCE


@pytest.mark.parametrize("stored", [
    SENTENCE,
    "",
    None,
    "Applied 16 Sep 2026 from the harvest worker. Not a user-submitted request.",
    "PIPELINE fill",
])
def test_a_stored_summary_with_the_old_words_reads_as_the_engine(client, seeded, db_session, stored):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office, summary=stored)
    event = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()["events"][0]
    assert event["summary"] == ENGINE_SENTENCE
    listed = client.get("/history", headers=auth_headers(STEWARD)).json()["events"][0]
    assert listed["summary"] == ENGINE_SENTENCE
    # The stored row is left as it was: the mapping is read-time only.
    db_session.expire_all()
    row = db_session.query(ChangeRequest).filter(ChangeRequest.change_type == "harvest_apply").one()
    assert (row.changes_summary or "") == (stored or "")  # the column stores None as ""


# No word list at all: these two stored sentences passed the old list unchanged;
# any stored text, even a clean one, now reads as the engine's sentence.
SEED_SUMMARY = "Applied 16 Sep 2026 from seed-007 (sample 233). Not a user-submitted request."
BARE_HOST_SUMMARY = "Fax filled from plan-directory.example.org/find-a-doctor on 16 Sep 2026."


@pytest.mark.parametrize("stored", [
    SEED_SUMMARY,
    BARE_HOST_SUMMARY,
    "Fax and street filled from the office's own page.",
])
def test_a_stored_summary_is_never_read_out(client, seeded, db_session, stored):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office, summary=stored)
    for who in (STAFF, STEWARD, OWNER):
        h = auth_headers(who)
        timeline = client.get(f"/offices/{office.id}/history", headers=h)
        if timeline.status_code == 403:
            assert who == STAFF  # a Basic account reads no history; checked through its list below
        else:
            assert timeline.status_code == 200, timeline.text
            assert timeline.json()["events"][0]["summary"] == ENGINE_SENTENCE, who
            assert stored not in timeline.text
            listed = client.get("/history", headers=h)
            assert listed.status_code == 200, listed.text
            assert listed.json()["events"][0]["summary"] == ENGINE_SENTENCE, who
            assert stored not in listed.text
        requests = client.get("/change-requests", params={"status": "all"}, headers=h)
        if requests.status_code == 200:
            assert stored not in requests.text, who
    # Read-time only: the stored row is unchanged.
    db_session.expire_all()
    row = db_session.query(ChangeRequest).filter(ChangeRequest.change_type == "harvest_apply").one()
    assert row.changes_summary == stored


def test_a_hand_edited_row_with_provenance_reads_as_the_engine_in_history(client, seeded, db_session):
    """A person-made row that somehow stored a provenance block (a hand edit
    in the database) shows a clinic the engine's sentence, not its text."""
    office = seeded["offices"]["cardio_pdvc"]
    db_session.add(ChangeRequest(
        org_id=office.org_id, submitted_by=seeded["users"]["staff"].id, change_type="update",
        office_id=office.id, payload={"phone": "262-555-0199", "_provenance": {"applied_by": "Recorder-Needle"}},
        changes_summary=SEED_SUMMARY, status="Approved", processed_by=seeded["users"]["steward"].id,
        processed_at=datetime.now(timezone.utc),
    ))
    db_session.commit()
    timeline = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD))
    assert timeline.json()["events"][0]["summary"] == ENGINE_SENTENCE
    assert "seed-007" not in timeline.text


def test_no_reader_facing_label_says_harvest_or_pipeline(client, seeded, db_session):
    """The labels a person reads -- who, the sentence, the verifier -- never
    carry the old words. `change_type` is an identifier the client maps,
    not a label, and stays "harvest_apply"."""
    office = seeded["offices"]["cardio_pdvc"]
    row = _harvest_row(db_session, office)
    office.verified_at = row.processed_at
    office.verified_by_id = None
    db_session.commit()
    timeline = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()
    event = timeline["events"][0]
    record = client.get(f"/offices/{office.id}", headers=auth_headers(STAFF)).json()
    labels = [event["submitted_by"], event["decided_by"], event["summary"],
              timeline["verification"]["verified_by"], record["verified_by"]]
    for label in labels:
        assert "harvest" not in label.lower() and "pipeline" not in label.lower(), label


# --- sealed output for every clinic caller ---

# Every word the sealed output keeps from a clinic reader: the names that
# collected, checked and recorded a value, the trial, the page address.
SEALED = ("recorder-needle", "collector-needle", "checker-needle", "tool-needle-one", "tool-needle-two",
          "checkfile-needle", "reviewer-needle", "trial-100", "example.org/x", "harvest pipeline",
          "checkfile-needle-230-239")


def _sealed_text(body) -> str:
    """The response with its field values left out: a harvested website value
    is the office's own address, not a source, and is allowed to be read."""
    body = json.loads(json.dumps(body))
    for event in body.get("events", []):
        event["changes"] = [{k: v for k, v in c.items() if k not in ("after", "current")}
                            for c in event.get("changes", [])]
    return json.dumps(body).lower()


@pytest.mark.parametrize("who", [STAFF, STEWARD, OWNER])
def test_a_clinic_callers_history_names_no_partner_and_no_page(client, seeded, db_session, who):
    office = seeded["offices"]["cardio_pdvc"]
    row = _harvest_row(db_session, office)
    office.verified_at = row.processed_at
    office.verified_by_id = None
    db_session.commit()
    timeline = client.get(f"/offices/{office.id}/history", headers=auth_headers(who))
    changelog = client.get("/history", headers=auth_headers(who))
    record = client.get(f"/offices/{office.id}", headers=auth_headers(who))
    if who == STAFF:
        # History is a steward's view; the staff member's own reach is the
        # office record, which carries the same rule.
        assert timeline.status_code == 403 and changelog.status_code == 403
    else:
        assert timeline.status_code == 200, timeline.text
        assert changelog.status_code == 200, changelog.text
        for body in (timeline.json(), changelog.json()):
            event = body["events"][0]
            assert event["change_type"] == "harvest_apply"
            assert event["submitted_by"] == ENGINE
            assert event["decided_by"] == ENGINE
            assert event["summary"] == ENGINE_SENTENCE
            assert event["provenance"] is None
            text = _sealed_text(body)
            for word in SEALED:
                assert word not in text, (who, word)
            assert "http" not in text, who
        assert timeline.json()["verification"]["verified_by"] == ENGINE
    assert record.status_code == 200, record.text
    record_text = json.dumps({k: v for k, v in record.json().items() if k != "website"}).lower()
    for word in SEALED:
        assert word not in record_text, (who, word)
    assert record.json()["verified_by"] == ENGINE


def test_the_full_provenance_stays_in_the_database(client, seeded, db_session):
    """Sealing is read-time only: a clinic read leaves the row as written."""
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office)
    assert client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).status_code == 200
    db_session.expire_all()
    row = db_session.query(ChangeRequest).filter(ChangeRequest.change_type == "harvest_apply").one()
    assert row.payload["_provenance"]["collector"] == ["Collector-Needle"]
    assert row.payload["_provenance"]["fields"]["fax"]["source_url"] == "https://example.org/x"
    assert row.changes_summary == SENTENCE


@pytest.mark.parametrize("stored", [
    "Applied by Recorder-Needle after a Reviewer-Needle pass.",
    "Filled in batch b-12 from https://office.example/contact.",
    "Tool-Needle-One and Tool-Needle-Two agreed on the fax.",
    "Checked on www.office.example.",
])
def test_a_stored_summary_naming_a_partner_or_a_page_reads_as_the_engine(client, seeded, db_session, stored):
    office = seeded["offices"]["cardio_pdvc"]
    _harvest_row(db_session, office, summary=stored)
    event = client.get(f"/offices/{office.id}/history", headers=auth_headers(STEWARD)).json()["events"][0]
    assert event["summary"] == ENGINE_SENTENCE
