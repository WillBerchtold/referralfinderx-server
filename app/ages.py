"""Ages seen: the display formatter, the parser, and the sentence readers.

This module is pure and deterministic -- no I/O, no database, no imports of
any other app module but `app.phi` (for the notes reader's
patient-shaped-sentence guard). It is shared, on purpose, the way
`app.phone.canonical_phone` is: every caller that reads an age sentence
calls `read_sentence`, so the readers can never drift. Independence between
a reader and its checker is waived for ages -- the checker re-reads with
these same functions, so a false positive is confirmed, not caught. That is
why the negative tables here have to be thorough.

Units and storage: a range is stored as a half-open interval in whole
months, `(min_age_months, under_age_months)`, `under_age_months` of `None`
meaning "and up". `min_age_months` is 0 for "birth". Any bound of 24 months
or more must be a whole number of years (`ck_age_ranges_whole_years`);
months are used only under 2 years.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

from . import phi

Range = tuple[int, Optional[int]]

# ---------------------------------------------------------------------------
# 1. Display
# ---------------------------------------------------------------------------


def _years(months: int) -> int:
    return months // 12


def _lower_words(m: int) -> str:
    """L(m): "{m} month(s)" under 2 years, otherwise the whole-year count."""
    if m < 24:
        unit = "month" if m == 1 else "months"
        return f"{m} {unit}"
    return str(_years(m))


def _through_words(u: int) -> str:
    """T(u): the inclusive top age a "through" phrase names."""
    if u >= 36:
        return str(_years(u) - 1)
    n = u - 1
    unit = "month" if n == 1 else "months"
    return f"{n} {unit}"


def format_age_range(min_age_months: int, under_age_months: Optional[int]) -> str:
    """The display formatter for one range. The first rule that fits wins."""
    m, u = min_age_months, under_age_months

    if m == 0 and u is None:
        return "All ages"

    if u is None:
        if m >= 216:
            return f"Adults {_years(m)} and over"
        return f"Ages {_lower_words(m)} and up"

    if m == 0:
        if u <= 12:
            unit = "month" if u == 1 else "months"
            return f"Infants under {u} {unit}"
        if u % 12 == 0 and 24 <= u <= 216:
            return f"Children under {_years(u)}"
        return f"Birth through {_through_words(u)}"

    # One age only (checked before the "Adults ... through" rule).
    if m >= 24 and u == m + 12:
        return f"Age {_years(m)} only"
    if 0 < m < 24 and u == m + 1:
        unit = "month" if m == 1 else "months"
        return f"Age {m} {unit} only"

    if m >= 216:
        return f"Adults {_years(m)} through {_through_words(u)}"

    lower = _lower_words(m)
    upper = _through_words(u)
    if m < 24:
        if u < 36:
            # Both bounds land in months: the first "months" is dropped.
            lower_number = lower.split(" ", 1)[0]
            return f"Ages {lower_number} through {upper}"
        # Only the lower bound is in months: the upper bound gets "years".
        return f"Ages {lower} through {upper} years"
    return f"Ages {lower} through {upper}"


def format_ranges(ranges: list[Range], *, sep: str = " · ") -> str:
    """Several ranges, sorted by `m` and joined. `sep` defaults to the
    grid/chip/CSV joiner " · "; a caller wanting the sentence joiner (", " and
    " and ") builds it from `format_age_range` directly, since English
    "and"-joining needs the last separator to differ from the others."""
    ordered = sorted(ranges, key=lambda r: r[0])
    return sep.join(format_age_range(m, u) for m, u in ordered)


def format_ranges_as_sentence(ranges: list[Range]) -> str:
    """The sentence joiner: ", " between all but the last pair, " and "
    before the last."""
    ordered = sorted(ranges, key=lambda r: r[0])
    words = [format_age_range(m, u) for m, u in ordered]
    if len(words) <= 1:
        return words[0] if words else ""
    if len(words) == 2:
        return f"{words[0]} and {words[1]}"
    # No comma before the final "and" (not the Oxford comma).
    return ", ".join(words[:-1]) + " and " + words[-1]


# ---------------------------------------------------------------------------
# 2. The parser
# ---------------------------------------------------------------------------

_WEEK_RE = re.compile(r"\bweeks?\b", re.I)
_UNIT_MONTHS_RE = re.compile(r"\b(?:months?|mos?)\b", re.I)
_LEADING_LABEL_RE = re.compile(r"^(?:ages|aged|age)\s+", re.I)

_WORD_NUMBERS = {"birth": 0, "zero": 0, "three": 3}

# Curly quotes (as web copy and word processors write them) are straightened
# to straight ones before every check. An acute accent, a modifier
# apostrophe, a prime mark and a backtick are also typed as an apostrophe by
# some keyboards and word processors.
_CURLY_QUOTE_MAP = {
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "´": "'", "ʼ": "'", "′": "'", "`": "'",
}
# Any dash reads as a hyphen: en dash, em dash, minus sign, figure dash. The
# dash-like range is wide (U+2010-U+2015, U+2212, U+FE58, U+FE63 and U+FF0D,
# a fullwidth hyphen), so an uncommon hyphen variant never silently drops a
# band.
_DASH_MAP = {
    "‐": "-", "‑": "-", "‒": "-", "–": "-",
    "—": "-", "―": "-", "−": "-", "﹘": "-",
    "﹣": "-", "－": "-",
}
_STRAIGHTEN_MAP = {**_CURLY_QUOTE_MAP, **_DASH_MAP}
_STRAIGHTEN_RE = re.compile("[" + "".join(_STRAIGHTEN_MAP) + "]")

# Zero-width characters (a zero-width space, a zero-width non-joiner/joiner,
# a word joiner, a byte-order mark typed as a zero-width no-break space) are
# removed before every check, so one hiding inside a number never produces a
# wrong bound.
_ZERO_WIDTH_RE = re.compile("[​‌‍⁠﻿]")
# Linear time on normalized input: whitespace runs (plain spaces, tabs,
# non-breaking spaces and the like) collapse to one space before any match.
# This is what defeats the whitespace-run hang: the connector search's own
# regex is never handed more than one space in a row, so its nested
# quantifiers have nothing to backtrack over, in addition to no pattern here
# nesting a quantifier over whitespace on its own.
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _straighten_quotes(text: str) -> str:
    """Straightens curly quotes, normalizes any dash to a hyphen, drops
    zero-width characters and collapses whitespace runs to one space --
    before every check."""
    if not text:
        return text
    text = _STRAIGHTEN_RE.sub(lambda m: _STRAIGHTEN_MAP[m.group(0)], text)
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _WHITESPACE_RUN_RE.sub(" ", text)
    return text


# A "list" is bands joined only by these separators. "and" is a separator
# except when it is part of a bound-word idiom ("N and under", "N and up",
# ...), which the negative lookahead protects.
_LIST_SEP_RE = re.compile(
    r"\s*(?:,|&|/|"
    r"\bor\b(?!\s+(?:under|over|up|older|younger)\b)|"
    r"\band\b(?!\s+(?:under|over|up|older|younger)\b))\s*(?:ages?\s+)?",
    re.I,
)

# A number token never absorbs into a surrounding word or a time ("11am",
# "8:00", a decimal, a suite number): no word character, ":", ".", "$" or
# "#" immediately before it, and no word character or ":" right after it.
# Only ASCII digits are ever read as an age number. A digit outside ASCII (a
# fullwidth numeral, for example) never silently becomes a number -- it
# matches no age form, so the sentence carries no claimed number there and
# reads unreadable rather than guessed (never a crash either, since nothing
# here calls int() on it).
_NUM_TOKEN = r"(?:\bbirth\b|\bzero\b|\bthree\b|(?<![\w:.,$#])[0-9]{1,3}(?![\w:]))"

# A unit word, plain or as "N years of age". Unit words are whole words: the
# trailing `\b` stops "mo" matching inside "mornings", "most", "mostly",
# "more" or "Mon". Without it the "s?" branch alone let the optional-unit
# slot swallow just the "mo"/"mos" prefix of an unrelated word with nothing
# to its right requiring a break.
_UNIT_WORDS = r"(?:months?|mos?|years?|yrs?)\b"
_UNIT_OF_AGE_WORDS = rf"(?:{_UNIT_WORDS}\s+of\s+age)"
_ANY_UNIT = rf"(?:{_UNIT_WORDS}|{_UNIT_OF_AGE_WORDS})"

_RE_AND_UNDER = re.compile(
    rf"^({_NUM_TOKEN})\s*(?:{_UNIT_WORDS})?\s+and\s+(?:under|younger)$", re.I
)
_RE_AND_UP = re.compile(
    rf"^({_NUM_TOKEN})\s*(?:{_ANY_UNIT})?\s+(?:and|or)\s+(?:up|over|older)$", re.I
)
_RE_PLUS = re.compile(
    rf"^({_NUM_TOKEN})\s*({_UNIT_WORDS})?\s*\+\s*({_UNIT_WORDS})?$", re.I
)
_RE_UNDER = re.compile(
    rf"^(?:under|younger than|less than|until)\s+(?:the\s+age\s+of\s+)?({_NUM_TOKEN})"
    rf"\s*(?:{_UNIT_WORDS})?$",
    re.I,
)
_RE_THROUGH = re.compile(
    rf"^({_NUM_TOKEN})\s*({_UNIT_WORDS})?\s+(?:through|thru)\s+(age\s*)?({_NUM_TOKEN})"
    rf"\s*({_UNIT_WORDS})?$",
    re.I,
)
_RE_UP_TO = re.compile(
    rf"^up\s+to\s+(?:age\s*)?({_NUM_TOKEN})\s*(?:{_UNIT_WORDS})?$", re.I
)
_RE_NM = re.compile(
    rf"^({_NUM_TOKEN})\s*({_UNIT_WORDS})?\s*(?:-|to)\s*(age\s*)?({_NUM_TOKEN})"
    rf"\s*({_UNIT_WORDS})?$",
    re.I,
)
# A unit carries across a band only in the "N-M unit" form; "between N and
# M" reads each side's own unit instead ("between 6 months and 5 years"),
# the same as "through" and "N-M" already do.
_RE_BETWEEN = re.compile(
    rf"^between\s+(?:the\s+ages?\s+of\s+)?({_NUM_TOKEN})\s*({_UNIT_WORDS})?\s+and\s+({_NUM_TOKEN})"
    rf"\s*({_UNIT_WORDS})?$",
    re.I,
)
_RE_BIRTH3 = re.compile(
    r"^(?:birth|zero|0)\s*(?:-|to)\s*(?:age\s*)?(?:3|three)\s*(?:years?|yrs?\.?)?$",
    re.I,
)
# "over N", "older than N", "younger than N": recognized so a neighboring
# band never absorbs the number that follows one of these words, but they
# never parse to a range ("over N" is not a range).
_OVER_WORDS = r"(?:over(?:\s+the\s+age\s+of)?|older\s+than|younger\s+than|above|at\s+least)"
_RE_OVER_OR_OLDER_THAN = re.compile(
    rf"^{_OVER_WORDS}\s+({_NUM_TOKEN})\s*(?:{_UNIT_WORDS})?$",
    re.I,
)
# "from age N up to M", "from N up to M", "starting at age N, up to M", "N
# and up to M": a stated floor beside "up to M" that the plain "up to"/"and
# up" forms would otherwise drop ("age" is optional after "from", so a bare
# "from N" floor is never dropped either). Recognized so the floor is never
# silently lost, but never a range on its own -- the grammar has no reading
# for it.
_RE_DANGLING_TOP = re.compile(
    rf"^(?:(?:from\s+(?:age\s+)?|(?:starting\s+)?at\s+age\s+){_NUM_TOKEN}\s*,?\s+up\s+to\s+"
    rf"(?:age\s*)?{_NUM_TOKEN}"
    rf"|{_NUM_TOKEN}\s+and\s+up\s+to\s+(?:age\s*)?{_NUM_TOKEN})"
    rf"\s*(?:{_UNIT_WORDS})?$",
    re.I,
)


def _num(token: str) -> int:
    token = token.strip().lower()
    if token in _WORD_NUMBERS:
        return _WORD_NUMBERS[token]
    return int(token)


def _unit_key(word: Optional[str]) -> Optional[str]:
    """"months"/"years" for a captured unit word, or None when the group
    did not match -- used to read each side of an N-to-M band in its own
    unit ("18 months to 3 years")."""
    if not word:
        return None
    return "months" if word.strip().lower().startswith(("month", "mo")) else "years"


def _detect_unit(text: str) -> str:
    return "months" if _UNIT_MONTHS_RE.search(text) else "years"


def _to_months(n: int, unit: str) -> int:
    return n if unit == "months" else n * 12


def _valid_bound(months: Optional[int]) -> bool:
    """ck_age_ranges_whole_years, restated: a bound under 24 months is
    always fine; at or above 24 it must be a whole number of years."""
    if months is None:
        return True
    return months < 24 or months % 12 == 0


@dataclass
class _BandForm:
    kind: str  # "bare" or "explicit"
    min_months: int
    own_under_months: Optional[int]
    raw_upper_months: Optional[int] = None  # bare forms only
    step_months: Optional[int] = None  # bare forms only


def _classify_band(text: str) -> Optional[_BandForm]:
    text = text.strip()
    if not text:
        return None
    unit = _detect_unit(text)
    step = 1 if unit == "months" else 12

    m = _RE_AND_UNDER.match(text)
    if m:
        n = _num(m.group(1))
        return _BandForm("explicit", 0, _to_months(n, unit) + step)

    m = _RE_AND_UP.match(text)
    if m:
        n = _num(m.group(1))
        return _BandForm("explicit", _to_months(n, unit), None)

    m = _RE_PLUS.match(text)
    if m:
        n = _num(m.group(1))
        u = _unit_key(m.group(2)) or _unit_key(m.group(3)) or unit
        return _BandForm("explicit", _to_months(n, u), None)

    m = _RE_THROUGH.match(text)
    if m:
        n1, n2 = _num(m.group(1)), _num(m.group(4))
        u1 = _unit_key(m.group(2))
        u2 = _unit_key(m.group(5))
        if u2 is None and m.group(3):
            # A bound introduced by "age" with no unit of its own is in years ("6 months
            # through age 17" is 6 months to 17 years, never 17 months) -- checked
            # before the backward-carry fallback below, so "age" always wins.
            u2 = "years"
        if u1 is None and u2 is None:
            u1 = u2 = unit
        elif u1 is None:
            # A unit stated only on the right carries backward onto a bare
            # left number (the "N-M unit" shape's own direction) -- allowed.
            u1 = u2
        elif u2 is None:
            # No unit ever carries from the left number to the right one. A left number
            # with its own unit beside a bare right number is unreadable, not a guess at
            # the right number's unit.
            return None
        through_step = 1 if u2 == "months" else 12
        return _BandForm(
            "explicit", _to_months(n1, u1), _to_months(n2, u2) + through_step
        )

    m = _RE_UP_TO.match(text)
    if m:
        n = _num(m.group(1))
        return _BandForm("explicit", 0, _to_months(n, unit) + step)

    m = _RE_UNDER.match(text)
    if m:
        n = _num(m.group(1))
        return _BandForm("explicit", 0, _to_months(n, unit))

    m = _RE_BETWEEN.match(text)
    if m:
        n1, n2 = _num(m.group(1)), _num(m.group(3))
        u1 = _unit_key(m.group(2))
        u2 = _unit_key(m.group(4))
        if u1 is None and u2 is None:
            u1 = u2 = unit
        elif u1 is None:
            u1 = u2  # backward carry, allowed
        elif u2 is None:
            return None  # left-to-right carry, unreadable
        between_step = 1 if u2 == "months" else 12
        return _BandForm(
            "explicit", _to_months(n1, u1), _to_months(n2, u2) + between_step
        )

    m = _RE_NM.match(text)
    if m:
        n1, n2 = _num(m.group(1)), _num(m.group(4))
        u1 = _unit_key(m.group(2))
        u2 = _unit_key(m.group(5))
        if n1 == n2 and u1 == u2:
            # A degenerate "N-M" with N == M ("Ages 5-5", "birth to birth") is not a
            # range at all. Only the editor's own UI writes a one-age row; the reader
            # never turns a same-number band into one by itself.
            return None
        if u2 is None and m.group(3):
            # As in "through" (above), "age" with no unit of its own is years, checked
            # before the backward-carry fallback.
            u2 = "years"
        if u1 is None and u2 is None:
            u1 = u2 = unit
        elif u1 is None:
            # The legitimate "N-M unit" shape: one trailing unit, after M, covers both
            # numbers -- allowed.
            u1 = u2
        elif u2 is None:
            # A unit stated on N (the left) never carries forward onto a bare M (the
            # right) -- unreadable.
            return None
        n_step = 1 if u2 == "months" else 12
        min_m = _to_months(n1, u1)
        raw_upper = _to_months(n2, u2)
        return _BandForm("bare", min_m, raw_upper + n_step, raw_upper, n_step)

    if _RE_DANGLING_TOP.match(text):
        return None

    if _RE_OVER_OR_OLDER_THAN.match(text):
        # Recognized, but never a range ("over N" is not a range); returning None
        # here -- rather than nothing at all -- makes the caller mark the whole
        # reading unreadable instead of silently ignoring the phrase.
        return None

    return None


def _is_birth_to_three(text: str) -> bool:
    return bool(_RE_BIRTH3.match(text.strip()))


def _split_list(text: str) -> Optional[list[str]]:
    parts = [p.strip() for p in _LIST_SEP_RE.split(text) if p.strip()]
    return parts or None


def _read_single_band_standalone(text: str) -> Optional[Range]:
    if _is_birth_to_three(text):
        return (0, 36)
    form = _classify_band(text)
    if form is None:
        return None
    return (form.min_months, form.own_under_months)


def _read_band_list(band_texts: list[str]) -> Optional[list[Range]]:
    forms = [_classify_band(t) for t in band_texts]
    if any(f is None for f in forms):
        return None
    n = len(forms)
    unders: list[Optional[int]] = [None] * n
    for i in range(n - 1):
        f = forms[i]
        next_min = forms[i + 1].min_months
        if f.kind == "bare":
            raw = f.raw_upper_months
            step = f.step_months
            if next_min == raw:
                unders[i] = raw
            elif next_min == raw + step:
                unders[i] = next_min
            else:
                return None
        else:
            if f.own_under_months is None or next_min != f.own_under_months:
                return None
            unders[i] = f.own_under_months
    unders[-1] = forms[-1].own_under_months
    return [(forms[i].min_months, unders[i]) for i in range(n)]


def parse_age_phrase(phrase: str, context: str = "") -> Optional[list[Range]]:
    """`app/ages.parse_age_phrase(phrase, context="") -> list[(min, under)]
    | None`. Deterministic, from the reading-rule grammar. `context` supplies
    no reading of its own -- it never changes what is returned; it exists only
    so a caller can pass the sentence along for its own bookkeeping."""
    if not phrase:
        return None
    text = _straighten_quotes(phrase).strip()
    if not text:
        return None
    if _WEEK_RE.search(text):
        return None
    text = _LEADING_LABEL_RE.sub("", text).strip()
    text = _strip_leading_group_phrase(text)
    if not text:
        return None

    if _RE_BETWEEN.match(text):
        # "between N and M" carries its own "and" -- read as one band before the
        # list splitter gets a chance to cut it there.
        single = _read_single_band_standalone(text)
        rows = [single] if single is not None else None
    else:
        band_texts = _split_list(text)
        if not band_texts:
            return None

        if len(band_texts) == 1:
            single = _read_single_band_standalone(band_texts[0])
            rows = [single] if single is not None else None
        else:
            rows = _read_band_list(band_texts)

    if rows is None:
        return None

    for mn, un in rows:
        if mn < 0 or mn >= 1440:
            return None
        if un is not None and (un <= mn or un >= 1440):
            return None
        if not _valid_bound(mn) or not _valid_bound(un):
            return None
    return rows


# ---------------------------------------------------------------------------
# 3. Group words
# ---------------------------------------------------------------------------

# word/phrase -> (min_months, under_months_or_None, side)
# "baby"/"babies" are an addition to the standard span table.
GROUP_SPANS: dict[str, tuple[int, Optional[int], str]] = {
    "newborn": (0, 12, "child"),
    "newborns": (0, 12, "child"),
    "infant": (0, 12, "child"),
    "infants": (0, 12, "child"),
    "baby": (0, 12, "child"),
    "babies": (0, 12, "child"),
    "toddler": (12, 36, "child"),
    "toddlers": (12, 36, "child"),
    "child": (0, 216, "child"),
    "children": (0, 216, "child"),
    "kid": (0, 216, "child"),
    "kids": (0, 216, "child"),
    "peds": (0, 216, "child"),
    "pedi": (0, 216, "child"),
    "pediatric": (0, 216, "child"),
    "pediatrics": (0, 216, "child"),
    "paediatric": (0, 216, "child"),
    "paediatrics": (0, 216, "child"),
    "adolescent": (156, 216, "child"),
    "adolescents": (156, 216, "child"),
    "teen": (156, 216, "child"),
    "teens": (156, 216, "child"),
    "teenager": (156, 216, "child"),
    "teenagers": (156, 216, "child"),
    "youth": (60, 300, "neither"),
    "youths": (60, 300, "neither"),
    "adult": (216, None, "adult"),
    "adults": (216, None, "adult"),
    "young adult": (216, None, "adult"),
    "young adults": (216, None, "adult"),
    "senior": (780, None, "adult"),
    "seniors": (780, None, "adult"),
    "geriatric": (780, None, "adult"),
    "geriatrics": (780, None, "adult"),
    "elderly": (780, None, "adult"),
    "older adult": (780, None, "adult"),
    "older adults": (780, None, "adult"),
}

# Longest phrases first, so "young adults" wins over the bare "adults".
_GROUP_WORDS_BY_LENGTH = sorted(GROUP_SPANS, key=lambda w: -len(w))
_GROUP_WORD_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _GROUP_WORDS_BY_LENGTH) + r")\b",
    re.I,
)
_GROUP_JOIN_RE = re.compile(r"\s*(?:,|&|/|\band\b|\bor\b)\s*", re.I)


def _canonical_group_word(word: str) -> str:
    w = word.lower()
    return w


_LEADING_GROUP_PHRASE_RE = re.compile(
    r"^(?:" + _GROUP_WORD_RE.pattern + r")"
    r"(?:" + _GROUP_JOIN_RE.pattern + r"(?:" + _GROUP_WORD_RE.pattern + r"))*"
    r"[\s,:]*(?:(?:ages?|aged|between|from)[\s,:]+)*[\s,:]*",
    re.I,
)


def _strip_leading_group_phrase(text: str) -> str:
    """A direct `parse_age_phrase` call may still carry its group phrase
    ("Children ages 0-3, 4-12 and 13-17"); the parser is tolerant of it, since
    the phrase and the band it leads are read together."""
    m = _LEADING_GROUP_PHRASE_RE.match(text)
    if m and m.end() < len(text):
        return text[m.end():].strip()
    return text


def _split_group_phrase(text: str) -> list[str]:
    """The individual group words of a group phrase ("adults and children"
    -> ["adults", "children"]), longest match first so two-word entries
    like "young adults" are not cut in half."""
    words: list[str] = []
    pos = 0
    lowered = text.lower()
    while pos < len(lowered):
        m = _GROUP_WORD_RE.search(lowered, pos)
        if not m:
            break
        words.append(_canonical_group_word(m.group(0)))
        pos = m.end()
    return words


def _overlaps(a: Range, b: Range) -> bool:
    a_lo, a_hi = a
    b_lo, b_hi = b
    a_hi_v = a_hi if a_hi is not None else float("inf")
    b_hi_v = b_hi if b_hi is not None else float("inf")
    return a_lo < b_hi_v and b_lo < a_hi_v


def _merge_intervals(intervals: list[Range]) -> list[Range]:
    if not intervals:
        return []
    ivs = sorted(intervals, key=lambda x: x[0])
    merged = [ivs[0]]
    for lo, hi in ivs[1:]:
        m_lo, m_hi = merged[-1]
        m_hi_v = m_hi if m_hi is not None else float("inf")
        if lo <= m_hi_v:
            merged[-1] = (m_lo, None if m_hi is None or hi is None else max(m_hi, hi))
            if m_hi is None or (hi is not None and hi > (m_hi or -1)):
                pass
        else:
            merged.append((lo, hi))
    return merged


def _subtract(span: Range, covering: list[Range]) -> list[Range]:
    lo, hi = span
    hi_v = hi if hi is not None else float("inf")
    merged = _merge_intervals(covering)
    leftover: list[Range] = []
    cur = lo
    for c_lo, c_hi in merged:
        c_hi_v = c_hi if c_hi is not None else float("inf")
        if c_hi_v <= cur:
            continue
        if c_lo >= hi_v:
            break
        if c_lo > cur:
            leftover.append((cur, c_lo))  # type: ignore[arg-type]  # cur is a whole month here
        cur = max(cur, c_hi_v)
        if cur >= hi_v:
            break
    if cur < hi_v:
        leftover.append((cur, hi))  # type: ignore[arg-type]  # cur is a whole month here
    return leftover


@dataclass
class _Segment:
    words: list[str]  # [] means no attached group phrase (a bare band)
    rows: Optional[list[Range]]  # None means "unattached" (no band of its own)


def _check_attached_segment(words: list[str], rows: list[Range]) -> bool:
    sides = {GROUP_SPANS[w][2] for w in words}
    for w in words:
        span = (GROUP_SPANS[w][0], GROUP_SPANS[w][1])
        if not any(_overlaps(r, span) for r in rows):
            return False
    if sides == {"child"}:
        if any(r[1] is None for r in rows):
            return False
    if sides == {"adult"}:
        if any(r[0] < 216 for r in rows):
            return False
    return True


def groups_agree(segments: list[_Segment]) -> bool:
    """`ages.groups_agree`. `segments` is every group phrase and every bare
    band found in the sentence: an attached segment carries both `words` and
    `rows`; an unattached one (a group phrase with no band of its own) carries
    `words` and `rows=None`; a bare band with no group phrase carries
    `words=[]`."""
    attached = [s for s in segments if s.words and s.rows is not None]
    unattached = [s for s in segments if s.words and s.rows is None]
    all_rows = [r for s in segments if s.rows is not None for r in s.rows]

    for seg in attached:
        if not _check_attached_segment(seg.words, seg.rows):
            return False

    # When the sentence holds only one group phrase in total, and it has no
    # band of its own, the side rules (a child-side phrase needs a top; an
    # adult-side phrase needs a floor of 18) apply to it directly against every
    # band the sentence finds -- not just the plain overlap test below.
    if not attached and len(unattached) == 1 and all_rows:
        sides = {GROUP_SPANS[w][2] for w in unattached[0].words}
        if sides == {"child"} and any(r[1] is None for r in all_rows):
            return False
        if sides == {"adult"} and any(r[0] < 216 for r in all_rows):
            return False

    for seg in unattached:
        other_rows = [
            r
            for other in attached
            if other.words != seg.words
            for r in other.rows
        ]
        for w in seg.words:
            span = (GROUP_SPANS[w][0], GROUP_SPANS[w][1])
            leftover = _subtract(span, other_rows)
            if not leftover:
                continue
            reached = any(
                _overlaps(row, piece) for row in all_rows for piece in leftover
            )
            if not reached:
                return False
    return True


# ---------------------------------------------------------------------------
# 4. The whitelist of shapes
# ---------------------------------------------------------------------------
#
# "clear" (or "word_only") comes only from a sentence matched WHOLE,
# anchored at both ends, by one of the closed shapes S1-S4 below. Any other
# sentence with an age cue is "look", with a labelled reason that never
# decides the outcome. A sentence with no age cue at all is "none". No
# function here rejects a sentence -- only a non-match does.
#
# Every vocabulary below is a module-level tuple;
# `test_whitelist_vocab_pins_the_grammar` in tests/test_ages.py pins each
# one to the grammar's own words. `GROUP_SPANS` (part 3, above) is
# reused as-is for the grammar's GROUP words -- one span table, never two.

_WL_ADV = ("now", "currently", "also", "still", "only", "proudly", "happily", "gladly")
_WL_SERVICE_VERB_BASE = (
    "see", "treat", "serve", "accept", "welcome", "care for", "work with",
    "provide care for", "provide care to",
)
_WL_SERVICE_VERB_S = (
    "sees", "treats", "serves", "accepts", "welcomes", "cares for", "works with",
    "provides care for", "provides care to",
)
_WL_SERVICE_VERB_ING = (
    "seeing", "treating", "serving", "accepting", "welcoming", "caring for",
    "working with", "providing care for", "providing care to",
)
_WL_SUBJ_WE_ROLE_WORDS = (
    "providers", "doctors", "physicians", "pediatricians", "clinicians",
    "therapists", "nurses", "nurse practitioners", "team", "staff",
)
_WL_SUBJ_IT_PLACE_WORDS = ("office", "practice", "clinic", "location")
_WL_SUBJ_IT_ROLE_WORDS = (
    "provider", "doctor", "physician", "pediatrician", "clinician",
    "therapist", "nurse", "nurse practitioner",
)
_WL_LABEL_WORDS = (
    "ages seen", "ages served", "accepted ages", "patient ages", "age range",
    "ages", "age", "pediatrics", "geriatrics", "peds", "pedi", "patients", "pts",
)
_WL_POP_WORDS = ("patients", "pts", "clients")
_WL_SCHED_WORDS = (
    "mornings", "afternoons", "evenings", "daily", "weekdays", "weekends", "mon-fri",
)
# The grammar's "on <weekday>s" tail takes only actual weekday names;
# "weekdays"/"weekends" are already the bare SCHED words above and are not
# printed again under "on ___".
_WL_SCHED_WEEKDAYS = (
    "mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "saturdays", "sundays",
)
_WL_S3_VERB_WORDS = ("welcome", "welcomed", "seen", "accepted")
_WL_S4_TAIL_WORDS = ("only", "welcome", "seen", "accepted")
_WL_HEADING_EXTRA = ("now accepting", "now seeing")
# The are/is participle set for S1 ("seeing, treating, serving, accepting,
# welcoming, caring for, working with") has no "providing care for/to" --
# those two exist only in _WL_SERVICE_VERB_ING, which is what S2's "-ing
# forms" head reuses. A separate, narrower tuple keeps S1's are/is branch
# from silently picking up S2's wider set.
_WL_SERVICE_VERB_ING_S1 = (
    "seeing", "treating", "serving", "accepting", "welcoming", "caring for",
    "working with",
)
# Every service verb in any tense or form beside a digit is an age cue for
# the "look" vs "none" catch-all -- no shape ever matches past tense, so
# without this the cue check would miss it and read a genuine cue as
# "none". Past-tense forms, plus "seen" (the one irregular participle the
# base/S/ING tuples don't already cover).
_WL_SERVICE_VERB_PAST = (
    "saw", "treated", "served", "accepted", "welcomed",
    "cared for", "worked with", "provided care for", "provided care to",
)
# The whitelist's own GROUP vocabulary is its own pinned tuple, never
# GROUP_SPANS wholesale -- GROUP_SPANS (above, shared with the legacy
# parser) carries two words that are not GROUP words of the grammar:
# "paediatrics" (only "paediatric", singular, is one) and "geriatrics" (only
# "geriatric", singular, is one; plural "geriatrics" is an S4 LABEL word
# only, in _WL_LABEL_WORDS). Excluding them here narrows the shape reader to
# the grammar without touching GROUP_SPANS or the legacy parser it still
# serves.
_WL_GROUP_EXCLUDE = ("paediatrics", "geriatrics")
_WL_GROUP_WORDS = tuple(w for w in GROUP_SPANS if w not in _WL_GROUP_EXCLUDE)

_WL_NUM = r"(?:[0-9]{1,3})"
# The grammar's unit words are "months/mos, years/yrs, 'years old', 'years
# of age'" -- there is no "months old"/"months of age".
_WL_UNIT = r"(?:years? old|years? of age|years?|yrs?|months?|mos?)"
_WL_GW = "(?:" + "|".join(sorted(map(re.escape, _WL_GROUP_WORDS), key=len, reverse=True)) + ")"
_WL_POP = "(?:" + "|".join(_WL_POP_WORDS) + ")"
# Only "patients"/"pts"/"pt" may follow a GROUP word, never "clients" --
# _WL_POP (patients/pts/clients) stays for OBJ's own leading POP slot, which
# does allow "clients".
_WL_GROUP_POP = "(?:" + "|".join(w for w in _WL_POP_WORDS if w != "clients") + ")"
# ", and" is the OBJS-level separator ONLY -- the GROUP-word connector
# (joined by , and & / or) never includes the combined ", and" token, or a
# following group/population word wrongly glues into the previous object's
# GROUP phrase instead of starting a new object ("We see children, and
# teens 5-17." must split into two objects, not read as one GROUP
# "children, and teens" attached to "5-17").
_WL_GSEP_TOKENS = (", ", " and ", " & ", " / ", " or ")
_WL_GSEP = "(?:" + "|".join(re.escape(t) for t in _WL_GSEP_TOKENS) + ")"
_WL_GROUP = rf"{_WL_GW}(?:{_WL_GSEP}{_WL_GW})*(?: (?:{_WL_GROUP_POP}|pt))?"
_WL_ADV_ONE = "(?:" + "|".join(_WL_ADV) + ")"
_WL_V_BASE = "(?:" + "|".join(_WL_SERVICE_VERB_BASE) + ")"
_WL_V_S = "(?:" + "|".join(_WL_SERVICE_VERB_S) + ")"
_WL_V_ING = "(?:" + "|".join(_WL_SERVICE_VERB_ING) + ")"
_WL_V_ING_S1 = "(?:" + "|".join(_WL_SERVICE_VERB_ING_S1) + ")"
_WL_ADVS = rf"(?:{_WL_ADV_ONE} (?:{_WL_ADV_ONE} )?)?"
# The grammar allows up to two adverbs (ADV{0,2}) only in the plain-present
# VERB form; the are/is and will forms allow at most one (ADV?).
_WL_ADV_OPT1 = rf"(?:{_WL_ADV_ONE} )?"
_WL_VERB_WE = rf"(?:{_WL_ADVS}{_WL_V_BASE}|are {_WL_ADV_OPT1}{_WL_V_ING_S1}|will {_WL_ADV_OPT1}{_WL_V_BASE})"
_WL_VERB_IT = rf"(?:{_WL_ADVS}{_WL_V_S}|is {_WL_ADV_OPT1}{_WL_V_ING_S1}|will {_WL_ADV_OPT1}{_WL_V_BASE})"
_WL_VERB_HEAD = rf"(?:{_WL_V_S}|{_WL_V_ING}|" + "|".join(_WL_HEADING_EXTRA) + ")"
_WL_SUBJ_WE = r"(?:we|our (?:" + "|".join(_WL_SUBJ_WE_ROLE_WORDS) + r"))"
_WL_SUBJ_IT = (
    r"(?:our (?:" + "|".join(_WL_SUBJ_IT_PLACE_WORDS + _WL_SUBJ_IT_ROLE_WORDS) + r")"
    r"|this (?:office|practice|location|clinic)"
    # "the" takes the same place words as "our"/"this".
    r"|the (?:office|practice|clinic|location))"
)
_WL_LABEL = "(?:" + "|".join(_WL_LABEL_WORDS) + ")"
# The grammar allows only "all ages" | "patients of all ages" -- "pts of all
# ages" is not a form.
_WL_ALL = r"(?:(?:patients of )?all ages)"
_WL_SCHED = (
    r"(?:" + "|".join(_WL_SCHED_WORDS) + r"|monday through friday"
    r"|on (?:" + "|".join(_WL_SCHED_WEEKDAYS) + r"))"
)
_WL_S3_VERB = "(?:" + "|".join(_WL_S3_VERB_WORDS) + ")"
_WL_S4_TAIL = "(?:" + "|".join(_WL_S4_TAIL_WORDS) + ")"
_WL_TAIL_SCHED = rf"(?: {_WL_SCHED})?"
_WL_TAIL_PLACE = (
    r"(?: only| here| at (?:our|this) (?:office|practice|location)"
    # "location" is in the "in our/this" alternation.
    r"| in (?:our|this) (?:office|practice|location))?"
)
_WL_CUE = r"(?:(?:from )?(?:ages?|aged)|from)"

# Every literal punctuation connector in `_WL_OBJ` and the shapes comes
# from a pinned tuple, not a bare character typed into a pattern string --
# the GROUP-phrase tail separator (", "/": "/" " after a bare GROUP before
# the CUE/LIST), the CUE's own optional ":"/" " trailer, the BAND
# dash/birth connectors ("-"/" to "/" through "/" thru ", shared by the
# "birth" and "dash" kinds), the "plus" band's "+", the "year-olds" form's
# hyphen-or-space, and S4's own ": " after LABEL. `test_whitelist_obj_
# pattern_has_no_unpinned_punctuation` and `test_whitelist_shape_patterns_
# have_no_unpinned_punctuation` (tests/test_ages.py) scan every punctuation
# character in the compiled OBJ and shape patterns against these tuples.
_WL_GRP_TAIL_SEP_TOKENS = (", ", ": ", " ")
_WL_GRP_TAIL_SEP = "(?:" + "|".join(re.escape(t) for t in _WL_GRP_TAIL_SEP_TOKENS) + ")?"
_WL_CUE_SEP_CHARS = (":", " ")
_WL_CUE_SEP = "(?:[" + "".join(re.escape(c) for c in _WL_CUE_SEP_CHARS) + "])? ?"
_WL_BAND_CONN_TOKENS = ("-", " to ", " through ", " thru ")
_WL_BAND_CONN = "(?:" + "|".join(re.escape(t) for t in _WL_BAND_CONN_TOKENS) + ")"
_WL_BAND_PLUS_TOKENS = ("+",)
_WL_BAND_PLUS = "".join(re.escape(c) for c in _WL_BAND_PLUS_TOKENS)
_WL_YEAR_OLD_SEP_CHARS = ("-", " ")
_WL_YEAR_OLD_SEP = "[" + "".join(re.escape(c) for c in _WL_YEAR_OLD_SEP_CHARS) + "]"
_WL_S4_LABEL_SEP_TOKENS = (": ",)
_WL_S4_LABEL_SEP = "(?:" + "|".join(re.escape(t) for t in _WL_S4_LABEL_SEP_TOKENS) + ")"
# S1-dr's own two pieces: the title's optional trailing period, and the name
# class's apostrophe/hyphen (`dr\.? [a-z'-]+`). Built the same way as the
# other single-character pieces above (`_WL_BAND_PLUS`).
_WL_DR_TITLE_PUNCT_CHARS = (".",)
_WL_DR_TITLE_SEP = "".join(re.escape(c) for c in _WL_DR_TITLE_PUNCT_CHARS)
_WL_DR_NAME_PUNCT_CHARS = ("'", "-")
_WL_DR_NAME_PUNCT = "".join(re.escape(c) for c in _WL_DR_NAME_PUNCT_CHARS)

# One band, every form closed (the grammar's "BAND"). Groups: n1 u1 n2 u2.
_WL_BAND_FORMS = [
    ("andunder", rf"(?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))? and (?:under|younger)"),
    ("andup", rf"(?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))? (?:and|or) (?:up|over|older)"),
    ("under", rf"(?:under|younger than) (?:the age of )?(?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))?"),
    ("upto", rf"up to (?:age )?(?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))?"),
    ("birth", rf"(?:birth|zero)(?P<conn>{_WL_BAND_CONN})(?:age )?(?P<n1>{_WL_NUM}|three)(?: (?P<u1>{_WL_UNIT}))?"),
    # The "[age]" introducer prints only on the "to/through/thru"/"birth"
    # forms, never on "between ... and N" -- "between"/"between_ages" take a
    # bare number only, so "between 6 months and age 17" is not a closed band.
    ("between_ages", rf"between the ages? of (?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))? and (?P<n2>{_WL_NUM})(?: (?P<u2>{_WL_UNIT}))?"),
    ("between", rf"between (?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))? and (?P<n2>{_WL_NUM})(?: (?P<u2>{_WL_UNIT}))?"),
    # The connector is captured (dconn) so _wl_parse_band can tell "-"/"to"
    # (pair-adjustable, "bare") apart from "through"/"thru" (always inclusive,
    # never pair-adjusted).
    ("dash", rf"(?P<n1>{_WL_NUM})(?: (?P<u1>{_WL_UNIT}))?(?P<dconn>{_WL_BAND_CONN})(?P<age2>age )?(?P<n2>{_WL_NUM})(?: (?P<u2>{_WL_UNIT}))?"),
    ("plus", rf"(?P<n1>{_WL_NUM})(?: (?P<u1>years?|yrs?))? ?{_WL_BAND_PLUS}(?: (?P<u2>years?|yrs?))?"),
]
_WL_BAND = "(?:" + "|".join("(?:" + re.sub(r"\(\?P<\w+>", "(?:", p) + ")" for _, p in _WL_BAND_FORMS) + ")"
_WL_BAND_RE = [(k, re.compile(rf"^{p}$")) for k, p in _WL_BAND_FORMS]
# The LIST separator ("(, | and | & | / | or ) (ages)?") also takes the
# combined ", and" ("Ages 0-3, 4-12, and 13-17" reads clear as one
# three-band list with an Oxford comma before its last "and"); unlike OBJS,
# LIST's own separator scan never meets a group/population word, so ", and"
# here can never glue two objects together.
_WL_LSEP_TOKENS = (", and ", ", ", " and ", " & ", " / ", " or ")
_WL_LSEP = "(?:" + "|".join(re.escape(t) for t in _WL_LSEP_TOKENS) + ")"
_WL_LIST = rf"{_WL_BAND}(?:{_WL_LSEP}(?:ages? )?{_WL_BAND})*"
_WL_NEEDS_CUE = {"dash", "between", "plus", "upto"}
_WL_BAND_AT = re.compile(_WL_BAND)
_WL_LSEP_AT = re.compile(_WL_LSEP + r"(?:ages? )?")

_WL_OBJ = (
    rf"(?:(?P<all>{_WL_ALL})"
    rf"|(?:(?P<pop>{_WL_POP}) )?(?:(?P<grp>{_WL_GROUP}){_WL_GRP_TAIL_SEP})?(?:(?P<cue>{_WL_CUE}){_WL_CUE_SEP})?(?P<list>{_WL_LIST})"
    rf"|(?P<list2>{_WL_LIST}) year{_WL_YEAR_OLD_SEP}olds? (?:(?P<grp2>{_WL_GROUP})|(?P<pop2>{_WL_POP}))"
    rf"|(?P<grpo>{_WL_GROUP}))"
)
# The OBJS separator is only ", and" | "," | "and" -- a semicolon is never
# an object separator, so two objects joined by one ("We see children ages
# 5-12; teens 13-17.") are never read as a list; the whole sentence falls
# through to "look".
_WL_OSEP_TOKENS = (", and ", ", ", " and ")
_WL_OSEP = "(?:" + "|".join(re.escape(t) for t in _WL_OSEP_TOKENS) + ")"
_WL_OBJ_AT = re.compile(_WL_OBJ + rf"(?={_WL_OSEP}|$)")
_WL_OSEP_RE = re.compile(_WL_OSEP)

_WL_PAREN_AGES_RE = re.compile(r" ?\((ages? [^()]*)\)", re.I)
_WL_TRAILING_STOP_RE = re.compile(r"[.!]$")
_WL_DASH_SPACE_RE = re.compile(r" ?- ?")
_WL_COMMA_COLON_SPACE_RE = re.compile(r"\s*([,:;])\s*")
_WL_PT_ABBR_RE = re.compile(r"\bpt\.")


def _wl_normalise(text: str) -> str:
    """The whitelist's own normalization, run before every shape match:
    straighten quotes and dashes, drop zero-width characters and collapse
    whitespace (reusing `_straighten_quotes`, so its linear-time guarantee
    carries over unchanged), then lowercase, tighten "N - M" to "N-M", space
    out punctuation, drop one trailing "."/"!", fold "pt." to "pt", and turn
    "(ages X)" into ", ages X"."""
    if not text:
        return ""
    s = _straighten_quotes(text)
    s = s.strip().lower()
    s = _WL_DASH_SPACE_RE.sub("-", s)
    s = _WL_COMMA_COLON_SPACE_RE.sub(r"\1 ", s)
    s = _WHITESPACE_RUN_RE.sub(" ", s).strip()
    s = _WL_TRAILING_STOP_RE.sub("", s).strip()
    s = _WL_PT_ABBR_RE.sub("pt", s)
    s = _WL_PAREN_AGES_RE.sub(r", \1", s)
    return s


# The early-intervention (0,36) exception for "0-3"/"0 to 3"/"birth to 3" is
# defeated only by the two elaborated unit phrases the grammar itself names
# ("years old", "years of age") -- a bare "years"/"yrs" (or no unit at all)
# still gets the exception, exactly as an unadorned number does ("We see
# children 0-3 years." stays (0,36); "... 0-3 years old."/"... 0 to 3 years
# of age." read (0,48)). The check lives only in `_wl_parse_list`'s
# single-band condition, searched across the whole matched phrase there;
# `_WL_ELABORATE_UNIT_ANYWHERE_RE` is what it uses.
_WL_ELABORATE_UNIT_ANYWHERE_RE = re.compile(r"\byears?\s+(?:old|of\s+age)\b")


def _wl_months(n: str, u: Optional[str], default: str) -> tuple[int, str]:
    v = 3 if n == "three" else int(n)
    unit = default
    if u:
        unit = "months" if u.startswith("mo") else "years"
    return (v if unit == "months" else v * 12), unit


def _wl_parse_band(text: str):
    """-> (lo, hi, kind, unit) with hi None for open; kind
    'excl'|'incl'|'open'|'bare'. None if no closed form fits."""
    for kind, rx in _WL_BAND_RE:
        m = rx.match(text)
        if not m:
            continue
        g = m.groupdict()
        if kind == "plus":
            lo, _u = _wl_months(g["n1"], None, "years")
            return (lo, None, "open", "years")
        if kind in ("dash", "between", "between_ages"):
            u1, u2 = g.get("u1"), g.get("u2")
            if u1 and not u2 and g.get("age2"):
                u2 = "years"  # a bound introduced by "age" is in years
            if u1 and not u2:
                return None  # unit on the left only: never carries rightwards
            unit_r = "months" if (u2 or "").startswith("mo") else "years"
            lo, _ul = _wl_months(g["n1"], u1, unit_r)
            hi, ur = _wl_months(g["n2"], u2, "years")
            if lo >= hi:
                return None
            if kind == "dash":
                # The pair rule (a shared bound across two bands) applies only to the dash
                # and "to" forms; "through"/"thru" are inclusive and never pair-adjusted.
                dconn = (g.get("dconn") or "").strip()
                band_kind = "incl" if dconn in ("through", "thru") else "bare"
            else:
                band_kind = "incl"
            return (lo, hi, band_kind, ur)
        if kind == "birth":
            hi, ur = _wl_months(g["n1"], g.get("u1"), "years")
            conn = g["conn"].strip()
            if conn in ("-", "to"):
                # The early-intervention (0,36) reading is decided in `_wl_parse_list`,
                # never here -- it applies only when the band is the WHOLE phrase (a single
                # band), so inside a list ("birth to 3 and 4 to 12") the pair rule applies
                # instead. This form always returns the ordinary pair-adjustable "bare"
                # reading; the elaborated-unit exception check lives in `_wl_parse_list`
                # alongside the single-band condition.
                return (0, hi, "bare", ur)
            # "through"/"thru" ("birth through 3") are inclusive and never
            # pair-adjusted.
            return (0, hi, "incl", ur)
        lo, u = _wl_months(g["n1"], g.get("u1"), "years")
        if kind == "andunder":
            return (0, lo, "incl", u)
        if kind == "under":
            return (0, lo, "excl", u)
        if kind == "upto":
            return (0, lo, "incl", u)
        if kind == "andup":
            return (lo, None, "open", u)
    return None


def _wl_step(unit: str) -> int:
    return 1 if unit == "months" else 12


def _wl_split_list(text: str) -> Optional[list[str]]:
    """Bands left to right, each the first closed form that fits at that
    spot; None if anything is left over."""
    parts, pos = [], 0
    while True:
        m = _WL_BAND_AT.match(text, pos)
        if not m or m.end() == pos:
            return None
        parts.append(text[pos:m.end()])
        pos = m.end()
        if pos == len(text):
            return parts
        m2 = _WL_LSEP_AT.match(text, pos)
        if not m2:
            return None
        pos = m2.end()


def _wl_parse_list(text: str) -> Optional[list[Range]]:
    parts = _wl_split_list(text)
    if parts is None:
        return None
    bands = []
    for p in parts:
        b = _wl_parse_band(p)
        if b is None:
            return None
        bands.append(b)
    if (
        len(bands) == 1 and bands[0][2] == "bare" and bands[0][0] == 0
        and bands[0][1] == 36 and bands[0][3] == "years"
        # The "birth"/"zero" spellings ("birth to 3", "zero to 3") get the same
        # early-intervention exception as the digit spelling ("0-3"/"0 to 3") --
        # both only when the band is the WHOLE phrase (checked by `len(bands) == 1`
        # above), never inside a longer list, where the pair rule applies instead.
        # The BAND grammar's "[age]" introducer prints on the "to/through/thru"/
        # "birth" forms ("birth/zero -/to [age] N"), so this text check must accept
        # an optional "age " between the birth/zero connector and the number too --
        # not just the bare digit/word spellings -- or the whole-phrase forms
        # "birth to age 3", "birth-age 3", "birth to age three" would wrongly fall
        # through to the ordinary pair-adjustable (0,48) below.
        and re.match(r"^(?:0(?:-| to )|(?:birth|zero)(?:-| to )(?:age )?)(?:3|three)\b", parts[0])
        # The early-intervention (0,36) reading is defeated only by an elaborated
        # unit ("0-3 years old"/"0 to 3 years of age"), which then falls through to
        # the ordinary bare-band top calc below (the inclusive (0,48)). A bare "0-3
        # years" (or no unit at all) still gets the exception.
        and not _WL_ELABORATE_UNIT_ANYWHERE_RE.search(parts[0])
    ):
        return [(0, 36)]
    rows: list[Range] = []
    for i, (lo, hi, kind, unit) in enumerate(bands):
        if hi is not None and hi <= lo:
            return None
        if kind == "bare":
            if i + 1 < len(bands):
                nlo = bands[i + 1][0]
                if nlo == hi:
                    top = hi
                elif nlo == hi + _wl_step(unit):
                    top = hi + _wl_step(unit)
                else:
                    return None
            else:
                top = hi + _wl_step(unit)
        elif kind == "incl":
            top = hi + _wl_step(unit)
        elif kind == "excl":
            top = hi
        else:
            top = None
        # Every bound of 24 months or more must be a whole number of years -- the
        # lower bound (open or not) and an explicit-months lower bound included, not
        # just the upper bound. `_valid_bound` (above) is the same
        # ck_age_ranges_whole_years check `validate_ranges` uses.
        if not _valid_bound(lo) or not _valid_bound(top):
            return None
        if (top is not None and top > 1440) or lo > 1440:
            return None
        rows.append((lo, top))
    for a, b in zip(rows, rows[1:]):
        if a[1] is None or a[1] > b[0]:
            return None
        if a[1] < b[0]:
            return None
    return rows


def _wl_group_words(phrase: str) -> list[str]:
    phrase = re.sub(rf" (?:{_WL_POP}|pt)$", "", phrase)
    return [w for w in re.split(_WL_GSEP, phrase)]


def _wl_groups_agree(words: list[str], rows: list[Range]) -> bool:
    if not words:
        return True
    for w in words:
        lo, hi, _side = GROUP_SPANS[w]
        if not any((r[1] is None or r[1] > lo) and (hi is None or r[0] < hi) for r in rows):
            return False
    sides = {GROUP_SPANS[w][2] for w in words}
    if sides == {"child"} and any(r[1] is None for r in rows):
        return False
    if sides == {"adult"} and any(r[0] < 216 for r in rows):
        return False
    return True


def _wl_read_objects(text: str, label: Optional[str] = None):
    """-> ('clear', rows) | ('word_only', None) | None. The whole text
    must be OBJS: OBJ joined by OSEP. `label` is S4's own LABEL word (S4:
    "(LABEL:)? OBJS ..."), when the sentence matched with one."""
    labelled = label is not None
    all_rows: list[Range] = []
    all_words: list[str] = []
    banded = False
    pos = 0
    while True:
        m = _WL_OBJ_AT.match(text, pos)
        if not m:
            return None
        pos = m.end()
        last = pos >= len(text) and m.end() == len(text)
        if not last:
            m2 = _WL_OSEP_RE.match(text, pos)
            if not m2:
                return None
            pos = m2.end()
        g = m.groupdict()
        if g["all"]:
            all_rows.append((0, None))
            banded = True
            if last:
                break
            continue
        if g["grpo"]:
            all_words.extend(_wl_group_words(g["grpo"]))
            if last:
                break
            continue
        lst = g["list"] or g["list2"]
        grp = g["grp"] or g["grp2"]
        words = _wl_group_words(grp) if grp else []
        cue = g["cue"]
        parts = _wl_split_list(lst)
        if parts is None:
            return None
        kinds = [next(k for k, rx in _WL_BAND_RE if rx.match(p)) for p in parts]
        has_unit = bool(re.search(rf"\b{_WL_UNIT}\b", lst))
        # The grammar's own CUE list also includes a bare "from" (not only "from
        # age(s)"/"age(s)"/"aged"); _WL_CUE captures it, and the cued-check must
        # recognize it too, or "we see patients from 5 to 12" loses its reading.
        cued = (
            bool(words)
            or (cue or "").endswith(("ages", "age", "aged", "from"))
            or labelled
            or "birth" in kinds
        )
        if g["pop"] and has_unit and not any(k in ("plus", "upto") for k in kinds):
            cued = True
        if g["pop"] and all(k in ("plus", "upto") for k in kinds) and not has_unit:
            cued = True
        if any(k in _WL_NEEDS_CUE for k in kinds) and not cued:
            return None
        rows = _wl_parse_list(lst)
        if rows is None:
            return None
        if not _wl_groups_agree(words, rows):
            return None
        all_rows.extend(rows)
        banded = True
        if last:
            break
    if banded:
        if all_words:
            return None
        all_rows.sort()
        for a, b in zip(all_rows, all_rows[1:]):
            if a[1] is None or a[1] > b[0]:
                return None
        # `groups_agree` runs on every shape, S4's labels included -- a child/adult-
        # scoped LABEL word (peds, pedi, pediatrics, geriatrics; the S4 LABEL words
        # not in GROUP_SPANS, such as "ages"/"patients", carry no side and are
        # skipped) is itself a group word describing the whole object list, checked
        # the same way an inline GROUP word is. Without this, `labelled` would only
        # bypass the cue-needs-a-band check above and never reach `groups_agree`, so
        # "Peds: 12+." (an open band under a child-side label, which needs a top)
        # would wrongly store a range.
        if label in GROUP_SPANS and not _wl_groups_agree([label], all_rows):
            return None
        return ("clear", all_rows)
    # A child/adult-scoped LABEL word is itself a group word describing the
    # whole object list here too, so it is folded into `all_words` before the
    # word_only and adults-only side checks below, the same way an inline GROUP
    # word already is. "Pediatrics: adults." (label child, words adult) and
    # "Geriatrics: children." (label adult, words child) then both fail the
    # "every word shares one side" checks and fall through to "look", instead of
    # wrongly reading clear/word_only off the object words alone with a
    # contradicting label ignored.
    if label in GROUP_SPANS:
        all_words = all_words + [label]
    sides = {GROUP_SPANS[w][2] for w in all_words}
    if all_words and sides == {"child"}:
        return ("word_only", None)
    if all_words and all(w in ("adult", "adults") for w in all_words):
        return ("clear", [(216, None)])
    return None


# Every service verb (base/S/ING/past, "seen" too) beside a digit is a cue,
# not just a shorter list.
_WL_CUE_VERB_WORDS = (
    _WL_SERVICE_VERB_BASE + _WL_SERVICE_VERB_S + _WL_SERVICE_VERB_ING
    + _WL_SERVICE_VERB_PAST + ("seen",)
)
_WL_CUE_VERB = "(?:" + "|".join(
    re.escape(w) for w in sorted(_WL_CUE_VERB_WORDS, key=len, reverse=True)
) + ")"
# The spelled-out numbers zero to one hundred count as an age cue on their
# own -- word numbers stay "look", never "none" ("Five and older.", "Under
# five.").
_WL_WORD_NUM_ONES = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen",
)
_WL_WORD_NUM_TENS = (
    "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
)
_WL_WORD_NUMBERS = _WL_WORD_NUM_ONES + _WL_WORD_NUM_TENS + ("hundred",)
_WL_WORD_NUM = "(?:" + "|".join(
    re.escape(w) for w in sorted(_WL_WORD_NUMBERS, key=len, reverse=True)
) + ")"
_WL_AGE_CUE_RE = re.compile(
    rf"\b(?:{_WL_UNIT}|ages?|aged|yo|y/o|y\.o\.|birth|{_WL_GW}|{_WL_POP}|all ages|every age|any age|{_WL_WORD_NUM})\b"
    rf"|\b{_WL_CUE_VERB}\b.*[0-9]"
    # A leading "over"/"older than" before a number is a bound idiom too ("over
    # N" is "look", never "none"), beside the trailing "and over"/"and older"
    # forms. The leading bound cue accepts a space OR a hyphen before the digit
    # ("Over-18s", "Over-65s", "Under-5s" are "look", not just "Over 18s"). The
    # trailing "N or over"/"N or older"/"N or younger"/"N or under" forms join
    # the cue too.
    rf"|{_WL_NUM}\+|\b(?:under|up to|over|older than|and up|and over|and older|and under|and younger|through)[ -][0-9]"
    rf"|[0-9] (?:and up|and over|and older|and under|and younger|or older|or over|or younger|or under|or up)\b"
)
# The reason table's negation family, kept as data: the residue check's
# contradiction detector takes its words from here through
# `negation_vocabulary()`, so the two lists cannot drift.
_WL_NEGATION_WORDS = ("no", "not", "none", "nothing", "never", "neither", "nor")
_WL_NEGATION_PREFIXES = ("except", "exclu")  # any word that starts so ("excepting", "excluding")
_WL_NEGATION_PHRASES = ("other than", "unless", "without", "minus", "apart from", "aside from", "besides")
_WL_NEGATION_SUFFIX = "n't"  # any word that ends so ("don't", "won't")
_WL_NEGATION_PATTERN = (
    r"\b(?:" + "|".join(
        _WL_NEGATION_WORDS + tuple(p + r"\w*" for p in _WL_NEGATION_PREFIXES) + _WL_NEGATION_PHRASES
    ) + r")\b|" + _WL_NEGATION_SUFFIX + r"\b"
)


def negation_vocabulary() -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """The words the reason table labels "negation": (the whole words and
    phrases, the word prefixes, the word suffix). The residue check's
    contradiction detector reads its negation words from here, never from a
    copy."""
    return (_WL_NEGATION_WORDS + _WL_NEGATION_PHRASES, _WL_NEGATION_PREFIXES, _WL_NEGATION_SUFFIX)


_WL_REASON_TABLE = [
    ("insurance_or_eligibility", r"\b(?:medicare|medicaid|eligib\w*|coverage|plans?)\b"),
    ("referral_route", r"\b(?:referrals? (?:from|through)|referred by)\b"),
    ("sends_elsewhere", r"->|=>|→|\b(?:refer|refers|referred|send|sent|go|goes|went|route|direct|transfer|redirect) \w+"),
    ("one_patient", r"\b(?:the patient|this patient|pt|client|mom|mother|dad|father|parent|parents|guardian|caregiver|sibling|siblings|twins|he|she|him|her|his)\b"),
    ("negation", _WL_NEGATION_PATTERN),
]


def _wl_label_reason(s: str, place_names, program_names, person_names) -> str:
    """A small labeller that names why a sentence is "look" -- it decides
    nothing (`test_l1_whitelist_labeller_never_decides_outcome` pins that no
    branch here ever changes an outcome)."""
    for reason, pat in _WL_REASON_TABLE:
        if re.search(pat, s):
            return reason
    for n in place_names or []:
        if n.lower() in s:
            return "other_place"
    for n in list(program_names or []) + list(person_names or []):
        if n.lower() in s:
            return "program_or_person"
    if re.search(r"\bdr\.? \w+|\bprogram\b", s):
        return "program_or_person"
    if re.search(r"\b(?:at|in|to|from) (?:the|a|an|our|another|larkhaven)\b", s):
        return "other_place"
    return "no_own_subject"


# For a person, only a sentence that names the person is the person's own.
# With subject "person", a reading is "own" only when the shape that matched
# names the person: S1-pron ("he"/"she"), S1-they ("they") or S1-name (a
# name from `own_names`). Every other shape -- the practice's voice ("We see
# ...", "Our practice sees ...", "Our <name> office sees ...") and the
# subjectless ones ("Sees children 5-17.", "Children 5-17 are welcome.",
# "Patients 18 and older.", "Ages: 5-17.", "Adults only.") -- names nobody,
# so it reads scope "practice", outcome "look", reason "practice_voice".
# This is one rule, not a list of demoted shapes: a shape added later reads
# "practice" for a person until it is listed here. The shapes themselves and
# every reading for subject "office" are unchanged: the demotion is in
# `read_sentence`, for subject "person" only.
_WL_PERSON_NAMING_SHAPES = ("S1-pron", "S1-they", "S1-name")


@lru_cache(maxsize=1024)
def _wl_shapes_for(subject: str, own: tuple, persons: tuple, programs: tuple) -> tuple:
    """The shapes S1-S4, compiled once per (subject, own_names, persons,
    programs): no shape is ever recompiled for the same combination twice."""
    # TAIL: "at [our] <own name> [office|location|clinic|practice]" -- "our"/
    # "this" in front of the own name is optional, not required.
    own_tail_extra = "".join(
        rf"| at (?:(?:our|this) )?{re.escape(n)}(?: office| location| clinic| practice)?" for n in own
    )
    tail_place = _WL_TAIL_PLACE[:-2] + own_tail_extra + ")?"
    tail = _WL_TAIL_SCHED + tail_place
    subj_own_office = (
        "|".join(rf"our {re.escape(n)} (?:office|location|clinic|practice)" for n in own) if own else None
    )

    shapes: list[tuple[str, str, re.Pattern]] = []
    shapes.append(("S1-we", "own", re.compile(rf"^{_WL_SUBJ_WE} {_WL_VERB_WE} (?P<obj>.+?){tail}$")))
    shapes.append(("S1-it", "own", re.compile(rf"^{_WL_SUBJ_IT} {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
    if subj_own_office:
        shapes.append(("S1-ownoffice", "own", re.compile(rf"^(?:{subj_own_office}) {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
    if subject == "office":
        for n in own:
            shapes.append(("S1-name", "own", re.compile(rf"^{re.escape(n)} {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
        for n in persons:
            shapes.append(("S1-person", "person", re.compile(rf"^{re.escape(n)} {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
        shapes.append((
            "S1-dr", "person",
            re.compile(rf"^dr{_WL_DR_TITLE_SEP}? [a-z{_WL_DR_NAME_PUNCT}]+ {_WL_VERB_IT} (?P<obj>.+?){tail}$"),
        ))
        for n in programs:
            shapes.append(("S1-program", "program", re.compile(rf"^(?:our |the ){re.escape(n)} program {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
    else:
        shapes.append(("S1-pron", "own", re.compile(rf"^(?:he|she) {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
        shapes.append(("S1-they", "own", re.compile(rf"^they {_WL_VERB_WE} (?P<obj>.+?){tail}$")))
        for n in own:
            shapes.append(("S1-name", "own", re.compile(rf"^{re.escape(n)} {_WL_VERB_IT} (?P<obj>.+?){tail}$")))
    shapes.append(("S2", "own", re.compile(rf"^{_WL_VERB_HEAD} (?P<obj>.+?){tail}$")))
    shapes.append(("S3", "own", re.compile(rf"^(?P<obj>.+?) (?:are |is )?{_WL_S3_VERB}{tail}$")))
    shapes.append(("S4", "own", re.compile(rf"^(?:(?P<label>{_WL_LABEL}){_WL_S4_LABEL_SEP})?(?P<obj>.+?)(?: {_WL_S4_TAIL})?$")))
    return tuple(shapes)


@dataclass
class SentenceReading:
    scope: str  # "own", "not_own", "person", "program", "practice" (subject "person" only)
    reason: Optional[str] = None
    rows: Optional[list[Range]] = None
    outcome: Optional[str] = None  # "clear", "word_only", "look", "none"
    candidates: list = field(default_factory=list)  # kept for the field's
    # sake; the whitelist reader never populates it -- a sentence either
    # matches one shape whole or it does not.


def read_sentence(
    sentence: str,
    *,
    subject: str,
    own_names: Optional[list[str]] = None,
    place_names: Optional[list[str]] = None,
    program_names: Optional[list[str]] = None,
    person_names: Optional[list[str]] = None,
) -> SentenceReading:
    """`ages.read_sentence(...) -> SentenceReading`: the one entry point the
    roster apply, the residue check and the notes reader all call. A sentence
    reads "clear"/"word_only" only when matched whole by one of shapes S1-S4;
    anything else with an age cue is "look", labelled but not decided by the
    reason; no cue at all is "none"."""
    s = _wl_normalise(sentence)
    if not s:
        return SentenceReading(scope="not_own", outcome="none")

    own = tuple(_wl_normalise(n) for n in (own_names or []) if n)
    persons = tuple(_wl_normalise(n) for n in (person_names or []) if n)
    programs = tuple(_wl_normalise(n) for n in (program_names or []) if n)
    shapes = _wl_shapes_for(subject, own, persons, programs)

    for name, scope, rx in shapes:
        m = rx.match(s)
        if not m:
            continue
        obj = m.group("obj")
        res = _wl_read_objects(obj, label=m.groupdict().get("label"))
        if res is None:
            continue
        outcome, rows = res
        if subject == "person" and name not in _WL_PERSON_NAMING_SHAPES:
            # A sentence that does not name the person is never the person's
            # own range. It carries no rows and reads "look", so no caller can
            # write it onto the person (a roster apply writes only a clear
            # reading; the rest go to a run log, and a person decides).
            return SentenceReading(scope="practice", reason="practice_voice", outcome="look")
        # S3's word_only ("Children are welcome.") is returned directly: no
        # other shape can produce this outcome (_wl_read_objects only returns
        # "word_only" for a bare child-side GROUP with no band of its own).
        return SentenceReading(scope=scope, outcome=outcome, rows=rows)

    if not _WL_AGE_CUE_RE.search(s):
        return SentenceReading(scope="not_own", outcome="none")
    reason = _wl_label_reason(s, place_names, programs, persons)
    return SentenceReading(scope="not_own", outcome="look", reason=reason)


# ---------------------------------------------------------------------------
# 5. The notes reader (combined "as today": any look wins, two different
# clear sets are several_readings, more than 4 rows is too_many_ranges)
# ---------------------------------------------------------------------------

_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bDr)(?<!\bSt)(?<!\bSte)(?<!\bMt)(?<!\bJr)(?<!\bPt)(?<!\bPts)"
    r"\.(?!\d)(?:\s+|$)|[\n;•|]+",
    re.I,
)


def _split_note_sentences(text: str) -> list[str]:
    parts = []
    last = 0
    for m in _SENTENCE_SPLIT_RE.finditer(text):
        piece = text[last:m.start()].strip()
        if piece:
            parts.append(piece)
        last = m.end()
    tail = text[last:].strip()
    if tail:
        parts.append(tail)
    return parts


@dataclass
class NotesReading:
    outcome: str  # "unread", "none", "clear", "word_only", "unclear"
    reason: Optional[str] = None
    rows: Optional[list[Range]] = None
    suggestions: list[list[Range]] = field(default_factory=list)


# The scope-reason vocabulary a "look" reason is translated through, so a
# caller reading `NotesReading.reason` sees one small, named set (two
# flavors of "not who we see" read the same to a person either way). Any
# reason not listed here (including "program_or_person") passes through
# unchanged.
_SCOPE_REASON_TO_NOTES_REASON = {
    "insurance_or_eligibility": "not_who_we_see",
    "referral_route": "not_who_we_see",
}


def read_notes(
    text: str,
    own_names: Optional[list[str]] = None,
    place_names: Optional[list[str]] = None,
    program_names: Optional[list[str]] = None,
    person_names: Optional[list[str]] = None,
) -> NotesReading:
    """`app.ages.read_notes(text, own_names, place_names, program_names,
    person_names)`: pure, deterministic, no I/O. The caller is responsible for
    never printing, logging or storing `text` itself."""
    if not text or not text.strip():
        return NotesReading(outcome="none")

    sentences = _split_note_sentences(text)

    unread = False
    clear_sets: list[list[Range]] = []
    word_only_seen = False
    unclear_reason: Optional[str] = None
    any_age_sentence = False

    for sentence in sentences:
        if phi.has_phi(sentence):
            unread = True
            continue

        reading = read_sentence(
            sentence,
            subject="office",
            own_names=own_names,
            place_names=place_names,
            program_names=program_names,
            person_names=person_names,
        )

        if reading.outcome == "none":
            continue

        any_age_sentence = True

        if reading.scope in ("person", "program"):
            if unclear_reason is None:
                unclear_reason = "program_or_person"
            continue

        if reading.outcome == "clear":
            clear_sets.append(sorted(reading.rows, key=lambda r: r[0]))
        elif reading.outcome == "word_only":
            word_only_seen = True
        else:  # "look"
            mapped = _SCOPE_REASON_TO_NOTES_REASON.get(reading.reason, reading.reason)
            if unclear_reason is None:
                unclear_reason = mapped

    if unread:
        suggestions = clear_sets[:]
        return NotesReading(outcome="unread", reason="unread", suggestions=suggestions)

    if not any_age_sentence:
        return NotesReading(outcome="none")

    if unclear_reason:
        return NotesReading(outcome="unclear", reason=unclear_reason, suggestions=clear_sets)

    unique_sets = []
    for cs in clear_sets:
        if cs not in unique_sets:
            unique_sets.append(cs)

    if len(unique_sets) > 1:
        return NotesReading(outcome="unclear", reason="several_readings", suggestions=unique_sets)

    if unique_sets:
        rows = unique_sets[0]
        if len(rows) > 4:
            return NotesReading(outcome="unclear", reason="too_many_ranges", suggestions=[rows])
        if word_only_seen:
            has_under_18 = any(mn < 216 for mn, _u in rows)
            if not has_under_18:
                return NotesReading(outcome="unclear", reason="several_readings", suggestions=[rows])
        return NotesReading(outcome="clear", rows=rows)

    if word_only_seen:
        return NotesReading(outcome="word_only")

    return NotesReading(outcome="none")


# ---------------------------------------------------------------------------
# 8. Validation
# ---------------------------------------------------------------------------

MAX_RANGES_PER_SUBJECT = 4


class AgeRangeValidationError(ValueError):
    """Raised with a plain-words message -- never a 500, never a 422."""


def _key(item) -> tuple:
    if isinstance(item, dict):
        return item.get("min_age_months"), item.get("under_age_months"), item.get("tag_id")
    return item[0], item[1], item[2] if len(item) > 2 else None


def validate_ranges(items) -> list[tuple[int, Optional[int], Optional[int]]]:
    """`ages.validate_ranges`: each item is `{min_age_months, under_age_months,
    tag_id?}` (or an equivalent 3-tuple). Raises `AgeRangeValidationError`
    with a plain-words message for anything malformed; otherwise returns the
    checked, canonical list of `(min, under, tag_id)` triples. `tag_id` is not
    resolved against the organization here -- only shape and interval rules are
    checked."""
    if not isinstance(items, list):
        raise AgeRangeValidationError("Ages must be a list.")

    checked: list[tuple[int, Optional[int], Optional[int]]] = []
    for item in items:
        if not isinstance(item, dict):
            raise AgeRangeValidationError("Each age range must be an object.")
        if "min_age_months" not in item:
            raise AgeRangeValidationError("Each age range needs a starting age.")
        mn = item.get("min_age_months")
        un = item.get("under_age_months")
        tag_id = item.get("tag_id")
        if isinstance(mn, bool) or not isinstance(mn, int):
            raise AgeRangeValidationError("The starting age must be a whole number.")
        if un is not None and (isinstance(un, bool) or not isinstance(un, int)):
            raise AgeRangeValidationError("The ending age must be a whole number.")
        if mn < 0 or mn >= 1440:
            raise AgeRangeValidationError("The starting age is out of range.")
        if un is not None and (un <= mn or un >= 1440):
            raise AgeRangeValidationError("The ending age must be after the starting age.")
        if not _valid_bound(mn) or not _valid_bound(un):
            raise AgeRangeValidationError("Use years from age 2 up.")
        if tag_id is not None and (isinstance(tag_id, bool) or not isinstance(tag_id, int)):
            raise AgeRangeValidationError("The program is not recognized.")
        checked.append((mn, un, tag_id))

    if len(checked) > MAX_RANGES_PER_SUBJECT:
        raise AgeRangeValidationError("At most 4 ranges are allowed.")

    by_set: dict[Optional[int], list[tuple[int, Optional[int]]]] = {}
    for mn, un, tag_id in checked:
        by_set.setdefault(tag_id, []).append((mn, un))

    for tag_id, rows in by_set.items():
        ordered = sorted(rows, key=lambda r: r[0])
        for i in range(len(ordered) - 1):
            hi = ordered[i][1]
            next_lo = ordered[i + 1][0]
            if hi is None or hi > next_lo:
                raise AgeRangeValidationError(
                    f"This overlaps {format_age_range(*ordered[i + 1])}. Change one of them."
                )
        if tag_id is None and len(ordered) > 1:
            for mn, un in ordered:
                if mn == 0 and un is None:
                    raise AgeRangeValidationError(
                        "All ages stands alone; remove the other ranges."
                    )

    return checked


def join_ranges(items) -> list[tuple[int, Optional[int], Optional[int]]]:
    """The editor's join. Each item is checked exactly as `validate_ranges`
    checks it (the same plain-words refusals), then, inside one set (one
    `tag_id`; office-wide rows never join program rows), ranges that overlap or
    touch become one: sorted by start, the next range joins when it starts at
    or before the current one's end (an open end takes everything after it;
    otherwise the greater end wins). All ages absorbs the rest of its set. A
    gap stays two ranges. Returns the joined `(min, under, tag_id)` triples,
    which can only be fewer.

    Only the editor's save path calls this (`age_filter.check_age_payload`,
    which then runs the strict `validate_ranges` on the result, so the maximum
    of 4 is judged on the joined list). Other writers
    never call it: a reading that overlaps is still refused there."""
    if not isinstance(items, list):
        raise AgeRangeValidationError("Ages must be a list.")
    checked: list[tuple[int, Optional[int], Optional[int]]] = []
    for item in items:
        # One item at a time through the strict check: its bound and shape
        # rules and sentences, never its overlap rule or its maximum.
        checked.extend(validate_ranges([item]))

    by_set: dict[Optional[int], list[tuple[int, Optional[int]]]] = {}
    for mn, un, tag_id in checked:
        by_set.setdefault(tag_id, []).append((mn, un))

    joined: list[tuple[int, Optional[int], Optional[int]]] = []
    for tag_id, rows in by_set.items():
        ordered = sorted(rows, key=lambda r: (r[0], r[1] is None, r[1] or 0))
        cur_lo, cur_hi = ordered[0]
        for lo, hi in ordered[1:]:
            if cur_hi is None or lo <= cur_hi:
                cur_hi = None if (cur_hi is None or hi is None) else max(cur_hi, hi)
            else:
                joined.append((cur_lo, cur_hi, tag_id))
                cur_lo, cur_hi = lo, hi
        joined.append((cur_lo, cur_hi, tag_id))
    return joined


_ONE_AGE_ONLY = re.compile(r"(?:ages? )?([0-9]{1,3})( months?)? only", re.I)
# Short ways to write a cell, put in the words `read_sentence` reads: "Adults (18+)", "<18", "18 plus", "over 18".
# "Over" is read from 18 up, where it means adults; "over 12" could start at 12 or at 13, so it is not read.
_CELL_SHORT_FORMS = (
    (re.compile(r"adults? ?\(([^()]+)\)", re.I), r"adults \1"),
    (re.compile(r"< ?([0-9].*)"), r"under \1"),
    (re.compile(r"([0-9]{1,3}(?: years?| yrs?| months?)?) ?plus", re.I), r"\1 and over"),
    (re.compile(r"over ((?:1[89]|[2-9][0-9])(?: years?| yrs?)?)", re.I), r"\1 and over"),
)


def read_cell(text: str) -> Optional[list[Range]]:
    """The ages a spreadsheet's "ages seen" cell names, or None when it does not say them plainly. Reads every
    wording `format_ranges` writes back as the same ranges, and what `read_sentence` reads for sure ("5-12",
    "18 and up", "Adults"), with the short forms above. Several are separated by " · " or ";". Like every
    reading, ranges that overlap are refused, and ranges that touch stay as written."""
    whole = _straighten_quotes(text or "").replace("&", " and ").strip()
    rows: list[Range] = []
    parts = [p.strip() for p in re.split("[·;]", whole) if p.strip()]
    if not parts:
        return None
    for part in parts:
        for form, words in _CELL_SHORT_FORMS:
            short = form.fullmatch(part)
            if short:
                part = short.expand(words)
                break
        one = _ONE_AGE_ONLY.fullmatch(part)
        if one:
            low = _to_months(int(one.group(1)), "months" if one.group(2) else "years")
            rows.append((low, low + (1 if one.group(2) else 12)))
        elif part.casefold() == "all":
            rows.append((0, None))
        elif len(parts) > 1 and _is_birth_to_three(part):
            # Alone, "0-3" is under 3; beside "4-12" it is through 3. Cut apart like this it could be either.
            return None
        else:
            reading = read_sentence(f"Ages seen: {part}", subject="office")
            if reading.outcome != "clear":
                return None
            rows += reading.rows or []
    try:
        return [(m, u) for m, u, _ in validate_ranges(
            [{"min_age_months": m, "under_age_months": u} for m, u in rows])]
    except AgeRangeValidationError:
        return None


# ---------------------------------------------------------------------------
# 9. Canonical tokens
# ---------------------------------------------------------------------------


def canonical_range_token(
    min_age_months: int,
    under_age_months: Optional[int],
    *,
    tag_type: Optional[str] = None,
    tag_name: Optional[str] = None,
) -> str:
    """The `directory_sources.value` token for one row: `"<min>-<under>"` for
    a subject's own row, or `"<min>-<under>|<tag_type>:<tag name>"` for a
    program row. The program part uses the tag's type and name, never its
    id."""
    under_part = "" if under_age_months is None else str(under_age_months)
    base = f"{min_age_months}-{under_part}"
    if tag_type and tag_name:
        return f"{base}|{tag_type}:{tag_name}"
    return base


def parse_range_token(token: str) -> tuple[int, Optional[int], Optional[str], Optional[str]]:
    """The inverse of `canonical_range_token`: splits at the first "|" and,
    after it, at the first ":" (a tag type never contains ":")."""
    base, _, program_part = token.partition("|")
    min_str, _, under_str = base.partition("-")
    mn = int(min_str)
    un = int(under_str) if under_str else None
    tag_type = tag_name = None
    if program_part:
        tag_type, _, tag_name = program_part.partition(":")
    return mn, un, (tag_type or None), (tag_name or None)


# ---------------------------------------------------------------------------
# 10. The change note
# ---------------------------------------------------------------------------


def describe_change(
    before: list[Range],
    after: list[Range],
    *,
    cleared: bool = False,
    read_through_mark: bool = False,
) -> str:
    """"Adds: {text}" and "Removes: {text}", computed from the difference
    of the two interval sets. A cleared set reads "Clears all ages", plus
    "Ends the hint from the Pedi mark" when the office is read through its
    mark."""
    if cleared:
        note = "Clears all ages"
        if read_through_mark:
            note += ". Ends the hint from the Pedi mark"
        return note

    # Computed from the difference of the two interval SETS -- the ages
    # covered, not the stored rows themselves, so a re-cut boundary (e.g.
    # (0, 228) -> (0, 216) + a new (216, 228) elsewhere) reads as the one age
    # span that actually changed.
    merged_before = _merge_intervals(before)
    merged_after = _merge_intervals(after)
    added: list[Range] = []
    for span in merged_after:
        added.extend(_subtract(span, merged_before))
    removed: list[Range] = []
    for span in merged_before:
        removed.extend(_subtract(span, merged_after))
    added.sort(key=lambda r: r[0])
    removed.sort(key=lambda r: r[0])

    parts = []
    if added:
        parts.append(f"Adds: {format_ranges(added)}")
    if removed:
        parts.append(f"Removes: {format_ranges(removed)}")
    return "; ".join(parts)
