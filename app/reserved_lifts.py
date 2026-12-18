"""Office-kind lifts in the hidden-categories list.

A hidden office kind can be lifted for offices whose specialty is one of those the list's `office_kind_lifts`
names (for example a home_health kind hidden except for an office whose specialty is Home Health). The shipped list
is empty, so nothing is hidden and nothing needs lifting; see app/reserved_read.py.

The one helper every reader of a hidden office kind uses. Standard library only.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

RESERVED_FILE = Path(__file__).resolve().parent / "vocabulary_sources" / "reserved.json"
SETTING = "RESERVED_CATEGORIES_FILE"


def _norm(name) -> str:
    return " ".join(str(name or "").split()).lower()


def _kind_key(kind) -> str:
    return _norm(kind).replace(" ", "_")


def kind_lifts(doc) -> dict[str, frozenset]:
    """A hidden-categories document -> {office kind key: normalized specialty names that lift it}.
    A document without `office_kind_lifts` lifts nothing."""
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


def load_lifts(path: Path | str | None = None) -> dict[str, frozenset]:
    """The lifts of `path`, else of the list in use (RESERVED_CATEGORIES_FILE, else the shipped empty list)."""
    if path is None:
        raw = os.environ.get(SETTING, "").strip()
        path = raw or RESERVED_FILE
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
