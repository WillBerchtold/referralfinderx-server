"""The insurer aliases file stays: tools/standard_lists_map_proof.py reads it.
"""
from __future__ import annotations

import json
from pathlib import Path

ALIASES = Path(__file__).resolve().parent.parent / "app" / "vocabulary_sources" / "insurer-aliases.json"


def test_the_aliases_file_exists_and_is_json_naming_nfp():
    """`app/vocabulary_sources/insurer-aliases.json` exists, parses, and carries the NFP abbreviation for the
    Northfield Health Plan."""
    assert ALIASES.is_file()
    doc = json.loads(ALIASES.read_text(encoding="utf-8"))
    flat = json.dumps(doc).lower()
    assert "nfp" in flat and "northfield health plan" in flat
