"""Short forms: HemaOnc, Hospice/Palliative and Physiotherapy resolve to the directory's existing names;
Pulm/Sleep splits like the other joints. The held clinics' base list is untouched.

Fictional data only: `.example` hosts, 555 numbers, invented names.
"""
from __future__ import annotations

import json
from pathlib import Path

from app import vocabulary

APP_DIR = Path(__file__).resolve().parent.parent / "app"
ALIAS_BASE = APP_DIR / "vocabulary_sources" / "specialty_aliases.base.json"
DECISIONS = APP_DIR / "vocabulary_decisions.json"
GENERATED = APP_DIR / "specialty_aliases.json"


# ---------------------------------------------------------------------------
# The short forms.
# ---------------------------------------------------------------------------

MAPPED = (("spelling-hemaonc", "HemaOnc", "Hematology and Oncology"),
          ("spelling-hospice-palliative", "Hospice/Palliative", "Hospice and Palliative Care"),
          ("spelling-physiotherapy", "Physiotherapy", "Physical Therapy"))


def test_the_short_forms_map_to_the_directorys_existing_names():
    assert [c for _k, c in vocabulary.lookup("specialty", "HemaOnc")] == ["Hematology", "Oncology"]
    assert vocabulary.lookup("specialty", "HemaOnc") == vocabulary.lookup("specialty", "Hematology and Oncology")
    assert [c for _k, c in vocabulary.lookup("specialty", "Hospice/Palliative")] == ["Hospice and Palliative Care"]
    assert [c for _k, c in vocabulary.lookup("specialty", "physiotherapy")] == ["Physical Therapy"]
    # Pulm/Sleep splits like the other joints.
    assert [c for _k, c in vocabulary.lookup("specialty", "Pulm/Sleep")] == ["Pulmonology", "Sleep Medicine"]
    assert vocabulary.lookup("specialty", "Pulm/Sleep") == vocabulary.lookup("specialty", "Pulmonology/Sleep Medicine")


def test_each_is_a_recorded_entry_and_the_held_list_is_untouched():
    decisions = {r["id"]: r for r in json.loads(DECISIONS.read_text(encoding="utf-8"))}
    generated = {e["name"]: e for e in json.loads(GENERATED.read_text(encoding="utf-8"))["entries"]}
    base = {e["name"] for e in json.loads(ALIAS_BASE.read_text(encoding="utf-8"))["entries"]}
    for rid, spelling, target in MAPPED:
        r = decisions[rid]
        assert r["decided_by"] == "maintainers" and r["decided_on"] == "2026-10-18"
        assert r["text"].startswith(spelling + " is a spelling of ")
        assert r["apply"]["action"] == "add_spelling"
        assert (r["apply"]["spelling"], r["apply"]["target"]) == (spelling, target)
    # The alias file never chains: HemaOnc stands for what the joint "Hematology and Oncology" stands for.
    assert generated["HemaOnc"]["stands_for"] == generated["Hematology and Oncology"]["stands_for"] == [
        "Hematology", "Oncology"]
    assert generated["HemaOnc"]["kind"] == "joint_name"
    assert generated["HemaOnc"]["decided"] == "2026-10-18"
    assert generated["Hospice/Palliative"]["stands_for"] == ["Hospice and Palliative Care"]
    assert generated["Hospice/Palliative"]["decided"] == "2026-10-18"
    assert not {"HemaOnc", "Hospice/Palliative"} & base
    # Physiotherapy was already in the held clinics' reviewed list (Physical Therapy); the
    # vocabulary now agrees and the alias entry stays exactly as reviewed.
    assert "Physiotherapy" in base
    assert generated["Physiotherapy"]["stands_for"] == ["Physical Therapy"]
    assert generated["Physiotherapy"]["decided"] == "2026-09-25"
    # A joint, as the others, never a single spelling.
    assert decisions["joint-pulm-sleep"]["decided_by"] == "maintainers"
    assert decisions["joint-pulm-sleep"]["apply"] == {"action": "joint", "names": ["Pulm/Sleep"],
                                                 "stands_for": ["Pulmonology", "Sleep Medicine"]}
    assert generated["Pulm/Sleep"]["kind"] == "joint_name"
    assert generated["Pulm/Sleep"]["stands_for"] == ["Pulmonology", "Sleep Medicine"]
    assert "Pulm/Sleep" not in base
