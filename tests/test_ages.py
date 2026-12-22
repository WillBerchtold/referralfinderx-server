"""Tests for `app/ages.py`: the age-range reader, parser, validator and display helpers.

Every numeric and scope expectation is pinned in the fixture
`tests/fixtures/age_ranges_cases.json`, read by path so the web app's matching
tests run the same rows.

The sentence reader reads whole sentences against closed shapes. Its outcomes
are clear, word_only, look and none, and a small labeller (never decisive)
names why a "look" is a look. The tests pin what the reader promises: a "clear"
row's exact stored range never changes, and nothing that was not a wrong clear
before ever becomes one. The probe tables are read the same way; see
`_reading_satisfies_req`.
"""
import json
import re
import re._constants as _C
import re._parser as _P
import string
from pathlib import Path

import pytest

from app import ages

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "age_ranges_cases.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _t(row):
    return tuple(row)


def _rows(rows):
    return [_t(r) for r in rows]


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", FIXTURE["display"], ids=lambda c: c["shown"])
def test_display_pinned_cases(case):
    m, u = case["stored"]
    assert ages.format_age_range(m, u) == case["shown"]


@pytest.mark.parametrize(
    "case", FIXTURE["display_lists"], ids=lambda c: c["shown"]
)
def test_display_band_list_join(case):
    assert ages.format_ranges(_rows(case["stored"])) == case["shown"]


def test_format_ranges_sorts_by_min():
    assert ages.format_ranges([(216, None), (0, 36)]) == "Children under 3 · Adults 18 and over"


def test_singular_month_wording():
    assert ages.format_age_range(0, 1) == "Infants under 1 month"
    assert ages.format_age_range(1, 2) == "Age 1 month only"


@pytest.mark.parametrize("case", FIXTURE["display_sentences"], ids=lambda c: c["shown"])
def test_display_sentence_join_pinned_cases(case):
    assert ages.format_ranges_as_sentence(_rows(case["stored"])) == case["shown"]


@pytest.mark.parametrize("case", FIXTURE["change_notes"], ids=lambda c: c["note"])
def test_describe_change_pinned_cases(case):
    assert ages.describe_change(_rows(case["before"]), _rows(case["after"])) == case["note"]


def test_span_table_every_word_maps_to_its_span_and_side():
    # Every word of the span table maps to its span and side (including
    # "baby"/"babies"), and the live table and the pinned table cover exactly
    # the same words.
    for word, min_m, under_m, side in FIXTURE["span_table"]:
        assert ages.GROUP_SPANS[word] == (min_m, under_m, side)
    assert set(ages.GROUP_SPANS) == {row[0] for row in FIXTURE["span_table"]}


# ---------------------------------------------------------------------------
# Input cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", FIXTURE["input"], ids=lambda c: c["typed"])
def test_input_cases_store_and_preview(case):
    m, u = case["stored"]
    shown = ages.format_age_range(m, u)
    assert case["preview"].startswith(shown)


# ---------------------------------------------------------------------------
# Parser: `parse_age_phrase` is a phrase-to-range parser, not a
# sentence-acceptance check; it carries no shape or whitelist logic.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", FIXTURE["parse"], ids=lambda c: c["phrase"] + "|" + c["context"])
def test_parser_pinned_cases(case):
    expected = None if case["expected"] is None else _rows(case["expected"])
    assert ages.parse_age_phrase(case["phrase"], case["context"]) == expected


def test_parser_and_under_never_exclusive():
    assert ages.parse_age_phrase("12 and under") == [(0, 156)]


def test_parser_gapped_and_overlapping_lists_are_none():
    assert ages.parse_age_phrase("ages 0-3 and 5-12") is None
    assert ages.parse_age_phrase("under 5, 6-12") is None


def test_parser_month_and_year_step_is_own_unit():
    assert ages.parse_age_phrase("0-11 months, 1-5 years") == [(0, 12), (12, 72)]
    assert ages.parse_age_phrase("birth to 12 months and 1 to 3 years") == [(0, 12), (12, 48)]


def test_parser_returns_none_for_weeks():
    assert ages.parse_age_phrase("6 weeks and up") is None
    assert ages.parse_age_phrase("2-6 weeks") is None


# ---------------------------------------------------------------------------
# read_sentence -- the whitelist of shapes
# ---------------------------------------------------------------------------


def _scope_kwargs(case):
    return dict(
        subject=case.get("subject", "office"),
        own_names=case.get("own_names"),
        place_names=case.get("place_names"),
        program_names=case.get("program_names"),
        person_names=case.get("person_names"),
    )


@pytest.mark.parametrize("case", FIXTURE["sentences"]["own"], ids=lambda c: c["sentence"])
def test_sentences_own_give_own_scope_and_reading(case):
    # A shape-matched, own-scope sentence still reads exactly the pinned
    # range (rows the whitelist sends to a person read "not_own").
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.scope == "own"
    assert reading.outcome == "clear"
    assert sorted(reading.rows) == sorted(_rows(case["expected_rows"]))


@pytest.mark.parametrize("case", FIXTURE["sentences"]["own_word_only"], ids=lambda c: c["sentence"])
def test_sentences_own_but_word_only_has_no_top(case):
    # A child-side group word with no band of its own never becomes a
    # silent "clear": it reads "word_only" when it matches shape S4 as a
    # bare group phrase, or "look" when the whitelist sends it to a person
    # instead (the safe default) -- never "clear".
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.outcome in ("word_only", "look")


@pytest.mark.parametrize("case", FIXTURE["sentences"]["own_unreadable"], ids=lambda c: c["sentence"])
def test_sentences_own_single_age_reads_look(case):
    # A single stated age (no band, no group word) matches no shape, and
    # the sentence carries an age cue, so it reads "look".
    sentence = case["sentence"]
    kwargs = dict(subject="office", own_names=["Downtown Pediatrics"], place_names=["Caledonia", "Brookfield"])
    reading = ages.read_sentence(sentence, **kwargs)
    assert reading.outcome == "look"


@pytest.mark.parametrize("case", FIXTURE["sentences"]["not_own"], ids=lambda c: c["sentence"])
def test_sentences_not_own_never_read_clear(case):
    # A sentence about someone else's ages, a referral, an insurance clause,
    # a negation or another place reaches the same "look"/"none" fork as
    # everything else that fails to match a shape. It must never read
    # clear -- that is the one invariant here (its exact reason can drift;
    # the reason label decides nothing).
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.outcome != "clear"


@pytest.mark.parametrize(
    "case", FIXTURE["sentences"]["own_population_mismatch"], ids=lambda c: c["sentence"]
)
def test_sentences_own_scope_but_population_mismatch_reads_look(case):
    # A group-word disagreement ("adults, and children ages 6-17") has no
    # outcome name of its own: `_wl_groups_agree` refuses to match the
    # shape's OBJ, and the sentence falls through to "look" since it still
    # carries an age cue.
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.outcome == "look"


@pytest.mark.parametrize("case", FIXTURE["sentences"]["person_scope"], ids=lambda c: c["sentence"])
def test_sentences_clinician_named_gives_person_scope(case):
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.scope == "person" or reading.outcome == "look"


@pytest.mark.parametrize("case", FIXTURE["sentences"]["program_scope"], ids=lambda c: c["sentence"])
def test_sentences_program_named_gives_program_scope(case):
    # Shape S1-program needs the literal word "program" after the program's
    # own name; a bare "ProgramName: ages" label (no shape matches it) is
    # safely "look" instead -- never a wrong scope.
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.scope == "program" or reading.outcome == "look"


@pytest.mark.parametrize("case", FIXTURE["sentences"]["person_subject"], ids=lambda c: c["sentence"])
def test_sentences_person_subject(case):
    reading = ages.read_sentence(case["sentence"], **_scope_kwargs(case))
    assert reading.scope == case["expected_scope"]
    if case["expected_rows"] is not None:
        assert reading.outcome == "clear"
        assert sorted(reading.rows) == sorted(_rows(case["expected_rows"]))
    else:
        assert reading.outcome != "clear"


# ---------------------------------------------------------------------------
# The reason labeller: a fixed set of direct examples, one per family in
# `_wl_label_reason`'s table plus the place/program/person fallbacks, and
# the test that no reason ever changes an outcome.
# ---------------------------------------------------------------------------

_LABEL_EXAMPLES = [
    ("We see patients on Medicare, ages 65+", "insurance_or_eligibility"),
    ("We accept referrals from Early Intervention for children 0-3", "referral_route"),
    ("We refer kids under 12 to Larkhaven", "sends_elsewhere"),
    ("The patient is 7 years old", "one_patient"),
    ("We do not see patients under 18", "negation"),
    ("Children under 12 are seen at our satellite clinic", "other_place"),
    ("Our Early Intervention program used to serve ages 0-3", "program_or_person"),
]


@pytest.mark.parametrize("sentence,expected_reason", _LABEL_EXAMPLES, ids=[e[0] for e in _LABEL_EXAMPLES])
def test_whitelist_label_reason_examples(sentence, expected_reason):
    reading = ages.read_sentence(
        sentence, subject="office",
        own_names=["Downtown Pediatrics"], place_names=["Caledonia", "Brookfield"],
        program_names=["Early Intervention"], person_names=["Dr. Quillane"],
    )
    assert reading.outcome == "look"
    assert reading.reason == expected_reason


def test_whitelist_labeller_never_changes_outcome(monkeypatch):
    # The reason is cosmetic. Forcing the labeller to always return one
    # fixed reason must not change a single outcome across the whole "look"
    # surface of the not_own/population_mismatch/unreadable fixture groups.
    before = [
        ages.read_sentence(c["sentence"], **_scope_kwargs(c)).outcome
        for group in ("not_own", "own_population_mismatch", "own_unreadable")
        for c in FIXTURE["sentences"][group]
    ]
    monkeypatch.setattr(ages, "_wl_label_reason", lambda *a, **kw: "some_other_reason")
    after = [
        ages.read_sentence(c["sentence"], **_scope_kwargs(c)).outcome
        for group in ("not_own", "own_population_mismatch", "own_unreadable")
        for c in FIXTURE["sentences"][group]
    ]
    assert before == after


# ---------------------------------------------------------------------------
# No function here rejects a sentence -- only a non-match does.
# A pathological or empty sentence never raises; it reads "none" or "look".
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "",
        "   ",
        "5-12" * 500,
        "​​​",
        "'''\"\"\"---___...???!!!",
        "We see " + "kids " * 2000 + "5-12",
        "０１２３４５",  # fullwidth digits
    ],
)
def test_whitelist_no_function_rejects_a_sentence(sentence):
    # Must not raise. A non-match (or no cue at all) is the only way a
    # sentence fails to read clear.
    reading = ages.read_sentence(sentence, subject="office", own_names=["Downtown Pediatrics"])
    assert reading.outcome in ("clear", "word_only", "look", "none")


# ---------------------------------------------------------------------------
# Shapes are compiled once per (subject, own_names, persons,
# programs).
# ---------------------------------------------------------------------------


def test_whitelist_shapes_compiled_once_per_combination():
    ages._wl_shapes_for.cache_clear()
    kwargs = dict(subject="office", own_names=["Downtown Pediatrics"], place_names=["Caledonia"])
    ages.read_sentence("We see children 0-3", **kwargs)
    ages.read_sentence("We see teens 13-17", **kwargs)
    ages.read_sentence("Ages 18+", **kwargs)
    info = ages._wl_shapes_for.cache_info()
    assert info.misses == 1
    assert info.hits >= 2


def test_whitespace_run_is_linear_time():
    # 100 KB of spaces and non-breaking spaces must normalize, and the whole
    # sentence must read, in a fraction of a second of computing time. A
    # pattern that starts over at every space takes more than ten seconds.
    import time

    s = "We see kids" + (" " * 60000) + (" " * 40000) + "5-12."
    t0 = time.process_time()  # not the clock: a busy machine makes others wait
    reading = ages.read_sentence(
        s, subject="office", own_names=["Bracklewood Valley Pediatrics"]
    )
    elapsed = time.process_time() - t0
    assert elapsed < 1, f"took {elapsed:.3f}s"
    assert reading.rows == [(60, 156)], reading


# ---------------------------------------------------------------------------
# Every vocabulary is a module-level tuple, pinned to the grammar text's
# own words plus GROUP_SPANS's own addition ("baby"/"babies", checked
# above by test_span_table_every_word_maps_to_its_span_and_side).
# ---------------------------------------------------------------------------


def test_whitelist_vocab_pins_the_grammar():
    assert ages._WL_ADV == (
        "now", "currently", "also", "still", "only", "proudly", "happily", "gladly",
    )
    assert ages._WL_SERVICE_VERB_BASE == (
        "see", "treat", "serve", "accept", "welcome", "care for", "work with",
        "provide care for", "provide care to",
    )
    assert ages._WL_SUBJ_WE_ROLE_WORDS == (
        "providers", "doctors", "physicians", "pediatricians", "clinicians",
        "therapists", "nurses", "nurse practitioners", "team", "staff",
    )
    assert ages._WL_SUBJ_IT_PLACE_WORDS == ("office", "practice", "clinic", "location")
    assert ages._WL_LABEL_WORDS == (
        "ages seen", "ages served", "accepted ages", "patient ages", "age range",
        "ages", "age", "pediatrics", "geriatrics", "peds", "pedi", "patients", "pts",
    )
    assert ages._WL_POP_WORDS == ("patients", "pts", "clients")
    assert ages._WL_SCHED_WORDS == (
        "mornings", "afternoons", "evenings", "daily", "weekdays", "weekends", "mon-fri",
    )
    assert ages._WL_S3_VERB_WORDS == ("welcome", "welcomed", "seen", "accepted")
    assert ages._WL_S4_TAIL_WORDS == ("only", "welcome", "seen", "accepted")
    # The tuples for the narrowed and added vocabulary, each pinned to the
    # grammar text.
    assert ages._WL_SERVICE_VERB_ING_S1 == (
        "seeing", "treating", "serving", "accepting", "welcoming", "caring for",
        "working with",
    )
    assert ages._WL_SERVICE_VERB_PAST == (
        "saw", "treated", "served", "accepted", "welcomed",
        "cared for", "worked with", "provided care for", "provided care to",
    )
    assert ages._WL_SCHED_WEEKDAYS == (
        "mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "saturdays", "sundays",
    )
    assert ages._WL_HEADING_EXTRA == ("now accepting", "now seeing")
    assert ages._WL_GROUP_EXCLUDE == ("paediatrics", "geriatrics")
    # The tuple for the "over/under" bound connectors.
    assert ages._WL_WORD_NUM_ONES == (
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
        "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
        "sixteen", "seventeen", "eighteen", "nineteen",
    )
    assert ages._WL_WORD_NUM_TENS == (
        "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    )
    assert ages._WL_WORD_NUMBERS == ages._WL_WORD_NUM_ONES + ages._WL_WORD_NUM_TENS + ("hundred",)


# ---------------------------------------------------------------------------
# Five reading cases, each with its own test.
# ---------------------------------------------------------------------------


def test_early_intervention_needs_no_printed_unit():
    kw = dict(subject="office")
    # A printed elaborated unit ("years old"/"years of age") defeats the
    # (0,36) early-intervention shortcut; the ordinary inclusive dash/to
    # reading -- (0,48) -- applies instead.
    r = ages.read_sentence("We see children 0-3 years old.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48)])
    r = ages.read_sentence("Ages: 0 to 3 years of age.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48)])
    # No unit at all, or a bare "years"/"yrs" (not "old"/"of age"), still
    # gets the exception.
    for s in ("We see children 0-3.", "We see children 0-3 years.", "birth to 3"):
        r = ages.read_sentence(s, **kw)
        assert (r.outcome, r.rows) == ("clear", [(0, 36)]), (s, r)


def test_dash_and_to_are_pair_adjustable_through_and_thru_are_not():
    kw = dict(subject="office")
    # "-"/"to": the pair rule applies (a shared bound reads as one range
    # each) -- unchanged behavior.
    r = ages.read_sentence("We see children ages 5-12 and 12-17.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 144), (144, 216)])
    # "through": never pair-adjusted, so an overlapping pair is unreadable
    # (a person looks), not silently merged/adjusted.
    r = ages.read_sentence("We see children ages 5 through 12 and 12 through 17.", **kw)
    assert r.outcome == "look"


def test_birth_through_never_pair_adjusted():
    kw = dict(subject="office")
    r = ages.read_sentence("We see children birth through 3.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48)])
    r = ages.read_sentence("We see children birth through 3 and 3 through 5.", **kw)
    assert r.outcome == "look"


def test_every_bound_of_24_months_or_more_is_whole_years():
    kw = dict(subject="office")
    # Open lower bound in months, not a whole number of years.
    r = ages.read_sentence("We see patients 25 months and older.", **kw)
    assert r.outcome == "look"
    # Explicit lower bound in months, not a whole number of years.
    r = ages.read_sentence("Ages: 30 months to 4 years.", **kw)
    assert r.outcome == "look"
    # Positive control: a whole-year open bound still reads clear.
    r = ages.read_sentence("We see patients 24 months and older.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(24, None)])


def test_every_service_verb_tense_beside_a_digit_is_a_cue():
    kw = dict(subject="office")
    for s in ("We provided care for 8.", "We cared for 12.", "We worked with 4."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)


# ---------------------------------------------------------------------------
# The code is narrowed to the printed grammar and widened where it was
# too narrow.
# ---------------------------------------------------------------------------


def test_narrowed_to_the_printed_grammar():
    kw = dict(subject="office", own_names=["Downtown Pediatrics"])
    narrowed_to_look = [
        "We see paediatrics under 18.",  # "paediatrics" is not a GROUP word
        "We see geriatrics 65 and older.",  # "geriatrics" is not a GROUP word
        "We see infants 3-6 months old.",  # "months old" is not a printed unit
        "We see infants 3-6 months of age.",  # "months of age" is not printed
        "We will now currently see children under 5.",  # will/are allow <=1 adverb
        "We are providing care for children under 5.",  # are/is has no "providing"
        "We see kids 5-12 monday to friday.",  # only "monday through friday"
        "We see kids 5-12 monday-friday.",  # same rule, second case
        "We see kids 5-12 on weekdays.",  # "on <weekday>s" is real days only
        "We see kids 5-12 on weekends.",  # same rule, second case
        "We see pts of all ages.",  # only "all ages"/"patients of all ages"
        "We see children clients under 5.",  # only patients/pts/pt after GROUP
    ]
    for s in narrowed_to_look:
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)
    # Positive controls: the printed forms these narrowed cases are beside
    # still read clear.
    r = ages.read_sentence("We see paediatric patients under 18.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 216)])
    r = ages.read_sentence("We see infants 3-6 months.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(3, 7)])
    r = ages.read_sentence("We will now see children under 5.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])
    r = ages.read_sentence("We are seeing children under 5.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])
    r = ages.read_sentence("We see kids 5-12 monday through friday.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 156)])
    r = ages.read_sentence("We see kids 5-12 on mondays.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 156)])
    r = ages.read_sentence("We see patients of all ages.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, None)])
    r = ages.read_sentence("We see children patients under 5.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])


def test_widened_lost_readings_recovered():
    kw = dict(subject="office")
    # "the location" as an office subject.
    r = ages.read_sentence("The location sees children under 5.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])
    # "in our/this location" in the tail.
    r = ages.read_sentence("We see children under 5 in this location.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])
    r = ages.read_sentence("We see children under 5 in our location.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 60)])
    # A bare "from" cue.
    r = ages.read_sentence("We see patients from 5 to 12.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 156)])
    # A word_only reading is recovered, not discarded.
    r = ages.read_sentence("Children are welcome.", **kw)
    assert (r.outcome, r.rows) == ("word_only", None)


# ---------------------------------------------------------------------------
# Six more reading cases, each with its own test.
# ---------------------------------------------------------------------------


def test_groups_agree_runs_on_s4_labels_too():
    kw = dict(subject="office")
    # A child-side S4 LABEL word (peds/pedi/pediatrics) is itself a group
    # word describing the whole object list -- an open band under it fails
    # the same "child-side needs a top" rule an inline group word would.
    for s in ("Peds: 12+.", "Pedi: 18+.", "Pediatrics: 18 and older.",
              "Pediatrics: adults 18 and older."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)
    # Positive controls: a capped band under the same labels still reads
    # clear, and a neutral label (not a GROUP_SPANS word) is unaffected.
    r = ages.read_sentence("Peds: 5-17.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 216)])
    r = ages.read_sentence("Pediatrics: birth through 21.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 264)])
    r = ages.read_sentence("Ages: 12+.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(144, None)])


def test_comma_and_never_joins_a_group():
    kw = dict(subject="office")
    # ", and" is the OBJS separator; the GROUP-word connector never
    # swallows it, or a distinct group/population word after it wrongly
    # glues into the previous object instead of starting a new one.
    r = ages.read_sentence("We see children, and teens 5-17.", **kw)
    assert r.outcome == "look"
    assert r.rows is None
    # Positive control: a bare " and " (no comma) still joins one GROUP.
    r = ages.read_sentence("We see children and teens 5-17.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 216)])
    # Positive control: an Oxford-comma LIST (bands, not group words) is
    # unaffected -- the LIST separator keeps ", and".
    r = ages.read_sentence("Ages 0-3, 4-12, and 13-17", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48), (48, 156), (156, 216)])


def test_semicolon_is_never_an_object_separator():
    kw = dict(subject="office")
    r = ages.read_sentence("We see children ages 5-12; teens 13-17.", **kw)
    assert r.outcome == "look"
    assert r.rows is None
    # Positive control: the printed ", and"/","/"and" separators still work.
    r = ages.read_sentence("We see children ages 5-12 and teens 13-17.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(60, 156), (156, 216)])


def test_leading_over_or_older_than_is_a_cue():
    kw = dict(subject="office")
    for s in ("Over 18.", "Older than 12."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)


def test_word_numbers_are_a_cue():
    kw = dict(subject="office")
    for s in ("Five and older.", "Under five.", "We see patients one hundred and up."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)
    # A sentence with no age cue at all -- word number or otherwise -- is
    # still "none".
    r = ages.read_sentence("Please call our front desk.", **kw)
    assert r.outcome == "none"


def test_between_takes_no_age_introducer():
    kw = dict(subject="office")
    r = ages.read_sentence("We see children between 6 months and age 17.", **kw)
    assert r.outcome == "look"
    assert r.rows is None
    # Positive controls: the printed forms beside it still read clear --
    # "to/through/thru" keep the "[age]" introducer (the "dash" band form,
    # unaffected), and "between" with a bare number on each side.
    r = ages.read_sentence("We see children 6 months through age 17.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(6, 216)])
    r = ages.read_sentence("We see children between 6 months and 5 years.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(6, 72)])


# ---------------------------------------------------------------------------
# Two lower-priority cases. The first is fixed (its own test below). The
# second is left as "look" (the safe side): a group word whose span is
# already fully covered by another band in the sentence still triggers
# the "every group word needs its own attachment or coverage" rule
# instead of being read as covered. Fixing it needs a new
# coverage-by-overlap mechanism in `_wl_read_objects`'s "banded" branch,
# which is a grammar change and needs its own test rows first.
# ---------------------------------------------------------------------------


def test_birth_to_3_pair_rule_applies_inside_a_list():
    kw = dict(subject="office")
    # Alone (the whole phrase), "birth to 3" still gets the (0,36)
    # early-intervention exception.
    r = ages.read_sentence("We see children birth to 3.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 36)])
    # Inside a list, the exception no longer applies -- the ordinary
    # pair-adjustable "bare" reading is used instead, so a following band
    # that picks up exactly where it left off reads as one continuous set.
    r = ages.read_sentence("We see children birth to 3 and 4 to 12.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48), (48, 156)])
    # A next band that starts exactly at the old exclusive top (36 months)
    # pair-adjusts the same way -- no gap, no overlap.
    r = ages.read_sentence("We see children birth to 3 and 3 to 5.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 36), (36, 72)])
    # The digit spelling ("0-3"/"0 to 3") gets the identical treatment.
    r = ages.read_sentence("We see children 0-3 and 4-12.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48), (48, 156)])


def test_covered_group_word_stays_look():
    # Left as "look" (the safe side; see the module comment above).
    r = ages.read_sentence("We see children 0-17 and teens.", subject="office")
    assert r.outcome == "look"


# ---------------------------------------------------------------------------
# Five more reading cases, each with its own test.
# ---------------------------------------------------------------------------


def test_birth_to_age_3_whole_phrase_is_under_3():
    kw = dict(subject="office")
    # The early-intervention check moved into `_wl_parse_list`, keyed on the
    # literal text "birth to 3", so the "[age]" introducer the BAND grammar
    # prints ("birth/zero -/to/through [age] N") defeated it. These are the
    # whole-phrase forms the age grammar names.
    for s in (
        "birth to age 3",
        "Birth to age 3.",
        "birth to age three",
        "We see children birth to age 3.",
        "We serve infants and toddlers from birth to age three.",
        "Ages: birth-age 3.",
    ):
        r = ages.read_sentence(s, **kw)
        assert (r.outcome, r.rows) == ("clear", [(0, 36)]), (s, r)
    # Positive control: the pair rule inside a list is unaffected -- the
    # "[age]" introducer is a separate, optional slot in the same connector.
    r = ages.read_sentence("We see children birth to age 3 and 4 to 12.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(0, 48), (48, 156)])


def test_groups_agree_runs_on_every_wl_read_objects_branch():
    kw = dict(subject="office")
    # The banded branch applies the group-agreement check; the adults-only
    # branch ((216, None) with no band of its own) and the word_only branch
    # (a bare child-side GROUP) must too, or a contradicting S4 LABEL slips by.
    for s in ("Pediatrics: adults.", "Peds: adults only.", "Pedi: adult."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)
        assert r.rows is None
    r = ages.read_sentence("Geriatrics: children.", **kw)
    assert r.outcome == "look", r
    # Positive controls: no label, and a same-side label, are unaffected.
    r = ages.read_sentence("Adults.", **kw)
    assert (r.outcome, r.rows) == ("clear", [(216, None)])
    r = ages.read_sentence("Pediatrics: children.", **kw)
    assert r.outcome == "word_only"


def test_leading_bound_cue_accepts_hyphen_and_trailing_forms():
    kw = dict(subject="office")
    # The leading cue needs "over"/"under"/etc. + a literal space before
    # the digit, and a hyphenated form ("Over-18s") must read too.
    for s in ("Over-18s welcome.", "Over-65s only.", "Under-5s welcome."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)
    # The trailing "N or over"/"N or younger"/"N or under" forms join the
    # cue too, as "or older"/"or up" do.
    for s in ("Mostly 18 or over.", "Mostly 12 or younger.", "Mostly 18 or under."):
        r = ages.read_sentence(s, **kw)
        assert r.outcome == "look", (s, r)


def test_new_connector_tuples_pin_the_grammar():
    assert ages._WL_GRP_TAIL_SEP_TOKENS == (", ", ": ", " ")
    assert ages._WL_CUE_SEP_CHARS == (":", " ")
    assert ages._WL_BAND_CONN_TOKENS == ("-", " to ", " through ", " thru ")
    assert ages._WL_BAND_PLUS_TOKENS == ("+",)
    assert ages._WL_YEAR_OLD_SEP_CHARS == ("-", " ")
    assert ages._WL_S4_LABEL_SEP_TOKENS == (": ",)


def test_dr_shape_punctuation_tuples_pin_the_grammar():
    """The S1-dr shape's title period and name apostrophe/hyphen come from
    these two tuples."""
    assert ages._WL_DR_TITLE_PUNCT_CHARS == (".",)
    assert ages._WL_DR_NAME_PUNCT_CHARS == ("'", "-")


# Every separator and connector a shape can match, punctuation included,
# comes from a pinned tuple, and the scan checks those as well as words.
# The scan checks every `string.punctuation` character; it never deletes
# a bracket class -- it walks the parsed pattern (`re._parser`) so a
# class's own contents (LITERAL and IN members, ranges excluded) are
# read, not discarded. A hand-typed class put back in place of a pinned
# piece, or a bracket containing real unpinned punctuation, is caught.
# The S1-dr title/name punctuation is pinned in two tuples
# (`_WL_DR_TITLE_PUNCT_CHARS`, `_WL_DR_NAME_PUNCT_CHARS`; see
# test_dr_shape_punctuation_tuples_pin_the_grammar above), so the scan
# below traces every character to a real pinned tuple, with no S1-dr
# carve-out.
def _wl_strip_pinned_separators(pat: str) -> str:
    """Remove every pinned separator/connector's own compiled substring from
    a pattern string -- an exact string removal, not a regex match, since
    each of these was built into the pattern verbatim from the same
    variable. Longest first so a multi-character piece is consumed whole.
    A hand-typed replacement for one of these pieces -- even one that
    matches the same characters, such as a bare "[: ]? ?" in place
    of the pinned `_WL_CUE_SEP` -- is a *different* substring, so it is not
    removed here and survives to the literal-punctuation walk below."""
    pieces = [
        ages._WL_GSEP, ages._WL_LSEP, ages._WL_OSEP, ages._WL_GRP_TAIL_SEP,
        ages._WL_CUE_SEP, ages._WL_BAND_CONN, ages._WL_BAND_PLUS,
        ages._WL_YEAR_OLD_SEP, ages._WL_S4_LABEL_SEP,
        ages._WL_DR_TITLE_SEP, ages._WL_DR_NAME_PUNCT,
    ]
    for p in sorted(pieces, key=len, reverse=True):
        pat = pat.replace(p, "")
    return pat


def _wl_literal_punct(pat: str) -> set:
    """Every punctuation character a compiled pattern can match literally,
    inside or outside a character class -- walks the real parse tree
    (`re._parser`), so a bracket class's contents are read char by char
    (LITERAL and RANGE members of an IN node) instead of being deleted
    wholesale, and a quantifier/group/alternation marker never shows up as
    a literal (the parser only emits LITERAL/IN for real matched text)."""
    out = set()

    def walk(items):
        for op, av in items:
            if op is _C.LITERAL:
                if chr(av) in string.punctuation:
                    out.add(chr(av))
            elif op is _C.IN:
                for o, a in av:
                    if o is _C.LITERAL and chr(a) in string.punctuation:
                        out.add(chr(a))
                    elif o is _C.RANGE:
                        out.update(chr(x) for x in range(a[0], a[1] + 1) if chr(x) in string.punctuation)
            elif op is _C.SUBPATTERN:
                walk(av[-1])
            elif op in (_C.MAX_REPEAT, _C.MIN_REPEAT):
                walk(av[2])
            elif op is _C.BRANCH:
                for b in av[1]:
                    walk(b)
            elif op in (_C.ASSERT, _C.ASSERT_NOT):
                walk(av[1])

    walk(_P.parse(pat))
    return out


# `_WL_SCHED_WORDS` (e.g. "mon-fri") is typed straight into the shapes'
# shared TAIL, not through one of the eleven separator/connector pieces
# above. It is already a pinned WORD tuple (the vocabulary scan covers
# it), so its own hyphen is named here explicitly: traced to its pinned
# tuple by name, not swallowed by a broad character-class-wide exemption
# that would also hide an unrelated unpinned character (":" is itself a
# pinned character, so a blanket "is this character pinned somewhere"
# check would miss a hand-typed stand-in built from the same characters
# as a real piece).
_WL_SCHED_WORD_PUNCT = {c for w in ages._WL_SCHED_WORDS for c in w if c in string.punctuation}


def _wl_residual_punct(pat: str) -> set:
    """Every punctuation character `pat` can match that traces to neither a
    pinned separator/connector piece (stripped above, by its own exact
    compiled substring -- so a differently-built same-character stand-in is
    NOT removed and so is caught here) nor `_WL_SCHED_WORDS`'s own named
    hyphen exemption above. No S1-dr carve-out: its title/name punctuation
    is now itself one of the pieces stripped above (`_WL_DR_TITLE_SEP`,
    `_WL_DR_NAME_PUNCT`)."""
    stripped = _wl_strip_pinned_separators(pat)
    return _wl_literal_punct(stripped) - _WL_SCHED_WORD_PUNCT


def test_whitelist_obj_pattern_has_no_unpinned_punctuation():
    extra = _wl_residual_punct(ages._WL_OBJ)
    assert not extra, f"OBJ pattern punctuation outside a pinned tuple: {sorted(extra)}"


def test_whitelist_shape_patterns_have_no_unpinned_punctuation():
    bad = {}
    for name, _scope, rx in ages._wl_shapes_for("office", (), (), ()):
        extra = _wl_residual_punct(rx.pattern)
        if extra:
            bad[name] = sorted(extra)
    assert not bad, f"shape punctuation outside a pinned tuple: {bad}"


# ---------------------------------------------------------------------------
# Conformance is enforced mechanically. Every word a shape regex can
# match comes from a module-level tuple pinned to the grammar text; a
# test scans every compiled shape pattern for alphabetic literals and
# fails on any word outside the pinned tuples. A second test rebuilds
# the GROUP vocabulary from the span table text and compares.
# ---------------------------------------------------------------------------

# Every word the S1-S4 shape scaffolding can match beside the pinned
# vocabulary tuples: the fixed connective/structural words the shape
# builder writes literally (never a `.split()`-able tuple entry on its
# own) -- "we"/"our" (SUBJ), "he"/"she"/"they"/"dr" (pronoun/title
# subjects), "are"/"is"/"will" (VERB), "the"/"this"/"at"/"in"/"on"/"only"/
# "here" (TAIL place/schedule connectives), "program" (S1-program), and
# "monday"/"through"/"friday" (the one literal TAIL schedule phrase not in
# a tuple).
_WL_SHAPE_STRUCTURAL_WORDS = {
    "we", "our", "he", "she", "they", "dr", "are", "is", "will",
    "the", "this", "at", "in", "on", "only", "here", "program",
    "monday", "through", "friday",
}


def _wl_shape_pinned_words():
    words = set()
    for t in (
        ages._WL_ADV, ages._WL_SERVICE_VERB_BASE, ages._WL_SERVICE_VERB_S,
        ages._WL_SERVICE_VERB_ING, ages._WL_SERVICE_VERB_ING_S1,
        ages._WL_SUBJ_WE_ROLE_WORDS, ages._WL_SUBJ_IT_PLACE_WORDS,
        ages._WL_SUBJ_IT_ROLE_WORDS, ages._WL_LABEL_WORDS, ages._WL_SCHED_WORDS,
        ages._WL_SCHED_WEEKDAYS, ages._WL_S3_VERB_WORDS, ages._WL_S4_TAIL_WORDS,
        ages._WL_HEADING_EXTRA,
    ):
        for phrase in t:
            words.update(re.split(r"[\s-]+", phrase))
    return words | _WL_SHAPE_STRUCTURAL_WORDS


def test_whitelist_shape_patterns_use_only_pinned_words():
    allowed = _wl_shape_pinned_words()
    # Representative (subject, own, persons, programs) combinations, own
    # names deliberately unlike any real word so a leaked dynamic name is
    # never mistaken for a grammar word (and is excluded below by name,
    # never by shape).
    combos = [
        ("office", ("zzzownplacezz",), ("zzzpersonnamezz",), ("zzzprogramnamezz",)),
        ("office", (), (), ()),
        ("person", ("zzzownplacezz",), (), ()),
    ]
    for subject, own, persons, programs in combos:
        dyn = set(own) | set(persons) | set(programs)
        for name, _scope, rx in ages._wl_shapes_for(subject, own, persons, programs):
            pat = rx.pattern
            # The `obj` capture is always the opaque ".+?" -- never a word
            # list -- so its body is dropped before scanning.
            pat = re.sub(r"\(\?P<obj>[^)]*\)", "", pat)
            # Every other named group's syntax marker (e.g. "(?P<label>")
            # is regex syntax, not grammar text.
            pat = re.sub(r"\(\?P<\w+>", "(", pat)
            # A character class (e.g. "[a-z'-]+" in S1-dr) is never a word
            # list either.
            pat = re.sub(r"\[[^\]]*\]", "", pat)
            words = set(re.findall(r"[a-z]+", pat.lower())) - dyn
            extra = words - allowed
            assert not extra, f"{subject}/{name}: {sorted(extra)} not in a pinned vocabulary"


def test_whitelist_group_words_rebuilt_from_the_span_table():
    """The group-words span table ("Group words, each with its own span")
    that the reader is narrowed to: copied here so a diff between
    GROUP_SPANS and the printed table is caught mechanically."""
    contract_span_table_words = {
        "newborn", "newborns", "infant", "infants",
        "toddler", "toddlers",
        "child", "children", "kid", "kids", "peds", "pedi", "pediatric",
        "pediatrics", "paediatric",
        "adolescent", "adolescents", "teen", "teens", "teenager", "teenagers",
        "youth", "youths",
        "adult", "adults", "young adult", "young adults",
        "senior", "seniors", "geriatric", "elderly", "older adult", "older adults",
    }
    # An addition to the printed table ("baby"/"babies").
    design_additions = {"baby", "babies"}
    assert set(ages._WL_GROUP_WORDS) == contract_span_table_words | design_additions
    # And every excluded word really is in GROUP_SPANS (so the exclusion is
    # narrowing a real word, not a typo that narrows nothing).
    for w in ages._WL_GROUP_EXCLUDE:
        assert w in ages.GROUP_SPANS
        assert w not in ages._WL_GROUP_WORDS


# ---------------------------------------------------------------------------
# The conformance test covers punctuation too. Every separator and
# connector a shape can match -- the OBJS/LIST/GROUP joiners (", and"/
# ","/"and"/"&"/"/"/"or") that the S1-S4 scan above never reaches, since
# it strips the whole `obj` capture group's body as opaque -- comes from
# a pinned tuple, the same as words, and the scan checks those too.
# ---------------------------------------------------------------------------


def test_whitelist_separators_are_pinned_tuples():
    """`_WL_GSEP`/`_WL_LSEP`/`_WL_OSEP` are built ONLY by joining their own
    pinned tuple, re.escape'd -- so a separator can never be hand-edited
    into the compiled pattern without also changing the pinned tuple this
    test (and the grammar-text pin below) checks."""
    def built(tokens):
        return "(?:" + "|".join(re.escape(t) for t in tokens) + ")"

    assert ages._WL_GSEP == built(ages._WL_GSEP_TOKENS)
    assert ages._WL_LSEP == built(ages._WL_LSEP_TOKENS)
    assert ages._WL_OSEP == built(ages._WL_OSEP_TOKENS)


def test_whitelist_separator_tokens_pin_the_grammar():
    # GROUP (grammar "joined by , and & / or"): no ", and" -- that combined
    # token is the OBJS separator only.
    assert ages._WL_GSEP_TOKENS == (", ", " and ", " & ", " / ", " or ")
    # LIST (grammar "(, | and | & | / | or )"): the fixture also pins a real
    # ", and" Oxford-comma LIST row ("Ages 0-3, 4-12, and 13-17"), so LIST
    # keeps the combined token unlike GROUP.
    assert ages._WL_LSEP_TOKENS == (", and ", ", ", " and ", " & ", " / ", " or ")
    # OBJS (grammar "(, and | , | and )"): no semicolon.
    assert ages._WL_OSEP_TOKENS == (", and ", ", ", " and ")


# Every OBJS/OBJ/LIST/BAND grammar word beside the pinned vocabulary
# tuples (_WL_GROUP_WORDS, _WL_POP_WORDS, _WL_LABEL_WORDS): the fixed
# connective and BAND-form words the grammar prints literally, never a
# tuple entry on its own -- mirrors `_WL_SHAPE_STRUCTURAL_WORDS`'s
# treatment of the shapes' own fixed text (above).
_WL_OBJ_STRUCTURAL_WORDS = {
    "and", "or", "the", "of", "aged", "from", "all",
    "between", "under", "younger", "than", "up", "to", "over", "older",
    "through", "thru", "birth", "zero", "three", "old", "olds",
    "year", "years", "yrs", "months", "mos", "pt",
}


def _wl_obj_pinned_words():
    words = set()
    for t in (ages._WL_GROUP_WORDS, ages._WL_POP_WORDS, ages._WL_LABEL_WORDS):
        for phrase in t:
            words.update(re.split(r"[\s-]+", phrase))
    return words | _WL_OBJ_STRUCTURAL_WORDS


def test_whitelist_obj_pattern_uses_only_pinned_words_and_punctuation():
    """The OBJ grammar (OBJS/OBJ/LIST/GROUP/BAND: everything the shape
    scan above treats as opaque `.+?`) scanned the same way -- every
    alphabetic literal from a pinned vocabulary or the small structural
    set, and every separator/connector from `_WL_GSEP_TOKENS` /
    `_WL_LSEP_TOKENS` / `_WL_OSEP_TOKENS` (checked by construction in
    `test_whitelist_separators_are_pinned_tuples` above) -- never a
    bare "&"/"/"/";" typed directly into a pattern string outside those
    tuples."""
    allowed = _wl_obj_pinned_words()
    pat = ages._WL_OBJ
    # Named-group syntax and digit/unit character classes are regex
    # syntax, never grammar words (mirrors the shape-pattern scan above);
    # a character class is replaced with a space, not dropped, so it can
    # never merge two real words together (e.g. "year[- ]olds?").
    pat = re.sub(r"\(\?P<\w+>", "(", pat)
    pat = re.sub(r"\[[^\]]*\]", " ", pat)
    words = set(re.findall(r"[a-z]+", pat.lower()))
    extra = words - allowed
    assert not extra, f"OBJ pattern: {sorted(extra)} not in a pinned vocabulary"
    # Punctuation: a semicolon is never an OBJS/LIST/GROUP separator -- it
    # is not in any of the three pinned tuples, and this asserts none of
    # them, nor the compiled OBJ pattern that is built from them, ever
    # contains one. (A literal ":" is legitimate elsewhere in `_WL_OBJ` --
    # "Group: 5-12" style sub-labelling and the CUE's own "ages:" form -- so
    # this checks the one character that matters, not every punctuation
    # mark.)
    for tok in ages._WL_GSEP_TOKENS + ages._WL_LSEP_TOKENS + ages._WL_OSEP_TOKENS:
        assert ";" not in tok
    assert ";" not in ages._WL_OBJ


# ---------------------------------------------------------------------------
# read_notes
# ---------------------------------------------------------------------------


def _notes_kwargs(case):
    return dict(
        own_names=case.get("own_names", ["Downtown Pediatrics"]),
        place_names=case.get("place_names", ["Caledonia", "Brookfield"]),
        program_names=case.get("program_names", ["Child and Family", "Adult Outpatient"]),
        person_names=case.get("person_names", ["Dr. Quillane"]),
    )


@pytest.mark.parametrize("case", FIXTURE["notes"], ids=lambda c: c["text"] or "(empty)")
def test_read_notes_pinned_cases(case):
    # The outcome vocabulary (unread/none/clear/word_only/unclear) is
    # pinned exactly. An "unclear" row's reason is the small labeller's: a
    # real, stable string, though not the vocabulary of any earlier reader.
    # Only "unread" (never touched by the whitelist) still pins its reason.
    reading = ages.read_notes(case["text"], **_notes_kwargs(case))
    assert reading.outcome == case["outcome"]
    if "reason" in case and case["outcome"] == "unread":
        assert reading.reason == case["reason"]
    elif "reason" in case:
        assert reading.reason  # a real, non-empty label
    if "rows" in case:
        assert sorted(reading.rows) == sorted(_rows(case["rows"]))


@pytest.mark.parametrize("case", FIXTURE["notes_unread"], ids=lambda c: c["text"])
def test_read_notes_unread_beats_clear(case):
    reading = ages.read_notes(case["text"], **_notes_kwargs(case))
    assert reading.outcome == "unread"
    got_suggestions = [sorted(_t(r) for r in s) for s in reading.suggestions]
    want_suggestions = [sorted(_rows(s)) for s in case["suggestions"]]
    assert got_suggestions == want_suggestions


def test_read_notes_never_prints_or_raises_the_marker():
    marker = "DOB 3/4/2015"
    text = f"Sees 5+ only. Pt {marker} called about a referral."
    reading = ages.read_notes(text, **_notes_kwargs({}))
    dump = repr(reading)
    assert marker not in dump


def test_read_notes_abbreviations_do_not_split():
    reading = ages.read_notes(
        "Sees patients of all ages. Pedi pt. Only.",
        **_notes_kwargs({}),
    )
    assert reading.outcome == "clear"
    assert reading.rows == [(0, None)]


def test_read_notes_empty_text_is_none():
    assert ages.read_notes("", own_names=[], place_names=[]).outcome == "none"
    assert ages.read_notes(None, own_names=[], place_names=[]).outcome == "none"


# ---------------------------------------------------------------------------
# validate_ranges
# ---------------------------------------------------------------------------


def test_validate_ranges_accepts_touching_and_program_overlap():
    checked = ages.validate_ranges(
        [
            {"min_age_months": 0, "under_age_months": 36},
            {"min_age_months": 36, "under_age_months": None},
        ]
    )
    assert checked == [(0, 36, None), (36, None, None)]

    ages.validate_ranges(
        [
            {"min_age_months": 0, "under_age_months": 216},
            {"min_age_months": 156, "under_age_months": 216, "tag_id": 1},
            {"min_age_months": 216, "under_age_months": None, "tag_id": 2},
        ]
    )


def test_validate_ranges_rejects_overlap_within_one_set():
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges(
            [
                {"min_age_months": 0, "under_age_months": 60},
                {"min_age_months": 36, "under_age_months": 120},
            ]
        )


def test_validate_ranges_rejects_more_than_four():
    items = [{"min_age_months": m, "under_age_months": m + 12, "tag_id": m} for m in (0, 12, 24, 36, 48)]
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges(items)


def test_validate_ranges_all_ages_alone_in_office_wide_set():
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges(
            [
                {"min_age_months": 0, "under_age_months": None},
                {"min_age_months": 36, "under_age_months": 216},
            ]
        )
    ages.validate_ranges(
        [
            {"min_age_months": 0, "under_age_months": None},
            {"min_age_months": 36, "under_age_months": 216, "tag_id": 1},
        ]
    )


def test_validate_ranges_whole_years_and_bounds():
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges([{"min_age_months": 0, "under_age_months": 37}])
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges([{"min_age_months": 1440, "under_age_months": None}])
    with pytest.raises(ages.AgeRangeValidationError):
        ages.validate_ranges([{"min_age_months": 0, "under_age_months": 1440}])


def test_validate_ranges_malformed_item_is_plain_words_400():
    for bad in (
        [{"min_age_months": "5", "under_age_months": None}],
        [{"min_age_months": 5.5, "under_age_months": None}],
        [{"min_age_months": -1, "under_age_months": None}],
        [{"under_age_months": 12}],
        "not-a-list",
        [1, 2, 3],
    ):
        with pytest.raises(ages.AgeRangeValidationError) as exc:
            ages.validate_ranges(bad)
        assert "Input should be" not in str(exc.value)


# ---------------------------------------------------------------------------
# Canonical tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", FIXTURE["tokens"], ids=lambda c: c["expected"])
def test_canonical_token_pinned_cases(case):
    m, u = case["row"]
    tag = case.get("tag")
    token = ages.canonical_range_token(
        m, u,
        tag_type=(tag or {}).get("type"),
        tag_name=(tag or {}).get("name"),
    )
    assert token == case["expected"]


def test_canonical_token_round_trip():
    token = ages.canonical_range_token(36, 216, tag_type="service", tag_name="Adult IOP")
    mn, un, tag_type, tag_name = ages.parse_range_token(token)
    assert (mn, un, tag_type, tag_name) == (36, 216, "service", "Adult IOP")

    token2 = ages.canonical_range_token(60, None)
    assert ages.parse_range_token(token2) == (60, None, None, None)


def test_canonical_token_splits_on_first_pipe_then_first_colon():
    token = ages.canonical_range_token(0, 36, tag_type="condition", tag_name="A:B|C")
    mn, un, tag_type, tag_name = ages.parse_range_token(token)
    assert (mn, un, tag_type, tag_name) == (0, 36, "condition", "A:B|C")


# ---------------------------------------------------------------------------
# describe_change
# ---------------------------------------------------------------------------


def test_describe_change_adds_and_removes():
    note = ages.describe_change([(0, 216)], [(0, 216), (216, None)])
    assert note == "Adds: Adults 18 and over"

    note = ages.describe_change([(0, 216), (216, None)], [(216, None)])
    assert note == "Removes: Children under 18"

    note = ages.describe_change([(0, 36)], [(36, 216)])
    assert "Adds: Ages 3 through 17" in note
    assert "Removes: Children under 3" in note


def test_describe_change_cleared():
    assert ages.describe_change([(0, 216)], [], cleared=True) == "Clears all ages"
    note = ages.describe_change([(0, 216)], [], cleared=True, read_through_mark=True)
    assert note == "Clears all ages. Ends the hint from the Pedi mark"


def test_describe_change_no_change_is_empty():
    assert ages.describe_change([(0, 216)], [(0, 216)]) == ""


# ---------------------------------------------------------------------------
# The probe tables: every row still joins the suite. A row's exact old
# scope/outcome/reason can no longer be pinned in general; the bar is
# that no row the old reader called "clear" with rows X ever reads clear
# with anything but X, and no row the old reader called "not clear" ever
# reads clear now either. The re-pinned rows already carry a `no_rows`
# requirement, so this single rule covers every row unchanged.
# ---------------------------------------------------------------------------


def _reading_satisfies_req(req, reading):
    alts = req if isinstance(req, list) else [req]
    for alt in alts:
        if alt.get("kind") == "no_rows":
            if reading.outcome != "clear":
                return True
            continue
        if (
            alt.get("kind") == "reading"
            and alt.get("outcome") == "clear"
            and alt.get("rows") is not None
            and alt.get("scope") == "own"
        ):
            if reading.outcome == "clear" and reading.scope == "own":
                got = sorted(_t(r) for r in reading.rows)
                want = sorted(_t(r) for r in alt["rows"])
                if got == want:
                    return True
            continue
        # Every other old alt (word_only, several_readings, a not_own
        # reason, "ANY", not_an_age_statement, ...) is satisfied by
        # anything that is not a wrong clear.
        if reading.outcome != "clear":
            return True
    return False


def _run_l1_table(key):
    ctxs = FIXTURE[key]["contexts"]
    for case in FIXTURE[key]["rows"]:
        ctx = ctxs[case["ctx"]]
        reading = ages.read_sentence(case["sentence"], **ctx)
        assert _reading_satisfies_req(case["req"], reading), (
            f"{case['sentence']!r} ({case['id']}): required {case['req']!r}, "
            f"got outcome={reading.outcome!r} scope={reading.scope!r} rows={reading.rows!r}"
        )


def test_reading_phrase_table():
    _run_l1_table("l1_fix_phrase_table")


def test_reading_phrase_table_has_all_247_rows():
    assert len(FIXTURE["l1_fix_phrase_table"]["rows"]) == 247
    assert len({c["id"] for c in FIXTURE["l1_fix_phrase_table"]["rows"]}) == 247


def test_probe_cases_b():
    _run_l1_table("l1_fix_r3_cases")


def test_probe_cases_b_has_all_46_rows():
    assert len(FIXTURE["l1_fix_r3_cases"]["rows"]) == 46
    assert len({c["id"] for c in FIXTURE["l1_fix_r3_cases"]["rows"]}) == 46


def test_probe_cases_c():
    _run_l1_table("l1_fix_r4_cases")


def test_probe_cases_c_has_all_15_rows():
    assert len(FIXTURE["l1_fix_r4_cases"]["rows"]) == 15
    assert len({c["id"] for c in FIXTURE["l1_fix_r4_cases"]["rows"]}) == 15


def test_probe_cases_d():
    _run_l1_table("l1_fix_r5_cases")


def test_probe_cases_d_has_all_19_rows():
    assert len(FIXTURE["l1_fix_r5_cases"]["rows"]) == 19
    assert len({c["id"] for c in FIXTURE["l1_fix_r5_cases"]["rows"]}) == 19


# ---------------------------------------------------------------------------
# The attack table: 272 rows (194 old sentences + 4 old notes + 78
# new-shape attacks; the 4 notes are two-sentence notes read through
# `read_notes`, kept as their own `kind`), ported whole. Every row is
# green; together with the probe tables above, this is "zero wrong clear
# against every sentence of the earlier tables".
# ---------------------------------------------------------------------------

_ATTACK = FIXTURE["l1_whitelist_attack"]


def _attack_req_ok(req, outcome, rows):
    if req["kind"] == "no_rows":
        return outcome != "clear"
    want = sorted(_t(r) for r in req["rows"])
    got = None if rows is None else sorted(_t(r) for r in rows)
    return outcome == "clear" and got == want


@pytest.mark.parametrize("case", _ATTACK["rows"], ids=[c["id"] for c in _ATTACK["rows"]])
def test_whitelist_attack_table(case):
    ctx = _ATTACK["context"]
    if case["kind"] == "notes":
        reading = ages.read_notes(case["sentence"], **ctx)
        ok = _attack_req_ok(case["req"], "clear" if reading.outcome == "clear" else "look", reading.rows)
    else:
        reading = ages.read_sentence(case["sentence"], subject="office", **ctx)
        ok = _attack_req_ok(case["req"], reading.outcome, reading.rows)
    assert ok, f"{case['sentence']!r}: required {case['req']!r}, got {reading}"


def test_whitelist_attack_table_has_all_rows():
    assert len(_ATTACK["rows"]) == 276
    assert len({c["id"] for c in _ATTACK["rows"]}) == 276


# ---------------------------------------------------------------------------
# A person's range is the person's own. With subject "person", the
# shapes that speak for a practice ("We see ...", "Our practice sees
# ...", "It sees ...": S1-we, S1-it and S1-ownoffice) read with scope
# "practice", never "own"; only a sentence naming the person (their
# name, he/she/they) can be the person's own. Nothing changes for
# subject "office".
# ---------------------------------------------------------------------------

_AGE2_PERSON = dict(subject="person", own_names=["Dr. Anne Quillane", "Anne Quillane", "Dr. Quillane"],
                    person_names=["Dr. Anne Quillane", "Anne Quillane", "Dr. Quillane"])

_AGE2_PRACTICE_VOICE = [
    ("We see all ages.", [(0, None)]),
    ("We see children 5-17.", [(60, 216)]),
    ("We treat adults 18 and over.", [(216, None)]),
    ("We are now seeing patients 18 and older.", [(216, None)]),
    ("Our providers see children 0-17.", [(0, 216)]),
    ("Our team sees kids 5-12.", None),  # "team" is a WE role word; "sees" is not a WE verb
    ("Our practice sees patients 18 and older.", [(216, None)]),
    ("Our office treats children 5-17.", [(60, 216)]),
    ("Our clinic serves all ages.", [(0, None)]),
    ("Our doctor sees adults.", [(216, None)]),
    ("This practice sees patients 18+.", [(216, None)]),
    ("The office sees children 0-17.", [(0, 216)]),
    ("The practice will see adults 18 and over.", [(216, None)]),
    ("Our Anne Quillane office sees children 5-17.", [(60, 216)]),
]


@pytest.mark.parametrize("sentence,office_rows", _AGE2_PRACTICE_VOICE, ids=[s for s, _ in _AGE2_PRACTICE_VOICE])
def test_person_subject_practice_voice_reads_scope_practice(sentence, office_rows):
    reading = ages.read_sentence(sentence, **_AGE2_PERSON)
    if office_rows is None:
        assert reading.outcome != "clear" and reading.scope != "own", reading
        return
    assert reading.scope == "practice", reading
    # Never the person's own range: no clear reading and no rows, so the
    # roster apply drops it to the run log (it writes only a clear reading).
    assert reading.outcome == "look", reading
    assert not reading.rows, reading
    assert reading.reason == "practice_voice", reading


@pytest.mark.parametrize("sentence,office_rows", [c for c in _AGE2_PRACTICE_VOICE if c[1] is not None],
                         ids=[s for s, r in _AGE2_PRACTICE_VOICE if r is not None])
def test_office_subject_practice_voice_is_unchanged(sentence, office_rows):
    # Nothing changes for subject "office": the same sentences stay the
    # office's own clear reading. ("Our Anne Quillane office" is an own name
    # only when "Anne Quillane" is one of the office's own names.)
    reading = ages.read_sentence(sentence, subject="office", own_names=["Anne Quillane"])
    assert reading.scope == "own", reading
    assert reading.outcome == "clear", reading
    assert sorted(reading.rows) == sorted(office_rows), reading


@pytest.mark.parametrize("sentence,rows", [
    ("She sees patients 16 and up.", [(192, None)]),
    ("He sees children 5-17.", [(60, 216)]),
    ("They see adults 18 and over.", [(216, None)]),
    ("Dr. Quillane treats adults 18 and over.", [(216, None)]),
    ("Anne Quillane sees children 0-17.", [(0, 216)]),
])
def test_person_subject_naming_the_person_stays_own(sentence, rows):
    reading = ages.read_sentence(sentence, **_AGE2_PERSON)
    assert reading.scope == "own", reading
    assert reading.outcome == "clear", reading
    assert sorted(reading.rows) == sorted(rows), reading


def test_person_subject_first_person_is_never_a_practice_or_own_clear():
    # "I see ..." names the person, but the printed grammar has no "I"
    # subject (adding a shape needs its test rows first): it reads
    # "look", never a clear reading of anyone's range.
    reading = ages.read_sentence("I see children 5-17.", **_AGE2_PERSON)
    assert reading.outcome == "look", reading
    assert not reading.rows


def test_practice_voice_shapes_are_pinned():
    # One rule for a person: only the shapes that name the person are own.
    assert not hasattr(ages, "_WL_PRACTICE_VOICE_SHAPES")
    assert ages._WL_PERSON_NAMING_SHAPES == ("S1-pron", "S1-they", "S1-name")
    names = {name for name, _, _ in ages._wl_shapes_for("person", ("anne lee",), (), ())}
    assert set(ages._WL_PERSON_NAMING_SHAPES) <= names
    # The compiled shapes and their scopes are the same for both subjects:
    # the demotion happens only in read_sentence, for subject "person".
    office = {name: scope for name, scope, _ in ages._wl_shapes_for("office", ("anne lee",), (), ())}
    assert all(office[n] == "own" for n in ("S1-we", "S1-it", "S1-ownoffice", "S2", "S3", "S4"))


def test_person_subject_practice_voice_word_only_is_practice_too():
    reading = ages.read_sentence("We see children.", **_AGE2_PERSON)
    assert reading.scope == "practice", reading
    assert reading.outcome == "look" and reading.reason == "practice_voice" and not reading.rows


# ---------------------------------------------------------------------------
# For a person, only a sentence that names the person is the person's
# own. With subject "person", a reading is "own" only when the matched
# shape names the person (S1-pron: he/she, S1-they: they, S1-name: a
# name from own_names); every other shape, subjectless ones included,
# reads scope "practice", outcome "look", reason "practice_voice", so
# the drop branch sends it to run_log["ages_dropped"]. One rule, not a
# list of demoted shapes: a shape added later for subject "person" reads
# "practice" until it is listed as a naming shape. Nothing changes for
# subject "office".
# ---------------------------------------------------------------------------

def _age2_first_shape(sentence, subject, own_names, person_names=()):
    """The shape `read_sentence` decides on: the first whose regex matches
    the whole sentence and whose objects read (the same loop as the
    reader's own)."""
    s = ages._wl_normalise(sentence)
    own = tuple(ages._wl_normalise(n) for n in own_names if n)
    persons = tuple(ages._wl_normalise(n) for n in person_names if n)
    for name, _scope, rx in ages._wl_shapes_for(subject, own, persons, ()):
        m = rx.match(s)
        if m and ages._wl_read_objects(m.group("obj"), label=m.groupdict().get("label")) is not None:
            return name
    return None


# (sentence, the shape it matches for subject "person", the person's own
# reading when the shape names the person (outcome, rows) or None when it
# does not, the office's reading of the same sentence (scope, outcome, rows)
# or None when the office reads it "look").
_AGE2_M1_TABLE = [
    # S1-we / S1-it / S1-ownoffice: the practice's own voice, naming nobody.
    ("We see children 5-17.", "S1-we", None, ("own", "clear", [(60, 216)])),
    ("We see all ages.", "S1-we", None, ("own", "clear", [(0, None)])),
    ("We see children.", "S1-we", None, ("own", "word_only", None)),
    ("Our providers see children 0-17.", "S1-we", None, ("own", "clear", [(0, 216)])),
    ("Our practice sees patients 18 and older.", "S1-it", None, ("own", "clear", [(216, None)])),
    ("The practice will see adults 18 and over.", "S1-it", None, ("own", "clear", [(216, None)])),
    ("This practice sees patients 18+.", "S1-it", None, ("own", "clear", [(216, None)])),
    ("Our Anne Quillane office sees children 5-17.", "S1-ownoffice", None, ("own", "clear", [(60, 216)])),
    # S2: a subjectless service verb leading the sentence.
    ("Sees children 5-17.", "S2", None, ("own", "clear", [(60, 216)])),
    ("Now accepting patients 16 and older.", "S2", None, ("own", "clear", [(192, None)])),
    ("Treats ages 12 and up.", "S2", None, ("own", "clear", [(144, None)])),
    ("Serving adults.", "S2", None, ("own", "clear", [(216, None)])),
    # S3: a population with a passive service verb.
    ("Children 5-17 are welcome.", "S3", None, ("own", "clear", [(60, 216)])),
    ("Patients 18 and older are seen.", "S3", None, ("own", "clear", [(216, None)])),
    ("All ages welcome.", "S3", None, ("own", "clear", [(0, None)])),
    ("Children are welcome.", "S3", None, ("own", "word_only", None)),
    # S4: a bare age label.
    ("Patients 18 and older.", "S4", None, ("own", "clear", [(216, None)])),
    ("Ages: 5-17.", "S4", None, ("own", "clear", [(60, 216)])),
    ("Adults only.", "S4", None, ("own", "clear", [(216, None)])),
    ("Ages seen: birth to 21.", "S4", None, ("own", "clear", [(0, 264)])),
    # S1-pron / S1-they / S1-name: the sentence names the person.
    ("She sees patients 16 and up.", "S1-pron", ("clear", [(192, None)]), None),
    ("He sees children 5-17.", "S1-pron", ("clear", [(60, 216)]), None),
    ("She sees children.", "S1-pron", ("word_only", None), None),
    ("They see adults 18 and over.", "S1-they", ("clear", [(216, None)]), None),
    ("Dr. Quillane treats adults 18 and over.", "S1-name", ("clear", [(216, None)]), ("person", "clear", [(216, None)])),
    ("Anne Quillane sees children 0-17.", "S1-name", ("clear", [(0, 216)]), ("own", "clear", [(0, 216)])),
    ("Dr. Anne Quillane sees children 0-17.", "S1-name", ("clear", [(0, 216)]), None),
]


@pytest.mark.parametrize("sentence,shape,named,office", _AGE2_M1_TABLE, ids=[r[0] for r in _AGE2_M1_TABLE])
def test_person_reading_of_every_printed_shape(sentence, shape, named, office):
    assert _age2_first_shape(sentence, "person", _AGE2_PERSON["own_names"],
                             _AGE2_PERSON["person_names"]) == shape
    reading = ages.read_sentence(sentence, **_AGE2_PERSON)
    if named is None:
        # Names nobody: the practice's sentence, never the person's own.
        assert (reading.scope, reading.outcome, reading.reason) == ("practice", "look", "practice_voice"), reading
        assert not reading.rows, reading
    else:
        outcome, rows = named
        assert (reading.scope, reading.outcome) == ("own", outcome), reading
        assert (sorted(reading.rows) if reading.rows else None) == (sorted(rows) if rows else None), reading


@pytest.mark.parametrize("sentence,shape,named,office", _AGE2_M1_TABLE, ids=[r[0] for r in _AGE2_M1_TABLE])
def test_office_reading_of_every_printed_shape_is_unchanged(sentence, shape, named, office):
    reading = ages.read_sentence(sentence, subject="office", own_names=["Anne Quillane"])
    if office is None:
        assert reading.outcome == "look", reading
        return
    scope, outcome, rows = office
    assert (reading.scope, reading.outcome) == (scope, outcome), reading
    assert (sorted(reading.rows) if reading.rows else None) == (sorted(rows) if rows else None), reading


def test_the_table_covers_every_shape_a_person_is_read_with():
    shapes = {name for name, _, _ in ages._wl_shapes_for("person", ("anne lee",), ("anne lee",), ())}
    assert {row[1] for row in _AGE2_M1_TABLE} == shapes
    # Every shape that is not a naming shape has an unnamed row, and every
    # naming shape has a named row.
    for name in shapes:
        rows = [r for r in _AGE2_M1_TABLE if r[1] == name]
        if name in ages._WL_PERSON_NAMING_SHAPES:
            assert all(r[2] is not None for r in rows), name
        else:
            assert all(r[2] is None for r in rows), name


def test_practice_voice_probe_sentences_are_never_the_persons_own():
    # The practice-voice probe sentences.
    for sentence in ("Sees children 5-17.", "Children 5-17 are welcome.", "Patients 18 and older.",
                     "Ages: 5-17.", "Adults only."):
        reading = ages.read_sentence(sentence, **_AGE2_PERSON)
        assert (reading.scope, reading.outcome, reading.reason) == ("practice", "look", "practice_voice"), sentence
        assert ages.read_sentence(sentence, subject="office").scope == "own"


def test_a_future_shape_is_practice_for_a_person_until_it_is_a_naming_shape(monkeypatch):
    # The one rule: a shape that is not a naming shape can never be a
    # person's own, whatever its compiled scope says.
    real = ages._wl_shapes_for

    def with_extra(subject, own, persons, programs):
        extra = ("S9-future", "own", re.compile(r"^(?P<obj>.+?) are our focus$"))
        return (extra,) + real(subject, own, persons, programs)

    monkeypatch.setattr(ages, "_wl_shapes_for", with_extra)
    reading = ages.read_sentence("Children 5-17 are our focus.", **_AGE2_PERSON)
    assert (reading.scope, reading.outcome, reading.reason) == ("practice", "look", "practice_voice"), reading
    office = ages.read_sentence("Children 5-17 are our focus.", subject="office")
    assert (office.scope, office.outcome) == ("own", "clear"), office


def test_a_sentence_no_shape_matches_is_unchanged_for_a_person():
    # Not a shape at all: still "look" (or "none") with its reason label, as before.
    assert ages.read_sentence("The patient was 7", **_AGE2_PERSON).scope == "not_own"
    assert ages.read_sentence("Open 7 days a week", **_AGE2_PERSON).outcome in ("look", "none")
