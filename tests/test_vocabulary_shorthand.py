"""The shorthand rule, as the app reads it: `app/vocabulary_shorthand.py` and the committed `app/vocabulary.json`.

Slash joints resolve in every spacing, "Sleep" is a specialty spelling of Sleep Medicine, and a joint the vocabulary
does not make stays unresolved. Fictional data only: the names are the vocabulary's own.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"


# ---------------------------------------------------------------------------
# The module.
# ---------------------------------------------------------------------------


def test_the_module_and_its_split_result_exist():
    """`app/vocabulary_shorthand.py` has `split` and a `Split` with parts, joint_ok and why."""
    from app import vocabulary_shorthand as shorthand

    assert callable(shorthand.split)
    names = set(getattr(shorthand.Split, "_fields", None) or [f.name for f in dataclasses.fields(shorthand.Split)])
    assert {"parts", "joint_ok", "why"} <= names


# ---------------------------------------------------------------------------
# The spacings of a slash joint; "Sleep".
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["Pulm/Sleep", "Pulm / Sleep", "Pulm/ Sleep", "Pulm /Sleep"])
def test_pulm_sleep_in_every_spacing_resolves_to_both_specialties(typed):
    """Lookup of "Pulm/Sleep", "Pulm / Sleep", "Pulm/ Sleep" and "Pulm /Sleep" is [Pulmonology, Sleep
    Medicine] (in the committed vocabulary the app reads)."""
    from app import vocabulary

    assert [c for _k, c in vocabulary.lookup("specialty", typed)] == ["Pulmonology", "Sleep Medicine"]


@pytest.mark.parametrize("joint,parts", [
    ("PT/OT", ["Physical Therapy", "Occupational Therapy"]), ("OT/PT", ["Occupational Therapy", "Physical Therapy"]),
    ("Hematology/Oncology", ["Hematology", "Oncology"]),
    ("Pulmonology/Sleep Medicine", ["Pulmonology", "Sleep Medicine"]),
])
def test_every_existing_slash_joint_also_resolves_in_its_other_spacings(joint, parts):
    """The listed slash joints get the three other spacings as spellings too."""
    from app import vocabulary

    left, right = joint.split("/")
    for spaced in (f"{left} / {right}", f"{left}/ {right}", f"{left} /{right}"):
        assert [c for _k, c in vocabulary.lookup("specialty", spaced)] == parts, spaced


def test_sleep_is_a_specialty_spelling_of_sleep_medicine_and_the_subspecialty_is_unchanged():
    """"Sleep" resolves as a specialty to Sleep Medicine (today only a subspecialty spelling); as a subspecialty
    it still resolves exactly as before."""
    from app import vocabulary

    assert vocabulary.lookup("specialty", "Sleep") == [("specialty:sleep-medicine", "Sleep Medicine")]
    assert vocabulary.lookup("subspecialty", "Sleep") == [("subspecialty:sleep-medicine", "Sleep Medicine")]


# ---------------------------------------------------------------------------
# An "and" join is never split.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# What is not joined.
# ---------------------------------------------------------------------------


def test_ear_nose_throat_ent_slash_otolaryngology_is_a_spelling_not_a_joint():
    """"Ear, Nose & Throat (ENT) / Otolaryngology" (all parts the same entry) resolves to the one entry
    Otolaryngology (ENT) and no joint of that name exists (committed vocabulary)."""
    import json as _json

    from app import vocabulary

    name = "Ear, Nose & Throat (ENT) / Otolaryngology"
    assert vocabulary.lookup("specialty", name) == [("specialty:otolaryngology-ent", "Otolaryngology (ENT)")]
    entries = _json.loads((APP / "vocabulary.json").read_text(encoding="utf-8"))["entries"]
    assert not [e for e in entries if e["canonical"] == name]


# ---------------------------------------------------------------------------
# What a generated joint is.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Deterministic.
# ---------------------------------------------------------------------------


