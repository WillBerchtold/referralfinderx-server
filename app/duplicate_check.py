"""Vocabulary-aware add-office duplicate check.

`similar()` is pure: it takes the typed probe, the typed street (`address_line`)
and the org's office rows, and returns ranked candidate dicts. It reads only
the vocabulary and search-alias files (never the database); the route owns the
org filter and the probe-length guard.
"""
from __future__ import annotations

import difflib
import re

from . import specialty_aliases, vocabulary

# A name pair below this SequenceMatcher ratio is not a duplicate -- unless
# the offices share a street (a second site of one practice) or one name
# contains the other.
CUTOFF = 0.6
# A contained name scores poorly on SequenceMatcher when the lengths differ
# ("Cardiology" inside "Bellmarsh University Health Cardiology"), but containment
# is exactly what someone typing a new office name needs to see.
SUBSTRING_SCORE = 0.9
# Longest specialty word-run expanded at once ("pulmonary and sleep medicine").
MAX_RUN_WORDS = 6

# Reason rank: the order the reasons are ranked in. A plain reason, never a
# percentage: the add-office screen shows this word, not the score.
REASONS = (
    "same_name",
    "same_name_different_suite",
    "same_address",
    "name_contains",
    "similar_name",
)
_REASON_RANK = {reason: rank for rank, reason in enumerate(REASONS)}

# The token after one of these starts the suite part of a street address.
_SUITE_MARKERS = ("suite", "ste", "unit", "apt", "fl", "floor", "rm", "room")


def _words(text: str) -> list[str]:
    """Lower-cased words: `&` reads as `and`, everything outside
    `[a-z0-9%_ ]` is a separator.

    `%` and `_` are ordinary characters of a word, never separators. Stripped,
    "Name 0%" ranked exactly like "Name 0" while "Name 0XYZ" did not -- the
    shape of a SQL LIKE wildcard -- and a scanner's boolean SQL injection check
    flagged this route although no SQL ever sees the name. Kept, a `%` or `_`
    changes the answer like any other added character. Both sides of every
    comparison (the typed name and each office's name, the typed street and
    each office's street) are split the same way, so a name that really holds
    one still matches itself."""
    return re.sub(r"[^a-z0-9%_ ]", " ", (text or "").lower().replace("&", "and")).split()


def _joined(text: str) -> str:
    return " ".join(_words(text))


def _street_and_suite(address_line: str) -> tuple[str, str]:
    """The street part of an address and its suite part. The suite starts at
    the first suite marker (`suite|ste|unit|apt|fl|floor|rm|room`); `#` reads
    as `suite`, so "123 Example St #4" splits into street "123 main st" and
    suite "4"."""
    words = _words((address_line or "").replace("#", " suite "))
    for index, word in enumerate(words):
        if word in _SUITE_MARKERS:
            return " ".join(words[:index]), " ".join(words[index + 1:])
    return " ".join(words), ""


def _alias_index() -> dict[str, tuple[str, ...]]:
    """Search-alias names, normalized to word runs, to their `stands_for`
    specialty names. A joint name maps to each specialty in order."""
    index: dict[str, tuple[str, ...]] = {}
    for entry in specialty_aliases.load().entries:
        index.setdefault(_joined(entry.name), tuple(entry.stands_for))
    return index


def _not_same_pairs() -> set[frozenset[str]]:
    """Unordered pairs of specialty word-runs that are never the same thing:
    the search alias list's `not_same` rows plus every vocabulary entry's own
    `not_same` names paired with its canonical."""
    pairs: set[frozenset[str]] = set()
    for row in specialty_aliases.load().not_same:
        pair = frozenset((_joined(row.name), _joined(row.near)))
        if len(pair) == 2:
            pairs.add(pair)
    for entry in vocabulary.load().entries:
        canonical = _joined(entry.canonical)
        for near in entry.not_same:
            pair = frozenset((canonical, _joined(near)))
            if len(pair) == 2:
                pairs.add(pair)
    return pairs


def _canonicals_for_run(
    run: str,
    alias_index: dict[str, tuple[str, ...]],
    vocab: vocabulary.Vocabulary,
    memo: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """The canonical specialty names a word run stands for: the vocabulary
    first (a joint entry already resolves to each specialty in order), then
    the search alias list. `memo` keeps each run's answer for the whole
    `similar()` call, so the vocabulary file is read once, not once per run."""
    if run in memo:
        return memo[run]
    try:
        hits = vocab.lookup("specialty", run)
    except ValueError:  # pragma: no cover -- kind is fixed above
        hits = []
    if hits:
        result = tuple(canonical for _, canonical in hits)
    else:
        result = alias_index.get(run, ())
    memo[run] = result
    return result


def _expand(
    name: str,
    alias_index: dict[str, tuple[str, ...]],
    vocab: vocabulary.Vocabulary,
    memo: dict[str, tuple[str, ...]],
) -> tuple[str, set[str]]:
    """The name with every known specialty word-run (longest first, up to six
    words) replaced by its canonical words, and the specialty terms it holds:
    each canonical phrase, plus a word of a multi-word canonical only when
    that word is itself a vocabulary name or spelling (it resolves on its own
    through the vocabulary or the alias list). Words like "and", "medicine",
    "therapy" or "surgery" alone are never terms."""
    words = _words(name)
    expanded: list[str] = []
    terms: set[str] = set()
    index = 0
    while index < len(words):
        match: tuple[int, tuple[str, ...]] | None = None
        for length in range(min(MAX_RUN_WORDS, len(words) - index), 0, -1):
            canonicals = _canonicals_for_run(
                " ".join(words[index:index + length]), alias_index, vocab, memo
            )
            if canonicals:
                match = (length, canonicals)
                break
        if match is None:
            expanded.append(words[index])
            index += 1
            continue
        length, canonicals = match
        for canonical in canonicals:
            canonical_words = _words(canonical)
            expanded.extend(canonical_words)
            terms.add(" ".join(canonical_words))
            for word in canonical_words:
                if _canonicals_for_run(word, alias_index, vocab, memo):
                    terms.add(word)
        index += length
    return " ".join(expanded), terms


def _not_same_phrases(
    name: str, phrase_set: set[str], longest: int
) -> set[str]:
    """The `not_same` word-runs this name holds, as contiguous word runs.
    `phrase_set` is every `not_same` phrase built once per `similar()` call;
    `longest` is the longest phrase length (capped at six words)."""
    words = _words(name)
    phrases: set[str] = set()
    for start in range(len(words)):
        for length in range(1, min(longest, len(words) - start) + 1):
            run = " ".join(words[start:start + length])
            if run in phrase_set:
                phrases.add(run)
    return phrases


def _score(probe_expanded: str, candidate_expanded: str) -> float:
    ratio = difflib.SequenceMatcher(None, probe_expanded, candidate_expanded).ratio()
    if probe_expanded and candidate_expanded and (
        probe_expanded in candidate_expanded or candidate_expanded in probe_expanded
    ):
        ratio = max(ratio, SUBSTRING_SCORE)
    return ratio


def similar(
    probe: str,
    address_line: str,
    rows: list[tuple],
    limit: int,
) -> list[dict]:
    """Ranked duplicate candidates for a typed office name.

    `rows` are `(id, provider_name, location, specialty, is_closed,
    address_line)` tuples. Different specialties are never duplicates: when
    both names hold a specialty term and the term sets are disjoint, or when
    one name holds a `not_same` name and the other its near name (and neither
    name holds both), the row is excluded -- even on the same street.
    Same-street offices are otherwise candidates below the cut-off. Without
    an `address_line`, name reasons only. Ordered by reason rank, then
    similarity.
    """
    vocab = vocabulary.load()
    alias_index = _alias_index()
    pairs = _not_same_pairs()
    memo: dict[str, tuple[str, ...]] = {}
    phrase_set = {phrase for pair in pairs for phrase in pair}
    longest = (
        min(
            max((len(phrase.split()) for phrase in phrase_set), default=1),
            MAX_RUN_WORDS,
        )
        if phrase_set
        else 1
    )
    probe_expanded, probe_terms = _expand(probe or "", alias_index, vocab, memo)
    probe_phrases = _not_same_phrases(probe or "", phrase_set, longest)
    probe_street, probe_suite = _street_and_suite(address_line or "")

    scored: list[dict] = []
    for row in rows:
        oid, provider_name, location, specialty, is_closed, row_address = row
        candidate = provider_name or ""
        if not _words(candidate):
            continue
        candidate_expanded, candidate_terms = _expand(
            candidate, alias_index, vocab, memo
        )
        if probe_terms and candidate_terms and probe_terms.isdisjoint(candidate_terms):
            continue
        candidate_phrases = _not_same_phrases(candidate, phrase_set, longest)
        if any(
            first in probe_phrases
            and first not in candidate_phrases
            and second in candidate_phrases
            and second not in probe_phrases
            for pair in pairs
            for first, second in (tuple(pair), tuple(reversed(tuple(pair))))
        ):
            continue

        ratio = _score(probe_expanded, candidate_expanded)
        row_street, row_suite = _street_and_suite(row_address or "")
        same_street = bool(probe_street) and probe_street == row_street

        if probe_expanded and probe_expanded == candidate_expanded:
            if same_street and probe_suite != row_suite:
                reason = "same_name_different_suite"
            else:
                reason = "same_name"
        elif same_street:
            reason = "same_address"
        elif (
            probe_expanded
            and candidate_expanded
            and (probe_expanded in candidate_expanded or candidate_expanded in probe_expanded)
        ):
            reason = "name_contains"
        elif ratio >= CUTOFF:
            reason = "similar_name"
        else:
            continue

        scored.append({
            "id": oid,
            "provider_name": candidate,
            "location": location or "",
            "specialty": specialty or "",
            "is_closed": bool(is_closed),
            "similarity": round(ratio, 3),
            "reason": reason,
            "address_line": row_address or "",
        })

    scored.sort(key=lambda hit: (_REASON_RANK[hit["reason"]], -hit["similarity"]))
    return scored[: max(limit, 0)]
