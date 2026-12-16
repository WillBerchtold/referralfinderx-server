"""`standard_map.name_key` folds typographic punctuation as the data engine's display key does (curly and straight
apostrophes and quotes, and the dashes), and the fold changes no existing mapping, checked on the API's own
vendored reference tree and insurer aliases."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

import pytest

from app import standard_map as sm

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "app" / "data" / "insurance" / "insurance-tree-sample.1.json"
ALIASES = ROOT / "app" / "vocabulary_sources" / "insurer-aliases.json"

_OLD_DASHES = re.compile(r"\s*[—–-]\s*")


def old_name_key(text: str) -> str:
    """name_key before the fold: case, spacing and the three dashes only."""
    return " ".join(_OLD_DASHES.sub(" - ", (text or "").strip().lower()).split())


# ---- the fold itself ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("variant", [
    "Hollin's Cove Health",          # straight
    "Hollin’s Cove Health",          # curly right
    "Hollin‘s Cove Health",          # curly left
    "Hollinʼs Cove Health",          # modifier letter apostrophe
    "  HOLLIN’S   cove health ",     # case and spacing
])
def test_apostrophes_fold_to_one_key(variant):
    assert sm.name_key(variant) == "hollin's cove health"


@pytest.mark.parametrize("variant", [
    "Ashcombe - Medicare",     # hyphen
    "Ashcombe – Medicare",     # en dash
    "Ashcombe — Medicare",     # em dash
    "Ashcombe–Medicare",       # en dash, no spaces
    "Ashcombe—Medicare",       # em dash, no spaces
    "Ashcombe-Medicare",       # hyphen, no spaces
    "Ashcombe ‐ Medicare",     # Unicode hyphen
    "Ashcombe − Medicare",     # minus sign
])
def test_dashes_fold_to_one_key(variant):
    assert sm.name_key(variant) == "ashcombe - medicare"


def test_quotes_fold_and_letters_do_not():
    assert sm.name_key("“Senior Crest”") == sm.name_key('"Senior Crest"')
    assert sm.name_key("Hollins Cove") != sm.name_key("Hollin's Cove")
    assert sm.name_key("Ashcombe Medicare") != sm.name_key("Ashcombe - Medicare")
    assert sm.name_key(None) == "" and sm.name_key("") == ""


def test_curly_option_maps_to_the_same_class_as_the_straight_one():
    lines = {"insurers": {}, "single_line": {}, "map": {
        "Hollin’s Cove Health": {"line": "hollins-cove.commercial"}}}
    ref = {"version": "t", "lines": [{"id": "hollins-cove.commercial", "insurer": "Hollin's Cove Health",
                                      "line": "Commercial", "name": "Hollin's Cove Health — Commercial",
                                      "kind": "carrier", "states": []}]}
    inputs = sm.InsuranceInputs.build(ref, lines, {}, {})
    straight = inputs.map.get(sm.name_key("Hollin's Cove Health"))
    curly = inputs.map.get(sm.name_key("Hollin’s Cove Health"))
    assert straight is not None and straight is curly


# ---- no existing mapping changes ----------------------------------------------------------------------------------

def _collisions(names) -> dict:
    """Groups of distinct names that share one name_key but did not share one before the fold."""
    by_new: dict[str, set] = defaultdict(set)
    for n in names:
        by_new[sm.name_key(n)].add(n)
    return {k: sorted(v) for k, v in by_new.items() if len({old_name_key(n) for n in v}) > 1}


def test_reference_tree_names_do_not_collide_after_the_fold():
    doc = json.loads(REFERENCE.read_text(encoding="utf-8"))
    ref = sm.Reference.from_doc(doc)          # refuses a duplicate name by name_key
    assert len(ref.lines) > 10
    assert _collisions([ln.name for ln in ref.lines]) == {}
    assert _collisions([ln.insurer for ln in ref.lines]) == {}
    for ln in ref.lines:
        assert ref.find(ln.name) is ln
        assert sm.name_key(ln.name) == old_name_key(ln.name)    # no reference name changes key at all


def test_api_insurer_aliases_do_not_collide_after_the_fold():
    entries = json.loads(ALIASES.read_text(encoding="utf-8")).get("entries") or ()
    names = [e["name"] for e in entries]
    assert names
    assert _collisions(names) == {}


