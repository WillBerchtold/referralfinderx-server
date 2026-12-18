"""Guard: no source file pairs a delete with a `core_source_id` null test, so no sweep by
`core_source_id IS NULL` can take an office a clinic added.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_source_file_deletes_offices_by_a_null_core_source_id():
    """Guard: no script or app module outside tests pairs a delete with a `core_source_id` null
    test, so no sweep by `core_source_id IS NULL` can take an added office; a new one fails here and its author decides
    on purpose (a real clinic is skipped)."""
    null_test = re.compile(r"core_source_id\s+IS\s+NULL|core_source_id\s*==\s*None|core_source_id\.is_\(\s*None\s*\)",
                           re.I)
    delete = re.compile(r"\bdelete\b", re.I)
    files = [p for p in list(ROOT.glob("*.py")) + list((ROOT / "tools").glob("*.py")) + list((ROOT / "app").rglob("*.py"))]
    flagged = []
    for path in files:
        source = path.read_text(encoding="utf-8", errors="replace")
        for match in null_test.finditer(source):
            window = source[max(0, match.start() - 600): match.end() + 600]
            if delete.search(window):
                flagged.append(f"{path.relative_to(ROOT)}:{source.count(chr(10), 0, match.start()) + 1}")
    assert flagged == [], f"a delete near a null core_source_id test: {flagged}"
