"""The typed-tags catch-up against the golden clinic
(tests/fixtures/clinic_golden.json).

A dry run with a map that matches nothing changes none of the golden
reads; an execute with a fictional two-tag map differs in exactly the
frozen key set below; an execute + undo round-trip restores them
byte-equal, the switch off, and no tag rows left behind. Each capture
runs on a freshly built clinic (the capture itself performs the clinic's
own edits, so one database is captured exactly once).

Fictional fixture data only (the golden clinic itself is synthetic).
"""
from __future__ import annotations

import pytest

import json
from pathlib import Path

from fastapi.testclient import TestClient

import backfill_clinic_tags as B
from app.db import get_db
from app.main import app
from app.models import OfficeTag, Organization, Tag
from tests import clinic_golden

# The golden capture was made when Family Medicine and Pediatrics were hidden categories. The proof here is that
# other features leave the clinic's reads unchanged, so it runs with that list filled
# (tests/fixtures/reserved-categories.json); the shipped list is empty (tests/test_hidden_categories_default.py).
pytestmark = pytest.mark.usefixtures("filled_reserved_list")

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "clinic_golden.json"

# The fictional map's two tags: "Sleep Medicine" (library subspecialty tag,
# linked to Valley Heart North) and "Physical Therapy" (library service tag,
# linked to the Walk-in Desk's "Physical Therapy" token).
FICTIONAL_TAGS = ("Sleep Medicine", "Physical Therapy")

# Frozen: the only golden keys an execute with the fictional map changes.
# - "search-physical-therapy" (specialty search label tier). The
#   Walk-in Desk (blank specialty text) holds the fictional Physical Therapy
#   tag, so its match flips from the listed tier to the office-label tier
#   ("listed" -> "office_label"); the result set itself is unchanged.
# - No office-directory key differs: the 47's "office-directory" read is the
#   Family Practice record and that office holds no fictional-tag token, so
#   it stays tag-free (the tagged office's directory record is checked by
#   the outside-the-capture check below).
EXPECTED_DIFFERING_KEYS = frozenset({"search-physical-therapy"})


def _row(name, outcome, *, target=None, target_type=None,
         basis="fictional basis", fallback=None) -> dict:
    """One map row with exactly the real map's key set, fictional values."""
    return {"clinic_name": name, "offices": 1, "outcome": outcome,
            "target": target, "target_type": target_type, "basis": basis,
            "library_fallback_tag": fallback, "note": "",
            "recommendation": None, "unclear_because": None}


def _map(*rows) -> dict:
    counts = {"auto_library_tag": 0, "specialty_not_tag": 0,
              "clinic_mark_kept": 0, "needs_owner": 0}
    for row in rows:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    return {"counts": counts, "rows": list(rows)}


def _auto(name, target, target_type) -> dict:
    return _row(name, "auto_library_tag", target=target,
                target_type=target_type)


def _fallback(name, target, fallback) -> dict:
    return _row(name, "specialty_not_tag", target=target,
                target_type="specialty", fallback=fallback)


def _captured(tmp_path, name) -> dict:
    """A fresh golden clinic, captured once."""
    db = clinic_golden.make_session(str(tmp_path / name))
    try:
        data = clinic_golden.build_clinic(db)
        return clinic_golden.capture(db, data)
    finally:
        db.close()


def test_dry_run_keeps_every_golden_read(tmp_path):
    """A dry run whose map matches no office text: all reads byte-equal to
    a clinic the tool never touched, no rows, the switch still off."""
    plain = _captured(tmp_path, "plain.db")
    assert plain == json.loads(GOLDEN.read_text(encoding="utf-8"))
    db = clinic_golden.make_session(str(tmp_path / "dry.db"))
    try:
        data = clinic_golden.build_clinic(db)
        B.backfill_db(db, org_id=data["org"].id,
                      map_data=_map(_fallback("PT", "Physical Therapy",
                                             "Physical Therapy (service)")),
                      execute=False, out=lambda line: None)
        db.expire_all()
        assert db.query(Tag).filter(Tag.org_id == data["org"].id).all() == []
        assert db.get(Organization, data["org"].id).typed_tags is False
        assert clinic_golden.capture(db, data) == plain
    finally:
        db.close()


def _leaf_diffs(before, after, path=""):
    """(path, before, after) for every differing leaf of two JSON bodies."""
    if isinstance(before, dict) and isinstance(after, dict) and set(before) == set(after):
        out = []
        for key in before:
            out.extend(_leaf_diffs(before[key], after[key], f"{path}/{key}"))
        return out
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        out = []
        for pos, (left, right) in enumerate(zip(before, after)):
            out.extend(_leaf_diffs(left, right, f"{path}/{pos}"))
        return out
    return [] if before == after else [(path, before, after)]


def _extra_read(db, data, url):
    """One read outside the 47-key capture, on this test's database."""

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    try:
        with TestClient(app) as client:
            email = data["users"]["staff"].email
            return client.get(url, headers={"X-Dev-User-Email": email})
    finally:
        app.dependency_overrides.clear()


def test_execute_diff_equals_frozen_set(tmp_path):
    """Execute with the fictional map: the differing golden keys are exactly
    EXPECTED_DIFFERING_KEYS and every other key is byte-equal."""
    plain = _captured(tmp_path, "plain.db")
    assert plain == json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(plain) == 47
    db = clinic_golden.make_session(str(tmp_path / "tagged.db"))
    try:
        data = clinic_golden.build_clinic(db)
        B.backfill_db(db, org_id=data["org"].id,
                      map_data=_map(*(_auto(name, name,
                                            "subspecialty" if name == "Sleep Medicine"
                                            else "service")
                                      for name in FICTIONAL_TAGS)),
                      execute=True, ledger_path=str(tmp_path / "frozen.json"),
                      out=lambda line: None)
        assert db.get(Organization, data["org"].id).typed_tags is True
        tagged = clinic_golden.capture(db, data)
        assert set(tagged) == set(plain)
        differing = {key for key in plain if tagged[key] != plain[key]}
        assert differing == set(EXPECTED_DIFFERING_KEYS)
        # The one diff is the label tier: the same offices, the
        # Walk-in Desk entry's match reason "listed" -> "office_label".
        diffs = _leaf_diffs(json.loads(plain["search-physical-therapy"]["body"]),
                            json.loads(tagged["search-physical-therapy"]["body"]))
        assert len(diffs) == 1
        assert diffs[0][0].endswith("/match/reason")
        assert (diffs[0][1], diffs[0][2]) == ("listed", "office_label")
    finally:
        db.close()


def test_execute_keeps_outside_reads(tmp_path):
    """Reads outside the 47, before vs after the fictional execute: default
    `/subspecialties` and a `subspecialties=` pick are byte-equal; the
    tagged office's directory record gains exactly its tag."""
    db_plain = clinic_golden.make_session(str(tmp_path / "o-plain.db"))
    db_tagged = clinic_golden.make_session(str(tmp_path / "o-tagged.db"))
    try:
        plain_data = clinic_golden.build_clinic(db_plain)
        tagged_data = clinic_golden.build_clinic(db_tagged)
        B.backfill_db(db_tagged, org_id=tagged_data["org"].id,
                      map_data=_map(*(_auto(name, name,
                                            "subspecialty" if name == "Sleep Medicine"
                                            else "service")
                                      for name in FICTIONAL_TAGS)),
                      execute=True, ledger_path=str(tmp_path / "o-ledger.json"),
                      out=lambda line: None)
        for url in ("/subspecialties",
                    "/directory/search?subspecialties=Sleep%20Medicine"):
            before = _extra_read(db_plain, plain_data, url)
            after = _extra_read(db_tagged, tagged_data, url)
            assert (before.status_code, after.status_code) == (200, 200)
            assert after.text == before.text
        office_url = (f"/directory/offices/{tagged_data['offices']['cardio_north'].id}")
        before = _extra_read(
            db_plain, plain_data,
            f"/directory/offices/{plain_data['offices']['cardio_north'].id}")
        after = _extra_read(db_tagged, tagged_data, office_url)
        assert (before.status_code, after.status_code) == (200, 200)
        before_body, after_body = json.loads(before.text), json.loads(after.text)
        assert before_body["tags"] == []
        assert len(after_body["tags"]) == 1
        entry = after_body["tags"][0]
        assert entry["tag"]["name"] == "Sleep Medicine"
        assert entry["tag"]["type"] == "subspecialty"
        assert entry["tag"]["abbreviation"] == ""
        assert {k: v for k, v in before_body.items() if k != "tags"} == \
            {k: v for k, v in after_body.items() if k != "tags"}
    finally:
        db_plain.close()
        db_tagged.close()


def test_execute_undo_roundtrip_restores_every_golden_read(tmp_path):
    """Execute (Sleep Medicine tag + link + switch on), then undo from the
    ledger: every read byte-equal again, the switch off, nothing left."""
    plain = _captured(tmp_path, "plain.db")
    assert plain == json.loads(GOLDEN.read_text(encoding="utf-8"))
    db = clinic_golden.make_session(str(tmp_path / "roundtrip.db"))
    try:
        data = clinic_golden.build_clinic(db)
        ledger = str(tmp_path / "golden.json")
        B.backfill_db(db, org_id=data["org"].id,
                      map_data=_map(_auto("Sleep Medicine", "Sleep Medicine",
                                          "subspecialty")),
                      execute=True, ledger_path=ledger,
                      out=lambda line: None)
        assert db.get(Organization, data["org"].id).typed_tags is True
        # Sleep Medicine (map) + Physical Therapy and Speech Therapy
        # (tokens, neither in this map).
        assert db.query(Tag).filter(Tag.org_id == data["org"].id).count() == 3
        payload = json.loads(Path(ledger).read_text(encoding="utf-8"))
        assert payload["dry_run"] is False
        B.undo_db(db, payload, out=lambda line: None)
        db.expire_all()
        assert db.get(Organization, data["org"].id).typed_tags is False
        assert db.query(Tag).filter(Tag.org_id == data["org"].id).all() == []
        assert db.query(OfficeTag).filter(
            OfficeTag.org_id == data["org"].id).all() == []
        assert clinic_golden.capture(db, data) == plain
    finally:
        db.close()
