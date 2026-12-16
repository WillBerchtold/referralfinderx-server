"""The reserved home_health office kind is lifted only for an office
whose specialty is Home Health; every other use of the kind stays. One helper (app/reserved_lifts.py), read by
app/reserved_read.py. Fixture data only."""
from __future__ import annotations

import json
from pathlib import Path

from app import reserved_lifts, reserved_read

RESERVED = Path(reserved_lifts.RESERVED_FILE)


def test_the_switch_file_records_the_lift_and_keeps_the_kind_reserved():
    doc = json.loads(RESERVED.read_text(encoding="utf-8"))
    entry = next(e for e in doc["entries"] if e["name"] == "home_health")
    assert entry["reserved"] is True and "Lifted for an office whose specialty is Home Health" in entry["note"]
    assert set(entry) == {"kind", "name", "reserved", "decided_on", "note"}
    assert reserved_lifts.load_lifts() == {"home_health": frozenset({"home health"})}


def test_the_helper_lifts_only_for_home_health():
    lifts = reserved_lifts.load_lifts()
    assert reserved_lifts.kind_lifted("home_health", ["Cardiology", " home  HEALTH "], lifts)
    assert not reserved_lifts.kind_lifted("home_health", ["Cardiology"], lifts)
    assert not reserved_lifts.kind_lifted("home_health", [], lifts)
    assert not reserved_lifts.kind_lifted("urgent_care", ["Home Health"], lifts)
    assert reserved_lifts.kind_lifts({"entries": []}) == {}


def test_reserved_read_never_hides_home_health():
    assert not reserved_read.is_reserved_name("Home Health")
    names = reserved_read._parse({
        "entries": [{"kind": "office_kind", "name": "home_health", "reserved": True}],
        "office_kind_specialties": {"Home Health": "home_health", "Home Care": "home_health"},
        "office_kind_lifts": {"home_health": {"specialties": ["Home Health"]}}})
    assert names == frozenset({"home care"})
