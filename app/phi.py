"""Patient-information patterns shared with the browser.

The API reads raw and normalized text and returns findings in rule order.
The shared inputs and expected results live in tests/fixtures/phi_parity_corpus.json.

- **`re.ASCII` throughout, for `\\w`, `\\d` and `\\b`.** Those three are
  ASCII-only in JavaScript; Python's are Unicode-aware for `str` patterns by
  default. Without the flag the two engines would disagree on non-ASCII text --
  the server would flag things the browser never warned about, which is
  exactly the drift the parallel rule lists exist to prevent.
- **`\\s` is not ASCII-only in either engine, on purpose, so the two are
  brought into line by hand.** Unlike
  `\\w`/`\\d`/`\\b`, JavaScript's `\\s` already matches a wide Unicode space
  set -- NBSP, the general space-separator category, line and paragraph
  separators, and the BOM -- while Python's `\\s` even under `re.ASCII` matches
  only `[ \\t\\n\\r\\f\\v]`. A non-breaking space the browser's checks treat as
  a separator (inside an SSN, after an MRN marker, between "patient" and a
  name) must not pass the server unflagged over a direct API call. `_WS` below
  is that wider set, spelled out the same way as `_DASHES`: an explicit class
  reads identically in both files and cannot drift as a Unicode table updates,
  which `\\s` itself might if this were routed through it instead.
- **A shared pre-pass runs before every rule.** `_normalize` folds compatibility forms (ligatures, fullwidth
  and superscript digits and letters...), drops zero-width and other format
  characters, maps a fixed list of hyphen look-alikes to `-`, and maps space,
  line and paragraph separators to a plain space. It runs identically in the
  web app's copies, and only the copy the checks read is touched -- nothing
  here rewrites a stored value. `_WS` above still matters even with the
  pre-pass in place: it is a second, independent guard on the same spaces,
  and it keeps the file's own claim of `\\s` parity true on its own.
- **Detection never narrows.** Dropping a format character can delete the
  only thing separating two words -- "SYNTHETIC" and "MRN" glued by a soft
  hyphen read as two words on either side of a boundary before the pre-pass,
  and as one word with no boundary at all after it, so the pre-pass alone
  would miss shapes the raw text shows. `detect()` checks the *raw* text and
  the pre-passed text and returns the union of what either finds: the
  pre-pass only ever adds matches (glued look-alikes, NBSP inside a literal
  marker phrase...), it never takes one away. The parity corpus's `glue_*`
  and `nfd_name`/`comb_dob` cases pin this.
- **Flags are per rule, not global.** Four rules are case-insensitive; the
  `patient-name` rule is *not*, because its `[A-Z][a-z]{2,}` is what
  distinguishes a name from a sentence. Folding case there would flag "patient
  portal" in every ticket about the patient portal. The marker word itself
  is lower-case only, so a label such as "Patient: Jane Doe" is a known gap
  of this rule: a capitalized marker also starts ordinary directory text
  ("New patient: Next available in 3 weeks", "Pt. Alder Rd") that must
  never be refused or cleared.
- **`sample` is truncated at 40 characters, as the browser does.** The excerpt
  exists so a reviewer can see what tripped the rule without the report
  becoming a second copy of the text.

The record and member marker patterns place word boundaries only after
word characters. Marker alternatives ending in a hash accept a space next.
"""
import re
import unicodedata
from collections.abc import Container
from typing import NamedTuple

# --- the shared pre-pass -----------------------------------------------------
#
# Two of its choices rest on one reason: an explicit list cannot silently
# drift as Unicode adds characters, where a general category can.
#
# 1. Hyphen look-alikes map to '-' from this exact list, never "Pd minus a few
#    exceptions". A category-based list would change with each runtime's
#    bundled Unicode tables, so Python and Node could disagree until both
#    updated. NFKC already turns U+2011 into U+2010,
#    U+207B/U+208B into U+2212 and U+FE63/U+FF0D into '-' before this runs, so
#    those three are not repeated here. Dashes that people use to write a
#    range are not on the list: "born 10/1-3/31" written with a range dash
#    must still read as a date range, not a birth date.
#    U+2212 (MINUS SIGN) is category Sm, not Pd, and is listed for that reason.
#
#    Built from `chr()` over plain hex integers, deliberately, rather than as
#    a string literal with `\u`/`\U` escapes or the characters typed in
#    directly: near-identical dash glyphs are exactly the sort of
#    thing that is easy to mistype, mis-paste or silently mangle in an editor
#    or a text-handling tool, and a reviewer cannot audit a difference they
#    cannot see. A list of codepoints in decimal-adjacent hex is unambiguous
#    however it is rendered.
_DASH_CODEPOINTS = (
    0x058A, 0x05BE, 0x1400, 0x1806, 0x2010, 0x2011, 0x2012, 0x2212,
    0x2E17, 0x2E1A, 0x2E40, 0x2E5D, 0x30A0, 0x10D6E, 0x10EAD,
)
_DASH_SET = frozenset(chr(cp) for cp in _DASH_CODEPOINTS)

# 2. U+FEFF (BOM / zero-width no-break space) moves from the "drop format
#    characters" step to the "map to a space" step. Simply deleting it would
#    glue an SSN's two digit groups together with no separator left between
#    them for the `ssn` rule to find; mapping it to a space keeps an SSN
#    whose digit groups are split by a BOM refused. Built the same way as the dashes above,
#    for the same reason -- U+FEFF renders as nothing at all.
_FEFF = chr(0xFEFF)

# Outlined Latin capitals (U+1CCD6-U+1CCEF) and outlined digits (U+1CCF0-
# U+1CCF9) fold to A-Z and 0-9 before NFKC, from this explicit table. NFKC
# maps them the same way only on a runtime whose Unicode tables include
# version 16.0 (Python 3.14 and later); the table gives every supported
# Python the same result, so an SSN or a date written in outlined digits is
# read as plain digits everywhere. Each character maps to exactly one, so no
# offset moves.
_OUTLINED_FOLD = {
    **{0x1CCD6 + i: chr(ord("A") + i) for i in range(26)},
    **{0x1CCF0 + i: chr(ord("0") + i) for i in range(10)},
}

# 3. A character whose own NFKC form is longer than this many characters is
#    read as a plain separator instead of being handed to the bulk `normalize`
#    call below. U+FDFA (ARABIC LIGATURE SALLALLAHOU ALAYHE WASALLAM) folds to
#    18 characters under NFKC; a long run of it makes CPython's
#    `unicodedata.normalize` grow superlinearly in the *output* length
#    (roughly 21 ms for 10k input characters, 4.2 s for 133k), and the
#    per-character loop below then walks
#    that output too. Both stages are unbounded on a string this module does
#    not control the length of. `_nfkc_expands` below intervenes *before* the
#    bulk call: an expanding character never reaches it, so its output can
#    never be larger than its input. 4 is chosen because every rule marker's
#    own separator handling already treats a lone character as a boundary; a
#    real hyphen, space or punctuation mark never expands past itself, so the
#    cutoff only ever catches compatibility ligatures and similar long forms.
#
#    Measured **in code points**, in every copy: Python's `len()` on a `str`
#    counts code points, while JavaScript's `.length` counts UTF-16 units.
#    Nine astral characters (U+1D160-U+1D164, U+1D1BD-U+1D1C0; musical
#    symbols) have an NFKC form of 3 code points but 6 UTF-16 units, so a
#    copy that read `.length` would call them "expanding" while this file
#    does not. The web app's copies spread the string (`[...s]`) instead, to
#    count the same thing this file does. See the parity corpus's
#    `r6_glue_astral_len3` case.
_NFKC_EXPAND_LIMIT = 4

# 4. The stream-safe bound (UAX #15's "stream-safe text format" idea,
#    simplified for this use): NFKC's canonical reordering step is quadratic over a long run of
#    combining marks (general category M) even when none of them individually
#    expands past `_NFKC_EXPAND_LIMIT` -- `_nfkc_expands` never fires for a
#    bare combining mark (`unicodedata.decomposition` is "" for an atomic
#    accent like U+0301), so 100 KB of alternating U+0301/U+0316 would reach
#    the bulk `normalize` call untouched and take well over a second; the same
#    100 KB takes a few milliseconds once every run over 30 is cut.
#    `_collapse_mark_runs` below runs before
#    `_nfkc_expands`' per-character bound and before the bulk NFKC call: any
#    run of more than this many consecutive category-M characters is replaced,
#    past the 30th, by a single plain space -- read as one separator, the same
#    way an expanding character or a Zs character already is, never simply
#    dropped (a deleted run could glue two words together the same way a
#    dropped format character can -- see `detect`'s "never narrows" docstring
#    note). 30 is UAX #15's own stream-safe bound (a Combining Grapheme Joiner
#    is inserted after 30 non-starters); this file collapses the excess to one
#    separator instead of inserting a joiner, because nothing here needs the
#    marks preserved for display -- only for whichever rule's separator class
#    they might otherwise satisfy, and a run this long is never a real
#    diacritic on a real letter.
_MAX_MARK_RUN = 30

# 5. The hard ceiling: text longer than this many code points is not scanned
#    at all -- `detect` returns the one `too_long` finding without touching
#    `_normalize`, `_nfkc_expands` or the mark-run collapse, so nothing
#    downstream of this constant is ever asked to process more than this many
#    characters. Items 3 and 4 above still need it: bound #3 only shrinks a
#    *character*, bound #4 only shrinks a *run*, but neither stops a caller
#    from handing this module an unbounded string of ordinary, non-expanding,
#    non-combining characters in the first place.
#    Exported so callers can refuse *before* calling `detect` and answer their
#    own "too long" response naming the field -- this module raises nothing
#    and never sees the field name, so it cannot build that response itself
#    (see the module docstring's note on `phi_guard.check_text`, the door, and
#    `phi_sweep.py`, the daily sweep, both of which import this constant).
#    20,000 comfortably covers every legitimate free-text field's own schema
#    ceiling (`MAX_OFFICE_NOTES` 4,000, `MAX_TICKET_BODY` 4,000) with
#    headroom.
MAX_INPUT_CODEPOINTS = 20_000

def _compute_expanding_chars() -> frozenset[str]:
    """Every character whose own NFKC form is longer than `_NFKC_EXPAND_LIMIT`
    code points, walking the whole assigned Unicode range once. Nineteen
    characters (nine Arabic presentation-form ligatures and squared
    compatibility ideographs, plus U+FDFA/U+FDFB) -- a small, fixed set, not
    one this module needs to grow at runtime."""
    found = []
    for cp in range(0x80, 0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        if unicodedata.decomposition(ch) and len(unicodedata.normalize("NFKC", ch)) > _NFKC_EXPAND_LIMIT:
            found.append(ch)
    return frozenset(found)


# Computed once, at import time, rather than cached per distinct character
# seen: a per-character cache would grow one entry for every distinct
# non-ASCII character `_nfkc_expands` was ever asked about, unbounded for the
# life of the process (about 1.1 million entries, ~102 MB, once every
# assigned code point has passed through), and an unauthenticated caller can
# feed it. The set this module actually cares about is small and static
# (Unicode's decomposition mappings never change at runtime), so it is built
# once here instead.
_EXPANDING_CHARS: frozenset[str] = _compute_expanding_chars()


def _nfkc_expands(ch: str) -> bool:
    """Whether `ch` alone would grow past `_NFKC_EXPAND_LIMIT` code points
    under NFKC -- a plain set-membership check against `_EXPANDING_CHARS`,
    computed once at import (see above) rather than per call."""
    return ch in _EXPANDING_CHARS


def _collapse_mark_runs(text: str) -> str:
    """Every run of more than `_MAX_MARK_RUN` consecutive general-category-M
    (Mn/Mc/Me) characters, replaced past the 30th by one plain space -- see
    point 4 above `_MAX_MARK_RUN`. Runs of 30 or fewer are left untouched
    (NFKC's canonical reordering is linear at that length), so this only ever
    intervenes on a shape no legitimate diacritic run produces."""
    out: list[str] = []
    run = 0
    for ch in text:
        if unicodedata.category(ch)[0] == "M":
            run += 1
            if run <= _MAX_MARK_RUN:
                out.append(ch)
            elif run == _MAX_MARK_RUN + 1:
                out.append(" ")
            # else: already represented by the one space above; drop it
        else:
            run = 0
            out.append(ch)
    return "".join(out)


def _normalize(text: str) -> str:
    """The pre-pass every rule reads instead of the original text: fold
    outlined letters and digits (see `_OUTLINED_FOLD`), cut long
    combining-mark runs (see `_collapse_mark_runs`), bound what NFKC may
    expand (see `_nfkc_expands` above), then NFKC, then drop format
    characters (Unicode category Cf) other than U+FEFF, map the explicit
    hyphen list above to '-', and map space/line/paragraph separators (Zs, Zl,
    Zp) and U+FEFF to ' '. A finding's `start`/`end`/`sample` are offsets into
    *this* normalized copy, never the original -- nothing here rewrites what
    is stored, and no caller may index the original with them (nothing shows
    the text at all, so nothing does).

    Callers are expected to have already refused anything over
    `MAX_INPUT_CODEPOINTS` (see `detect`) -- the mark-run and per-character
    bounds below shrink what a long string can grow *into* under NFKC, but
    neither shrinks the string's own length coming in, which is the ceiling's
    job, not this function's.
    """
    text = _collapse_mark_runs(text.translate(_OUTLINED_FOLD))
    bounded = "".join(" " if _nfkc_expands(ch) else ch for ch in text)
    text = unicodedata.normalize("NFKC", bounded)
    out: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Cf" and ch != _FEFF:
            continue
        if ch in _DASH_SET:
            out.append("-")
        elif cat in ("Zs", "Zl", "Zp") or ch == _FEFF:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


# --- the whitespace `\s` itself misses ---------------------------------------
#
# Every character JavaScript's `\s` treats as a space: TAB/LF/VT/FF/CR/SPACE
# (already matched by plain `\s` under `re.ASCII`), then NBSP, OGHAM SPACE
# MARK, EN QUAD .. HAIR SPACE (eleven characters), LINE SEPARATOR, PARAGRAPH
# SEPARATOR, NARROW NBSP, MEDIUM MATHEMATICAL SPACE, IDEOGRAPHIC SPACE and
# ZWNBSP/BOM. Used in place of `\s` in every rule pattern below that has a
# separator to widen. `\t`, `\n`, `\x0b`, `\x0c` and `\r` stay regex escapes
# here (the regex engine reads them); the Unicode half is built from `chr()`
# over hex codepoints, for the same audit-over-appearance reason as
# `_DASH_CODEPOINTS` above -- most of these render as plain blank space, some
# render identically to each other, and one (the BOM) renders as nothing.
_WS_CODEPOINTS = (
    0x00A0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF,
)
_WS = r"\t\n\x0b\x0c\r " + "".join(chr(cp) for cp in _WS_CODEPOINTS)

# --- an office phone after an insurance marker is not a member ID -----------
#
# "Insurance # 262-555-0199" and "Insurance number 1-800-555-0199" must pass;
# "member ID XZ8823" and "member ID 262-555-01999" (not phone-shaped: five
# digits in the last group) must still match. The `(?=[\w-]{4})` ahead of the
# negative lookahead changes no result on the parity corpus -- it is a cheap
# pre-check that skips the costlier phone-shape test at positions that could
# not match anyway, which otherwise gets retried at every offset inside a long
# run of the widened whitespace class above.
_MEMBER_ID_TAIL = r"(?=[\w-]{4})(?!(?:1-)?\d{3}-\d{3}-\d{4}(?![\w-]))[\w-]{4,}"

# --- a linear separator -----------------------------------------------------
#
# `mrn` and `member-id` must not spell their optional ":"/"#" as two adjacent
# variable-length runs of the same class: `[WS]*[:#]?[WS]*`. Over a long run
# of nothing but whitespace, that is two quantifiers with nothing to tell them
# apart -- every way of splitting N whitespace characters between the first
# `[WS]*` and the second is retried once the `[\w-]{4,}` tail fails to find an
# identifier, which is quadratic in the run's length (about 10 s at 32,000
# characters, four times as long each time the run doubles). A door check that
# reads every payload string pays this on every save, and Python's `re` holds
# the GIL while it runs, so one long note stalls the whole process for other
# requests too. `_SEP` says the same thing -- an optional separator letter
# surrounded by optional whitespace -- without the ambiguity: the trailing
# `[WS]*` only ever runs immediately after a literal `:` or `#`, so a run of
# plain whitespace is consumed once, by the leading `[WS]*`, with nothing left
# to backtrack into.
_SEP = r"[" + _WS + r"]*(?:[:#][" + _WS + r"]*)?"

# Kept in the browser's order so the two lists diff against each other.
RULES: tuple[tuple[str, str, "re.Pattern[str]"], ...] = (
    (
        "ssn",
        "Looks like a Social Security number",
        # Requires the dashes or spaces: a bare 9-digit run is far more often a
        # fax, an NPI or a claim number than an SSN. The separator is _WS, not
        # bare \s -- see `_WS` and the module docstring.
        re.compile(r"\b\d{3}[-" + _WS + r"]\d{2}[-" + _WS + r"]\d{4}\b", re.ASCII),
    ),
    (
        "dob",
        "Looks like a date of birth",
        # A date alone is ordinary here ("re-verify 03/2026"), so this only
        # fires when a birth-date word sits next to one.
        re.compile(
            r"\b(?:dob|d\.o\.b\.?|date of birth|born(?: on)?)\b"
            r"[^\n]{0,15}?\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b",
            re.IGNORECASE | re.ASCII,
        ),
    ),
    (
        "mrn",
        "Looks like a medical record number",
        # The word boundary sits inside the branches that end in a word
        # character, never after one that can end in `#` -- see the module
        # docstring. Mirrored in the web app's copy; change both together.
        re.compile(
            r"\b(?:mrn\b|medical record\b(?: number\b| #)?|chart (?:number\b|#))"
            + _SEP + r"[\w-]{4,}",
            re.IGNORECASE | re.ASCII,
        ),
    ),
    (
        "member-id",
        "Looks like a member or subscriber ID",
        # Same boundary placement as mrn, for the same reason. The tail is
        # _MEMBER_ID_TAIL, not a bare [\w-]{4,} -- see the note above it: an
        # office phone written after the marker is not a match.
        re.compile(
            r"\b(?:member|subscriber|policy|insurance)[" + _WS + r"]*(?:id\b|number\b|#)"
            + _SEP + _MEMBER_ID_TAIL,
            re.IGNORECASE | re.ASCII,
        ),
    ),
    (
        "patient-name",
        "Looks like a patient name",
        # "patient Alvarez", "pt. J. Chen". The marker word is what makes this
        # safe to flag -- a bare capitalized name is far more often a provider
        # or a clinic. The stop-list rules out the ordinary directory phrases
        # that would otherwise trip it ("Pedi pt. Only", "pt. Referrals").
        #
        # Case-sensitive on purpose. See the module docstring.
        re.compile(
            r"\b(?:patient|pt\.?|client)[" + _WS + r"]+(?:[A-Z]\.?[" + _WS + r"]*){0,2}"
            r"(?!Only|Referral|Portal|Access|Intake|Info|Services|Care|Visits|Forms"
            r"|Volume|Panel|Population|Load\b)[A-Z][a-z]{2,}",
            re.ASCII,
        ),
    ),
)

# Every rule name, for validating a filter and for documenting the report. A
# tuple rather than a set so it keeps the browser's order when it is rendered.
RULE_NAMES: tuple[str, ...] = tuple(name for name, _, _ in RULES)

# Directory labels use the identifier rules. Office and place names can
# start with a patient marker. Personal display names also use patient-name.
IDENTIFIER_RULES: tuple[str, ...] = tuple(name for name in RULE_NAMES if name != "patient-name")

# Matches the browser's `truncate`.
MAX_SAMPLE_CHARS = 40

# Below this the browser does not scan at all, and neither do we: no rule here
# can match three characters, so the check is a cheap skip rather than a policy.
MIN_SCAN_CHARS = 4

# Text over `MAX_INPUT_CODEPOINTS` is reported as one `"too_long"` finding,
# never as `[]`: every caller (the door's `phi_guard.check_text`, the web
# app's copies) reads an empty list as "safe to save", and text that was
# never read must not pass as text that was read and found clean. A synthetic
# SSN padded past the ceiling with ordinary filler is therefore refused, not
# stored. `"too_long"` is not a name in `RULES`/`RULE_NAMES` -- it is not a
# patient-identifier judgment, it is "this was never read at all" -- so it is
# never counted alongside a real rule match
# (`test_rule_names_keep_the_browsers_order` in `tests/test_phi_review.py`
# pins the five-name list), and a caller that only checks "is `rule` one of
# `RULE_NAMES`" still sees a refusal, not a silent pass. `TOO_LONG_LABEL` is
# spelled out once here and copied verbatim into the web app's copies, the
# same word-for-word rule this module's docstring holds every other label to.
TOO_LONG_LABEL = "This text is too long to check safely"


class Finding(NamedTuple):
    """One rule that matched, and where.

    `start`/`end` are offsets into whichever copy actually matched: the
    normalized copy (`_normalize`) if it did, the original text if only
    that one did (see `detect`'s docstring). Either way
    they are offsets into a copy, not necessarily the text as passed in -- the
    pre-pass can change length (NFKC folds a ligature into two letters, a
    dropped format character removes one). No caller may index the original
    with these; nothing shows the text at all, so nothing does. `sample`
    is the matched text, stripped and truncated -- what a reviewer reads.
    """
    rule: str
    label: str
    sample: str
    start: int
    end: int


def _truncate(s: str, n: int = MAX_SAMPLE_CHARS) -> str:
    return f"{s[:n]}…" if len(s) > n else s


def detect(text: str, rules: Container[str] | None = None) -> list[Finding]:
    """Every rule that matches `text`, at most one finding per rule -- except
    that text longer than `MAX_INPUT_CODEPOINTS` is not scanned at all and
    this returns exactly one `Finding` instead, `rule="too_long"`
    (`label=TOO_LONG_LABEL`, `sample=""`, `start=0`, `end=len(text)`), before
    `_normalize`, `_nfkc_expands` or any rule in `RULES` ever sees the text.
    The bound is itself a finding, never `[]`, because every caller reads an
    empty list as "nothing to refuse" (see `TOO_LONG_LABEL`'s comment above).
    It is an exact, O(1)-in-the-scan bound: the length check runs before
    anything else and nothing past it is touched. A caller that wants to name
    its own field in a "too long" response reads `rule == "too_long"` off
    the one finding it gets back rather than checking the length itself (see
    the module docstring's note on `phi_guard.check_text`, the door check,
    and `phi_sweep.py`, the daily sweep, which checks the length itself
    first so it is never the one to call `detect` on an over-ceiling
    stored value at all -- see that module's own `_bounded_findings`).

    One finding per rule rather than per match, mirroring the browser: a note
    carrying three dates of birth is one thing to fix, not three warnings to
    dismiss. The findings come back in RULES order, which is stable, so two
    scans of the same text produce the same report.

    Each rule is checked against *two* copies ("detection never narrows" --
    see the module docstring): the shared pre-pass (`_normalize`) and the
    original text, unmodified. A rule matches when
    either copy matches, and the pre-passed copy is tried first -- it is
    always tried, on every rule, even after the raw copy would already have
    matched something, because the two copies can catch *different* rules on
    the same string. Neither copy is ever written back to whatever `text`
    came from; both are local to this call.

    `start`/`end` are offsets into whichever copy actually matched (see
    `Finding`); a caller that wants "was this rule found" needs only `rule`.

    `rules`, when given, names the rules to run (a subset of `RULE_NAMES`,
    such as `IDENTIFIER_RULES` for a name); the rest are skipped. The
    `too_long` finding does not depend on it.
    """
    text = text or ""
    if len(text) > MAX_INPUT_CODEPOINTS:
        return [Finding(rule="too_long", label=TOO_LONG_LABEL, sample="", start=0, end=len(text))]
    norm = _normalize(text)
    found: list[Finding] = []
    for rule, label, pattern in RULES:
        if rules is not None and rule not in rules:
            continue
        m = pattern.search(norm) if len(norm) >= MIN_SCAN_CHARS else None
        if m is None and len(text) >= MIN_SCAN_CHARS:
            m = pattern.search(text)
        if m is None:
            continue
        raw = m.group(0)
        # Strip for display only. The offsets stay against the untrimmed match,
        # so they still bracket what the rule actually matched.
        found.append(Finding(
            rule=rule,
            label=label,
            sample=_truncate(raw.strip()),
            start=m.start(),
            end=m.end(),
        ))
    return found


def has_phi(text: str) -> bool:
    """Whether any rule matches. The browser's `hasSensitive`."""
    return bool(detect(text))
