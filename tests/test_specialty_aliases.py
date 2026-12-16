"""The specialty alias loader, and every rule an entry or a not_same row must obey."""
from __future__ import annotations

import json
import time

import pytest

from app import specialty_aliases


def _good_payload():
    return {
        "entries": [
            {"name": "PT", "stands_for": ["Physical Therapy"], "kind": "abbreviation",
             "read_by": "test", "decided": "2026-09-24"},
            {"name": "PT/OT", "stands_for": ["Physical Therapy", "Occupational Therapy"],
             "kind": "joint_name", "read_by": "test", "decided": "2026-09-24"},
        ],
        "not_same": [
            {"name": "Allergy Immunotherapy", "near": "Allergy", "why": "a treatment, not the specialty",
             "read_by": "test", "decided": "2026-09-24"},
        ],
    }


def test_committed_file_obeys_every_rule():
    """The committed app/specialty_aliases.json is itself valid:
    every entry and not_same pair obeys the rules.

    not_same is 22: it includes "Orthotics" near "Orthopedics" and "Orthotics" near
    "Orthotics and Prosthetics" (a second, distinct pair under the same name;
    not_same rows are unique by the normalized (name, near) pair, not by name
    alone), Male Infertility, and Home Behavioral Health.

    Entries are 63: GI, Gastro, Ortho, OT/PT, two Pulmonology/Sleep joints,
    Hematology and Oncology (Hematology/Oncology is a joint_name), Cardio, BH,
    HemaOnc, Hospice/Palliative, Pulm/Sleep, Special Care Dentistry, and the
    search aliases of the vocabulary ("Ear, Nose & Throat (ENT)" holds a comma,
    so it is a vocabulary spelling only)."""
    data = json.loads(specialty_aliases.DEFAULT_PATH.read_text(encoding="utf-8"))
    result = specialty_aliases.validate(data)
    assert len(result.entries) == 63
    assert len(result.not_same) == 22
    pairs = {(r.name, r.near) for r in result.not_same}
    assert ("Orthotics", "Orthopedics") in pairs
    assert ("Orthotics", "Orthotics and Prosthetics") in pairs


def test_valid_file_loads(tmp_path):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(_good_payload()), encoding="utf-8")
    result = specialty_aliases.load(path)
    assert {e.name for e in result.entries} == {"PT", "PT/OT"}
    assert result.not_same[0].name == "Allergy Immunotherapy"


# --- Rule-by-rule failures, each with a failing example -------------------

def test_entry_name_may_not_hold_a_comma():
    bad = _good_payload()
    bad["entries"][0]["name"] = "PT, OT"
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_entry_name_length_cap():
    bad = _good_payload()
    bad["entries"][0]["name"] = "x" * 81
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_entry_name_unique_after_normalising():
    bad = _good_payload()
    bad["entries"].append({"name": "pt", "stands_for": ["Physical Therapy"], "kind": "abbreviation",
                            "read_by": "test", "decided": "2026-09-24"})
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_stands_for_between_one_and_three():
    bad = _good_payload()
    bad["entries"][0]["stands_for"] = ["A", "B", "C", "D"]
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)

    bad2 = _good_payload()
    bad2["entries"][0]["stands_for"] = []
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad2)


def test_no_chains_a_name_may_not_also_be_a_target():
    bad = {
        "entries": [
            {"name": "Physiotherapy", "stands_for": ["Physical Therapy"], "kind": "other_name",
             "read_by": "test", "decided": "2026-09-24"},
            {"name": "PT", "stands_for": ["Physiotherapy"], "kind": "abbreviation",
             "read_by": "test", "decided": "2026-09-24"},
        ],
        "not_same": [],
    }
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_kind_must_be_one_of_the_named_kinds():
    bad = _good_payload()
    bad["entries"][0]["kind"] = "clinic_shorthand"
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_read_by_and_decided_required():
    bad = _good_payload()
    del bad["entries"][0]["read_by"]
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)

    bad2 = _good_payload()
    del bad2["entries"][0]["decided"]
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad2)


def test_not_same_name_may_never_also_be_an_entry():
    bad = _good_payload()
    bad["not_same"][0]["name"] = "PT"  # PT is already an entry's name
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_not_same_requires_near_read_by_and_decided():
    bad = _good_payload()
    del bad["not_same"][0]["near"]
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_not_same_unique_after_normalising():
    bad = _good_payload()
    bad["not_same"].append({"name": "allergy immunotherapy", "near": "Allergy", "why": "dup",
                             "read_by": "test", "decided": "2026-09-24"})
    with pytest.raises(specialty_aliases.InvalidAliasFile):
        specialty_aliases.validate(bad)


def test_not_same_same_name_different_near_is_accepted():
    """A not_same row is unique by the normalized (name, near) pair, not by
    name alone: the same name may appear twice with two different nears."""
    good = _good_payload()
    good["not_same"].append({"name": "Allergy Immunotherapy", "near": "Immunology",
                              "why": "a different, related specialty", "read_by": "test",
                              "decided": "2026-09-24"})
    result = specialty_aliases.validate(good)
    pairs = {(r.name, r.near) for r in result.not_same}
    assert ("Allergy Immunotherapy", "Allergy") in pairs
    assert ("Allergy Immunotherapy", "Immunology") in pairs


def test_not_same_same_pair_twice_is_refused():
    """The same (name, near) pair repeated is refused, naming both."""
    bad = _good_payload()
    bad["not_same"].append({"name": "Allergy Immunotherapy", "near": "allergy", "why": "dup pair",
                             "read_by": "test", "decided": "2026-09-24"})
    with pytest.raises(specialty_aliases.InvalidAliasFile) as excinfo:
        specialty_aliases.validate(bad)
    assert "Allergy Immunotherapy" in str(excinfo.value)
    assert "Allergy" in str(excinfo.value)


# --- The loader itself: keeps the last good list, picks up a changed file --

def test_loader_keeps_last_good_list_when_file_turns_bad(tmp_path):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(_good_payload()), encoding="utf-8")
    first = specialty_aliases.load(path)
    assert len(first.entries) == 2

    time.sleep(0.01)
    path.write_text("{not valid json", encoding="utf-8")
    second = specialty_aliases.load(path)
    assert second is first  # the last good list stays in use


def test_loader_picks_up_a_changed_file_with_no_restart(tmp_path):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(_good_payload()), encoding="utf-8")
    first = specialty_aliases.load(path)
    assert {e.name for e in first.entries} == {"PT", "PT/OT"}

    time.sleep(0.01)
    changed = _good_payload()
    changed["entries"].append({"name": "Speech", "stands_for": ["Speech Therapy"], "kind": "short_form",
                                "read_by": "test", "decided": "2026-09-24"})
    path.write_text(json.dumps(changed), encoding="utf-8")
    second = specialty_aliases.load(path)
    assert {e.name for e in second.entries} == {"PT", "PT/OT", "Speech"}


def test_missing_file_is_an_empty_list(tmp_path):
    result = specialty_aliases.load(tmp_path / "does-not-exist.json")
    assert result.entries == ()
    assert result.not_same == ()


def test_names_for_reads_the_committed_file():
    from app.directory_search import names_for
    assert names_for("Allergy") == {"Allergy", "Allergy and Immunology"}
    assert names_for("Neurology") == {"Neurology"}


def test_names_for_includes_reviewed_list_names(tmp_path, monkeypatch):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(_good_payload()), encoding="utf-8")
    monkeypatch.setattr(specialty_aliases, "DEFAULT_PATH", path)
    # The narrow names read the frozen held list.
    monkeypatch.setattr(specialty_aliases, "HELD_DEFAULT_PATH", path)
    specialty_aliases.reset_cache_for_tests()

    from app.directory_search import names_for
    assert names_for("Physical Therapy") == {"Physical Therapy", "PT", "PT/OT"}
