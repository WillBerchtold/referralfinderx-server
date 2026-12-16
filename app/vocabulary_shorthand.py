"""The shorthand rule (captures edge-case shorthand items in a clinic's list).

One implementation, never used at lookup time (read-only): the clinic list import
(`list_import_add`) reads it, read-only, against the live vocabulary to list the names a clinic typed that the
vocabulary does not know yet, as proposals; nothing is filed by it.

The rule: a name is split on "/" first, spaces around the slash normalized ("Pulm / Sleep" is
"Pulm/Sleep"). It joins only when it has two or three parts, each part resolves to exactly one non-joint specialty
entry, no part is reserved and no two parts are on a not_same pair. Every part the same entry is a spelling of that
entry, not a joint. An "and", "&" or "+" join is never split: a name with no slash that holds one, or a part that
does not resolve to one entry and holds one, is the proposal `and_join`.

`why` is "" for a name the rule can join, else one code: `and_join`, `part_unknown`, `reserved_part`, `not_same`,
`too_many_parts`; `same_entry` (a spelling of one entry) and `not_shorthand` (no slash and no join) are not
proposals.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

MAX_PARTS = 3          # a joint stands for two or three specialties
SEPARATORS = ("/", " / ", "/ ", " /")

JOINABLE = ""
AND_JOIN = "and_join"
PART_UNKNOWN = "part_unknown"
RESERVED_PART = "reserved_part"
NOT_SAME = "not_same"
TOO_MANY_PARTS = "too_many_parts"
SAME_ENTRY = "same_entry"
NOT_SHORTHAND = "not_shorthand"
PROPOSAL_WHYS = (JOINABLE, AND_JOIN, PART_UNKNOWN, RESERVED_PART, NOT_SAME, TOO_MANY_PARTS)

_AND = re.compile(r"(?:\band\b|&|\+)", re.IGNORECASE)


def normalise(text: Optional[str]) -> str:
    """The vocabulary's own name rule: lower-cased, trimmed, runs of spaces collapsed."""
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def tidy(name: Optional[str]) -> str:
    """The printed name with runs of spaces collapsed and the spaces around each slash dropped."""
    text = re.sub(r"\s+", " ", (name or "").strip())
    return re.sub(r"\s*/\s*", "/", text)


def spacings(name: str) -> list[str]:
    """The four spacings of a slash name ("A/B", "A / B", "A/ B", "A /B"), each separator used throughout; [] for a
    name with no slash or an empty part."""
    parts = [p.strip() for p in (name or "").split("/")]
    if len(parts) < 2 or not all(parts):
        return []
    return [sep.join(parts) for sep in SEPARATORS]


def has_and_join(text: str) -> bool:
    return bool(_AND.search(text or ""))


@dataclass(frozen=True)
class Hit:
    """One part resolved to exactly one non-joint specialty entry."""
    key: str
    canonical: str
    reserved: bool
    not_same: frozenset      # normalized names this entry is never the same as


@dataclass(frozen=True)
class Split:
    """What the rule makes of one name. `parts` are the canonical names in typed order (an unresolved part keeps its
    typed text; a name with no slash has none); `keys` the entry keys of a joinable name, duplicates dropped; `joint_ok` true only for a joint."""
    printed: str
    parts: tuple
    joint_ok: bool
    why: str
    keys: tuple = ()

    @property
    def spelling_of(self) -> Optional[str]:
        return self.keys[0] if self.why == SAME_ENTRY and self.keys else None

    @property
    def proposal(self) -> bool:
        return self.why in PROPOSAL_WHYS


class VocabularyResolver:
    """Resolves a part through a parsed `app.vocabulary.Vocabulary` (step 5 reads the live file)."""

    def __init__(self, vocab):
        self.vocab = vocab

    def resolve(self, part: str) -> Optional[Hit]:
        hits = self.vocab.lookup("specialty", part)
        if len(hits) != 1:
            return None          # unknown, or a joint (two or three entries): not one entry
        entry = self.vocab.entry(hits[0][0])
        if entry is None or entry.kind != "specialty" or entry.rule == "joint":
            return None
        return Hit(entry.key, entry.canonical, bool(entry.reserved),
                   frozenset(normalise(n) for n in entry.not_same))


def _resolver(index):
    if index is None:
        from . import vocabulary

        return VocabularyResolver(vocabulary.load())
    if hasattr(index, "resolve"):
        return index
    return VocabularyResolver(index)


def split(name: str, index=None) -> Split:
    """The rule (module docstring) for one printed name. `index` is an object with `resolve(part) -> Hit | None`
    (the build passes its own), a parsed `Vocabulary`, or None for the live vocabulary."""
    resolver = _resolver(index)
    printed = tidy(name)
    if "/" not in printed:
        return Split(name, (), False, AND_JOIN if has_and_join(printed) else NOT_SHORTHAND)
    raw = printed.split("/")
    hits = [resolver.resolve(p) if p else None for p in raw]
    parts = tuple(h.canonical if h is not None else p for h, p in zip(hits, raw))
    missing = [p for h, p in zip(hits, raw) if h is None]
    if missing:
        why = AND_JOIN if any(has_and_join(p) for p in missing) else PART_UNKNOWN
        return Split(name, parts, False, why)
    keys = tuple(dict.fromkeys(h.key for h in hits))
    if len(keys) == 1:
        return Split(name, parts, False, SAME_ENTRY, keys)
    if len(raw) > MAX_PARTS:
        return Split(name, parts, False, TOO_MANY_PARTS)
    if any(h.reserved for h in hits):
        return Split(name, parts, False, RESERVED_PART)
    for i, a in enumerate(hits):
        for b in hits[i + 1:]:
            if a.key != b.key and (normalise(b.canonical) in a.not_same or normalise(a.canonical) in b.not_same):
                return Split(name, parts, False, NOT_SAME)
    return Split(name, parts, True, JOINABLE, keys)
