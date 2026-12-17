"""The vocabulary file's reader.

`app/vocabulary.json` is a built file (lookup only);
this module only reads it. Parsed once per process, and again whenever the
file's modification time or size changes, so a replaced file reaches the
next lookup with no restart. A file that fails to parse at run time is
logged once and the last good vocabulary stays in use (empty at start-up,
before any file has ever parsed).

An entry is `reserved` (never offered, never a standard pick) only when the hidden-categories list in use names it,
or names a parent of a subspecialty (app/reserved_read.py). That list ships empty, so no entry is reserved unless a
deployment names one; the cache is keyed on the list too.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path(__file__).resolve().parent / "vocabulary.json"

KINDS = ("specialty", "subspecialty", "procedure", "condition", "test",
         "service")
TOKEN_KINDS = ("subspecialty", "procedure", "condition", "test", "service")


def normalise(text: str) -> str:
    """Lower-cased, trimmed, with runs of spaces collapsed to one -- the
    same name rule as specialty_aliases.normalise (no punctuation strip)."""
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


@dataclass(frozen=True)
class Entry:
    key: str
    kind: str
    canonical: str
    abbreviation: str = ""
    rule: str = "canonical"
    stands_for: tuple[str, ...] = ()
    replaces: tuple[str, ...] = ()
    parents: tuple[str, ...] = ()
    not_same: tuple[str, ...] = ()
    look_alikes: tuple[str, ...] = ()
    note: str = ""
    reserved: bool = False


def _entry_from(raw: dict) -> Entry:
    return Entry(
        key=raw["key"], kind=raw["kind"], canonical=raw["canonical"],
        abbreviation=raw.get("abbreviation", ""),
        rule=raw.get("rule", "canonical"),
        stands_for=tuple(raw.get("stands_for", ())),
        replaces=tuple(raw.get("replaces", ())),
        parents=tuple(raw.get("parents", ())),
        not_same=tuple(raw.get("not_same", ())),
        look_alikes=tuple(raw.get("look_alikes", ())),
        note=raw.get("note", ""), reserved=bool(raw.get("reserved", False)))


class Vocabulary:
    """One parsed vocabulary.json with its lookup indexes."""

    def __init__(self, raw_entries=(), sort_orders=None, hidden_names=frozenset()):
        entries = [_entry_from(r) for r in raw_entries]
        if hidden_names:
            canon = {e.key: normalise(e.canonical) for e in entries}
            entries = [e if e.reserved or not (
                normalise(e.canonical) in hidden_names
                or (e.kind == "subspecialty" and any(canon.get(p) in hidden_names for p in e.parents)))
                else replace(e, reserved=True) for e in entries]
        self.entries: tuple[Entry, ...] = tuple(entries)
        self._by_key = {e.key: e for e in self.entries}
        self._sort = dict(sort_orders or {})
        self._index: dict[tuple[str, str], str] = {}
        for e in self.entries:
            if e.rule == "search_only":
                continue
            self._index.setdefault((e.kind, normalise(e.canonical)), e.key)
            for spelling in e.replaces:
                self._index.setdefault((e.kind, normalise(spelling)), e.key)
        # (kind, whole short form) -> the non-joint, non-reserved keys
        # it names; built once per parse.
        self._forms: dict[tuple[str, str], list[str]] = {}
        for e in self.entries:
            if e.reserved or e.rule == "joint":
                continue
            for form in self._short_forms(e):
                self._forms.setdefault((e.kind, form), []).append(e.key)

    def lookup(self, kind: str, text: str) -> list[tuple[str, str]]:
        """[(key, canonical)]; a joint returns each stands_for in order;
        search_only / unknown / blank -> []."""
        if kind not in KINDS:
            raise ValueError(
                f"kind must be one of: {', '.join(KINDS)}")
        if not normalise(text):
            return []
        key = self._index.get((kind, normalise(text)))
        if key is None:
            return []
        found = self._by_key[key]
        if found.rule == "joint":
            return [(k, self._by_key[k].canonical)
                    for k in found.stands_for]
        return [(found.key, found.canonical)]

    def lookup_token(self, text: str) -> list[Entry]:
        """TOKEN_KINDS in order, first kind with a hit wins; two
        non-subspecialty kinds both hitting -> [] (ambiguous)."""
        if not normalise(text):
            return []
        norm = normalise(text)
        hits = [(kind, self._index.get((kind, norm))) for kind in TOKEN_KINDS]
        if hits[0][1] is not None:
            return [self._by_key[hits[0][1]]]
        kinds_hit = {kind for kind, key in hits[1:] if key is not None}
        if len(kinds_hit) != 1:
            return []
        kind = next(iter(kinds_hit))
        return [self._by_key[self._index[(kind, norm)]]]

    def token_known(self, text: str) -> bool:
        """Whether `text` is a spelling of any tag kind
        on the list -- an ambiguous word (two kinds) included, which
        `lookup_token` leaves unresolved."""
        norm = normalise(text)
        return bool(norm) and any((kind, norm) in self._index for kind in TOKEN_KINDS)

    def entry(self, key: str) -> Entry | None:
        return self._by_key.get(key)

    def exact_key(self, kind: str, text: str, include_reserved: bool = False) -> str | None:
        """The key the typed text names exactly, or None.

        The `_index` hit for (`kind`, `text`) -- a joint entry itself,
        before `stands_for` expansion -- so the type-ahead can mark the
        one match the typed words already name. A reserved hit counts as
        no hit (reserved entries are never offered by the type-ahead),
        unless `include_reserved` (the standard-name answer, which offers
        every name)."""
        if kind not in KINDS:
            raise ValueError(
                f"kind must be one of: {', '.join(KINDS)}")
        if not normalise(text):
            return None
        key = self._index.get((kind, normalise(text)))
        if key is None:
            return None
        found = self._by_key.get(key)
        if found is None or (found.reserved and not include_reserved):
            return None
        return key

    def exact_token_key(self, text: str) -> str | None:
        """The key `lookup_token` would return for `text`, or None when
        no single kind claims it (unknown, blank or ambiguous)."""
        hits = self.lookup_token(text)
        if not hits:
            return None
        return hits[0].key

    def _short_forms(self, e: Entry) -> set[str]:
        """Every whole spelling of `e` (normalized): its name, abbreviation,
        replaced spellings and a bracketed short form in its name
        ("Otolaryngology (ENT)" -> "ent")."""
        forms = {normalise(e.canonical), normalise(e.abbreviation)}
        forms.update(normalise(s) for s in e.replaces)
        forms.update(normalise(m) for m in re.findall(r"\(([^()]+)\)", e.canonical))
        forms.discard("")
        return forms

    def _exact_tiers(self, kind: str, norm_q: str) -> dict[str, int]:
        """{key: tier} for the entries a typed short
        form names whole -- 0 for the entry itself (ENT -> Otolaryngology,
        PT -> Physical Therapy, GI -> Gastroenterology), 1 for a joint
        standing for it (PT/OT after Physical Therapy). Others rank after."""
        tiers: dict[str, int] = {
            key: 0 for key in self._forms.get((kind, norm_q), ())}
        if tiers:
            for e in self.entries:
                if e.kind == kind and e.rule == "joint" and e.key not in tiers \
                        and any(k in tiers for k in e.stands_for):
                    tiers[e.key] = 1
        return tiers

    def _score(self, norm_q: str, found: Entry, matched: str, tiers=None):
        """One ordering for `suggest` and `suggest_tags`: a whole short
        form first, then prefix before substring, then sort_order,
        then name."""
        return ((tiers or {}).get(found.key, 2),
                not normalise(matched).startswith(norm_q),
                self._sort.get(found.key, 0), found.canonical)

    def suggest(self, kind: str, q: str, limit: int = 8
                ) -> list[tuple[Entry, str]]:
        """(entry, the spelling matched); never reserved; a whole short
        form first, then prefix before substring; then sort_order,
        then name."""
        if kind not in KINDS:
            raise ValueError(
                f"kind must be one of: {', '.join(KINDS)}")
        if limit is None or limit < 1:
            return []
        norm_q = normalise(q)
        if not norm_q:
            return []
        tiers = self._exact_tiers(kind, norm_q)
        scored = []
        for e in self.entries:
            if e.kind != kind or e.reserved:
                continue
            matched = ""
            if norm_q in normalise(e.canonical):
                matched = e.canonical
            else:
                for spelling in e.replaces:
                    if norm_q in normalise(spelling):
                        matched = spelling
                        break
            if not matched and tiers.get(e.key) == 0:
                # Named whole by its abbreviation alone.
                matched = e.abbreviation
            if not matched:
                continue
            scored.append((self._score(norm_q, e, matched, tiers), e, matched))
        scored.sort(key=lambda s: s[0])
        return [(e, matched) for _, e, matched in scored[:limit]]

    def suggest_tags(self, q: str, limit: int = 8
                     ) -> list[tuple[Entry, str]]:
        """(entry, the spelling matched) across the tag kinds, merged by
        the same key as `suggest` (a kind tie breaks in TOKEN_KINDS
        order); never reserved. Each match keeps its own kind. Uncut:
        the caller moves the exact entry first inside its own limit."""
        if limit is None or limit < 1:
            return []
        norm_q = normalise(q)
        if not norm_q:
            return []
        scored = []
        for tag_kind in TOKEN_KINDS:
            tiers = self._exact_tiers(tag_kind, norm_q)
            for found, matched in self.suggest(tag_kind, q, limit):
                scored.append((self._score(norm_q, found, matched, tiers),
                               TOKEN_KINDS.index(tag_kind), found, matched))
        scored.sort(key=lambda s: (s[0], s[1]))
        return [(found, matched) for _, _, found, matched in scored]


_EMPTY = Vocabulary()


class _Loader:
    """One process-wide cache, keyed on the path so a test can point it at
    tmp_path without disturbing another test's cache."""

    def __init__(self) -> None:
        self._path: Optional[Path] = None
        self._stat_key: Optional[tuple] = None
        self._cached: Vocabulary = _EMPTY

    def load(self, path: Optional[Path] = None) -> Vocabulary:
        path = Path(path) if path is not None else DEFAULT_PATH
        try:
            st = path.stat()
        except OSError:
            if self._path != path:
                self._path, self._stat_key, self._cached = path, None, _EMPTY
            return self._cached
        from . import reserved_read
        hidden = reserved_read.reserved_names()
        stat_key = (st.st_mtime_ns, st.st_size, reserved_read.list_stamp())
        if self._path == path and self._stat_key == stat_key:
            return self._cached
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            parsed = Vocabulary(data.get("entries", ()),
                                {e["key"]: e.get("sort_order", 0)
                                 for e in data.get("entries", ())},
                                hidden_names=hidden)
        except Exception as exc:  # noqa: BLE001 -- a bad file must never break a lookup
            if self._path == path:
                logger.warning(
                    "vocabulary.json at %s failed to load (%s); keeping the last good list",
                    path, exc,
                )
                self._stat_key = stat_key
                return self._cached
            logger.warning(
                "vocabulary.json at %s failed to load (%s); no last good list "
                "for this path, using an empty vocabulary",
                path, exc,
            )
            self._path, self._stat_key, self._cached = path, stat_key, _EMPTY
            return self._cached
        self._path, self._stat_key, self._cached = path, stat_key, parsed
        return parsed


_loader = _Loader()


def load(path: Path | None = None) -> Vocabulary:
    """The current Vocabulary for `path` (default: this module's own
    vocabulary.json), reparsed only when the file's mtime or size has
    changed since the last call. See the module docstring."""
    return _loader.load(path)


def lookup(kind: str, text: str) -> list[tuple[str, str]]:
    """[(key, canonical)]; a joint returns each stands_for in order;
    search_only / unknown / blank -> []; bad kind -> ValueError."""
    return load().lookup(kind, text)


def lookup_token(text: str) -> list[Entry]:
    """TOKEN_KINDS in order, first kind with a hit wins; two
    non-subspecialty kinds both hitting -> [] (ambiguous)."""
    return load().lookup_token(text)


def entry(key: str) -> Entry | None:
    return load().entry(key)


def suggest(kind: str, q: str, limit: int = 8) -> list[tuple[Entry, str]]:
    """(entry, the spelling matched); never reserved; prefix before
    substring; then sort_order, then name."""
    return load().suggest(kind, q, limit)


def reset_cache_for_tests() -> None:
    """Test-only: forces the next load() to re-read from disk."""
    global _loader
    _loader = _Loader()
