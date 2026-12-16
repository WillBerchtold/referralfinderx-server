"""Office-kind lifts in the reserved switch file.

`app/vocabulary_sources/reserved.json` (byte copy of the engine's `vocab/reserved.json`) keeps the
`home_health` office kind reserved, and records in `office_kind_lifts` the specialties for which a kind is
lifted: an office whose specialty is Home Health is not reserved by that kind. Every other use of the kind
stays as it is.

The one helper every API reader of a reserved office kind uses (`app/reserved_read.py`). Standard library
only.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Mapping

RESERVED_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "reserved.json"


def _norm(name) -> str:
    return " ".join(str(name or "").split()).lower()


def _kind_key(kind) -> str:
    return _norm(kind).replace(" ", "_")


def kind_lifts(doc) -> dict[str, frozenset]:
    """A reserved.json document -> {office kind key: normalized specialty names that lift it}.
    A document without `office_kind_lifts` (an older file) lifts nothing."""
    raw = doc.get("office_kind_lifts") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, frozenset] = {}
    for kind, rule in raw.items():
        names = rule.get("specialties") if isinstance(rule, Mapping) else None
        if not isinstance(names, list):
            raise ValueError(f"office_kind_lifts[{kind!r}] has no specialties list")
        out[_kind_key(kind)] = frozenset(n for n in (_norm(x) for x in names) if n)
    return out


def load_lifts(path: Path | str = RESERVED_FILE) -> dict[str, frozenset]:
    return kind_lifts(json.loads(Path(path).read_text(encoding="utf-8")))


def kind_lifted(kind, specialty_names: Iterable, lifts: Mapping[str, frozenset]) -> bool:
    """True when the office kind is lifted for an office naming these specialties (any one is enough:
    an office whose specialty is Home Health is that agency, whatever else it names)."""
    allowed = lifts.get(_kind_key(kind))
    if not allowed:
        return False
    return any(_norm(n) in allowed for n in specialty_names or ())


def lifted_specialty_names(lifts: Mapping[str, frozenset]) -> frozenset:
    """Every specialty name some lift names (normalized)."""
    out: set = set()
    for names in lifts.values():
        out |= names
    return frozenset(out)
