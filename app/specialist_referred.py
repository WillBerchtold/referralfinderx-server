"""Specialties usually referred by a specialist.

The list is the engine's `vocab/specialist_referred.json`, byte-copied to
`app/vocabulary_sources/specialist_referred.json` beside `reserved.json` (the
same pattern: engine-owned, never edited here; `tests/test_specialist_referred.py`
pins its sha256). Such a specialty is never hidden: every specialty object the
app reads carries

    specialist_referred: {"referred_by": str, "note": str} | null

where `note` is the file's sentence with `{referred_by}` filled in, exactly
"Usually referred by a specialist ({referred_by})". The app shows it quietly
wherever a specialty is chosen or read.

Matching, one rule for every caller (`for_name`):
- by name: the entry's `name` or any of its `also_named`, ignoring case and
  runs of spaces;
- by key: the vocabulary key (`subspecialty:neuro-ophthalmology`) a caller
  already holds, or the key the name itself resolves to in vocabulary.json
  (its canonical name or a spelling it `replaces`, as a specialty, a
  subspecialty or a procedure; a joint name never matches, so "Cardiology &
  Electrophysiology" does not read as specialist-only).
The file's `not_yet_in_vocabulary` names are not entries yet (the engine adds
them once the vocabulary has them), so they never match.

No clinic-kind field exists on an organization (`kind` is tenant/core,
`purpose` clinic/demo/scan), so the field is sent to every clinic.

A file that will not parse keeps the last good list (logged once); a missing
file reads as an empty list, or keeps the last good list if it goes away while
running (no notes lost mid-run, nothing breaks; logged once at error level).
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional

from . import vocabulary

logger = logging.getLogger(__name__)

SPECIALIST_REFERRED_FILE = (
    Path(__file__).resolve().parent / "vocabulary_sources" / "specialist_referred.json")

# The sentence template. The file carries the same template; a file whose template
# differs is refused (the last good list stays) so the contract cannot drift.
NOTE_TEMPLATE = "Usually referred by a specialist ({referred_by})"

# The vocabulary kinds a name is resolved through for a key match.
_KEY_KINDS = ("specialty", "subspecialty", "procedure")

_lock = threading.Lock()
_EMPTY = {"by_key": {}, "by_name": {}}
_cache: dict = {"path": None, "stamp": None, "index": _EMPTY}
# The stamp while the file is missing, so the error is logged once, not per read.
_MISSING = "missing"


def _norm(text) -> str:
    return " ".join(str(text or "").split()).lower()


def _parse(doc: dict) -> dict:
    """{"by_key": {key: field}, "by_name": {normalized name: field}}."""
    template = doc.get("note")
    if template != NOTE_TEMPLATE:
        raise ValueError("specialist_referred.json note is not the R4 sentence")
    by_key: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    for e in doc.get("entries") or []:
        if not isinstance(e, dict):
            raise ValueError("an entry is not an object")
        referred_by = " ".join(str(e.get("referred_by") or "").split())
        key = str(e.get("key") or "").strip()
        if not referred_by or not key:
            raise ValueError("an entry lacks key or referred_by")
        field = {"referred_by": referred_by, "note": template.replace("{referred_by}", referred_by)}
        by_key.setdefault(key, field)
        for name in [e.get("name"), *(e.get("also_named") or [])]:
            n = _norm(name)
            if n:
                by_name.setdefault(n, field)
    return {"by_key": by_key, "by_name": by_name}


def _index(path: Optional[Path] = None) -> dict:
    """The parsed list, re-read when the file changes."""
    path = Path(path) if path is not None else SPECIALIST_REFERRED_FILE
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        with _lock:
            if _cache["path"] != path:
                _cache.update(path=path, stamp=None, index=_EMPTY)
            if _cache["stamp"] != _MISSING:
                # Logged once per disappearance (not on every read): without
                # the file the note can vanish everywhere, so it must show.
                logger.error("specialist_referred.json is missing (%s); %s", path,
                             "the last good list stays in use" if _cache["index"]["by_key"]
                             else "no specialty carries the specialist note until it is back")
                _cache["stamp"] = _MISSING
            return _cache["index"]
    with _lock:
        if _cache["path"] != path or _cache["stamp"] != stamp:
            try:
                parsed = _parse(json.loads(Path(path).read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.error("specialist_referred.json could not be read; the last good list stays in use")
                parsed = _cache["index"] if _cache["path"] == path else _EMPTY
            _cache.update(path=path, stamp=stamp, index=parsed)
        return _cache["index"]


def _key_for(name: str) -> list[str]:
    """The vocabulary keys `name` names exactly (no joint expansion)."""
    vocab = vocabulary.load()
    keys = []
    for kind in _KEY_KINDS:
        key = vocab.exact_key(kind, name)
        if key is not None:
            keys.append(key)
    return keys


def for_name(name, key: Optional[str] = None, *, path: Optional[Path] = None) -> Optional[dict]:
    """The field for one specialty object: `{"referred_by", "note"}` or None.
    A fresh dict each call, so a caller may keep or change it safely."""
    index = _index(path)
    if not index["by_key"]:
        return None
    found = None
    if key:
        found = index["by_key"].get(str(key).strip())
    if found is None:
        found = index["by_name"].get(_norm(name))
    if found is None and _norm(name):
        for k in _key_for(str(name)):
            found = index["by_key"].get(k)
            if found is not None:
                break
    return dict(found) if found is not None else None


def reset_cache_for_tests() -> None:
    """Test-only: forces the next read to re-parse from disk."""
    with _lock:
        _cache.update(path=None, stamp=None, index=_EMPTY)
