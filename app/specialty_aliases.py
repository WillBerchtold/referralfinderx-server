"""The reviewed name list's loader.

`app/specialty_aliases.json` is the reviewed list itself. This module only
reads it, validates it against every rule of the name list, and keeps it
live: parsed once per process, and again whenever
the file's modification time or size changes, so a replaced file reaches the
next search with no restart and no data migration. A file that fails the
rules at run time is logged once and the last good list stays in use (an
empty list at start-up, before any file has ever parsed).

Nothing here computes a match -- that is `app/directory_search.names_for`,
which reads `load().entries` to build its reverse index. This module only
loads and validates.

FROZEN LIST: the live `specialty_aliases.json` was regenerated (`Hematology/Oncology` changed
from an `other_spelling` of "Hematology and Oncology" to a joint name of
Hematology + Oncology; GI, Gastro, Ortho and others added), which moved the
narrow name set. An organization with specialty links off
(`release1_search_applies` false) must search exactly as it did before, so
`app/specialty_aliases_held.json` is a frozen copy of the earlier file
-- never regenerated; its names never change -- and every narrow read (`names_for` with
`widen=False`) loads it through `load_held`, the same loader and validator
below (fail closed on a bad file, like the live list).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path(__file__).resolve().parent / "specialty_aliases.json"

HELD_DEFAULT_PATH = Path(__file__).resolve().parent / "specialty_aliases_held.json"

MAX_NAME_LENGTH = 80

# The kinds an entry may have: "an abbreviation, a short form,
# another spelling, another name, or a joint name of two or three
# specialties."
ENTRY_KINDS = {"abbreviation", "short_form", "other_spelling", "other_name", "joint_name"}


def normalise(name: str) -> str:
    """Lower-cased, trimmed, with runs of spaces collapsed to one -- the name
    rule, used both for equality and for the
    "unique after normalizing" and "no chains" checks."""
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


@dataclass(frozen=True)
class AliasEntry:
    name: str
    stands_for: tuple
    kind: str = ""
    read_by: str = ""
    decided: str = ""


@dataclass(frozen=True)
class NotSameEntry:
    name: str
    near: str
    why: str = ""
    read_by: str = ""
    decided: str = ""


@dataclass(frozen=True)
class AliasList:
    entries: tuple = ()
    not_same: tuple = ()


_EMPTY = AliasList()


class InvalidAliasFile(ValueError):
    """The file's shape, or one of its entries, breaks a rule of the name list."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise InvalidAliasFile(message)


def validate(data) -> AliasList:
    """`data` (already JSON-parsed) checked against every rule of the
    name list. Raises InvalidAliasFile, with a plain-words reason, on the
    first violation. Returns the validated, immutable AliasList."""
    _require(isinstance(data, dict), "the file must hold a JSON object")
    raw_entries = data.get("entries", [])
    raw_not_same = data.get("not_same", [])
    _require(isinstance(raw_entries, list), "'entries' must be a list")
    _require(isinstance(raw_not_same, list), "'not_same' must be a list")

    entries: list[AliasEntry] = []
    entry_name_keys: dict[str, str] = {}
    for raw in raw_entries:
        _require(isinstance(raw, dict), "each entry must be an object")
        name = raw.get("name", "")
        stands_for = raw.get("stands_for", [])
        _require(isinstance(name, str) and name.strip(), "an entry's name must be a non-empty string")
        _require("," not in name, f"{name!r}: a name may not hold a comma (it must work as a subspecialty token)")
        _require(len(name) <= MAX_NAME_LENGTH, f"{name!r}: a name may be at most {MAX_NAME_LENGTH} characters")
        key = normalise(name)
        _require(key not in entry_name_keys,
                  f"{name!r}: not unique after normalising (also {entry_name_keys.get(key)!r})")
        entry_name_keys[key] = name
        _require(
            isinstance(stands_for, list) and 1 <= len(stands_for) <= 3,
            f"{name!r}: must stand for exactly one specialty, or a joint name of two or three",
        )
        _require(
            all(isinstance(s, str) and s.strip() for s in stands_for),
            f"{name!r}: every stands_for value must be a non-empty string",
        )
        kind = raw.get("kind", "")
        _require(kind in ENTRY_KINDS, f"{name!r}: kind {kind!r} is not one of {sorted(ENTRY_KINDS)}")
        _require(bool(raw.get("read_by")), f"{name!r}: read_by is required")
        _require(bool(raw.get("decided")), f"{name!r}: decided is required")
        entries.append(AliasEntry(
            name=name, stands_for=tuple(stands_for), kind=kind,
            read_by=raw.get("read_by", ""), decided=raw.get("decided", ""),
        ))

    # No chains: no entry's own name may also sit as another entry's target,
    # which would let a search follow alias -> alias -> specialty.
    for e in entries:
        for s in e.stands_for:
            _require(
                normalise(s) not in entry_name_keys,
                f"{s!r} is both a specialty target and another entry's own name -- that would chain",
            )

    not_same: list[NotSameEntry] = []
    not_same_pair_keys: dict[tuple, tuple] = {}
    for raw in raw_not_same:
        _require(isinstance(raw, dict), "each not_same row must be an object")
        name = raw.get("name", "")
        near = raw.get("near", "")
        _require(isinstance(name, str) and name.strip(), "a not_same row's name must be a non-empty string")
        _require(isinstance(near, str) and near.strip(), f"{name!r}: near is required")
        pair_key = (normalise(name), normalise(near))
        _require(
            pair_key not in not_same_pair_keys,
            f"{name!r} near {near!r}: not unique in not_same (also {not_same_pair_keys.get(pair_key)!r})",
        )
        not_same_pair_keys[pair_key] = (name, near)
        _require(pair_key[0] not in entry_name_keys, f"{name!r}: a not_same name may never also be an entry")
        _require(bool(raw.get("read_by")), f"{name!r}: read_by is required")
        _require(bool(raw.get("decided")), f"{name!r}: decided is required")
        not_same.append(NotSameEntry(
            name=name, near=near, why=raw.get("why", ""),
            read_by=raw.get("read_by", ""), decided=raw.get("decided", ""),
        ))

    return AliasList(entries=tuple(entries), not_same=tuple(not_same))


class _Loader:
    """One process-wide cache, keyed on the path so a test can point it at
    tmp_path without disturbing another test's cache."""

    def __init__(self) -> None:
        self._path: Optional[Path] = None
        self._stat_key: Optional[tuple] = None
        self._cached: AliasList = _EMPTY

    def load(self, path: Optional[Path] = None) -> AliasList:
        path = Path(path) if path is not None else DEFAULT_PATH
        try:
            st = path.stat()
        except OSError:
            if self._path != path:
                self._path, self._stat_key, self._cached = path, None, _EMPTY
            return self._cached
        stat_key = (st.st_mtime_ns, st.st_size)
        if self._path == path and self._stat_key == stat_key:
            return self._cached
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            parsed = validate(data)
        except Exception as exc:  # noqa: BLE001 -- a bad file must never break a search
            logger.warning(
                "specialty_aliases.json at %s failed to load (%s); keeping the last good list", path, exc,
            )
            self._path, self._stat_key = path, stat_key
            return self._cached
        self._path, self._stat_key, self._cached = path, stat_key, parsed
        return parsed


_loader = _Loader()

_held_loader = _Loader()


def load(path: Optional[Path] = None) -> AliasList:
    """The current AliasList for `path` (default: this module's own
    specialty_aliases.json), reparsed only when the file's mtime or size has
    changed since the last call. See the module docstring."""
    return _loader.load(path)


def load_for(db, org_id: str) -> AliasList:
    """The alias list for one organization: the
    live list where `specialty_links.release1_search_applies(db, org_id)`,
    else the frozen list. Every per-clinic alias reader routes
    through this -- search, counts, `left_behind`, the person page, and the
    label nudges -- so an organization with links off reads the frozen list everywhere and one
    with links on the live list everywhere."""
    from . import specialty_links  # local import: keeps this loader importable on its own
    if specialty_links.release1_search_applies(db, org_id):
        return load()
    return load_held()


def load_held(path: Optional[Path] = None) -> AliasList:
    """The frozen AliasList (default: this module's own
    specialty_aliases_held.json), through the same loader and validator as
    `load` -- a bad frozen file fails closed to the last good list, never to
    the live list. A separate cache, so alternating narrow and widened reads
    never thrash each other. See the module docstring."""
    return _held_loader.load(path if path is not None else HELD_DEFAULT_PATH)


def reset_cache_for_tests() -> None:
    """Test-only: forces the next load() to re-read from disk, so a test that
    writes a second file to the same path is not served the first one's
    cache."""
    global _loader, _held_loader
    _loader = _Loader()
    _held_loader = _Loader()
